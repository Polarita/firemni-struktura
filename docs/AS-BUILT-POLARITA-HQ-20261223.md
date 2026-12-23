# As-Built dokumentace skutečného provedení — `polarita-hq` (prosinec 2026)

- Datum sestavení: `2026-12-23`
- Hostitelský clusterový uzel (hypervizor): **`fulnek`** (Ubuntu Linux + NVMe ZFS, projekt Incus `polarita`)
- Bezpečnostní ověření dokumentu: **0 tajemství, 0 tokenů, 0 osobních údajů (PII)** — publikováno do `Vault/07-IT-a-Architektura/`.

## 1. Hostovaná VM `polarita-hq`

- Operační systém: Ubuntu 26.04 LTS (`Linux 7.0.0-48-generic`), KVM + vTPM 2.0
- Přidělené zdroje: `8` vCPU, `15 914 MiB` RAM (~`15,5 GiB`, při kontrole dostupných `~7,4 GiB`), swap `6 143 MiB`
- Úložiště OpenZFS (`polarita_zfs`, šifrované s odemčením přes vTPM): `ONLINE`, využito `47 %`
- Síťová rozhraní: privátní clusterové rozhraní `enp5s0` (`10.39.0.63/24`), VPN `ts-reditelstvi` (`100.111.119.111`), vnitřní Incus zóny `dmz_edge`, `app_internal`, `data_vault`

## 2. Vnitřní síťové zóny Incus (`0× Docker`)

| Zóna | Podsíť | Účel |
| :--- | :--- | :--- |
| `dmz_edge` | `10.239.31.0/24` | `caddy-test`, `headscale-test`, `stalwart-mx-test`, `clamav-signatury-test` + CrowdSec |
| `app_internal` | `10.239.32.0/24` | `reditelstvi-test`, `keycloak-test`, `pecet-test`, `gitea-test`, `gitea-runner-test`, `checkmk-test`, `zulip-test`, `zulip-fronta-test`, `paperclip-test`, `silverbullet-test`, `vikunja-test`, `paperless-test`, `umami-test`, `medusa-test`, `akademie-test`, `chatwoot-test`, `chatwoot-fronta-test`, `traccar-test`, `asterisk-test`, `voice-agent`, `memory` |
| `data_vault` | `10.239.33.0/24` | `openbao-test`, `vaultwarden-test`, `postgres-test`, `valkey-test`, `garage-test`, `restic-test` |
| `sandbox_airgap` / bez eth0 | izolované / bez eth0 | `sandbox-airgap`, `paperless-fronta-test`, `karantena-test` (VM, stopped), `qet-nastroje-test` (stopped), `aigis-build-test` (stopped) |

- L2 ACL pro sdílenou paměť (`table bridge polarita_app_internal_acl` v `/etc/polarita/zones.nft` + `ALLOWED_CLIENT_IPS = {"127.0.0.1", "10.239.32.1"}` v `memory_service.py`): blokuje přímý přístup `voice-agent -> memory:8710`; povolen pouze hostitel `polarita-hq` (`10.239.32.1`).

## 3. PostgreSQL jádro (`17` uživatelských + systémových databází, `0× MySQL`, `0× MongoDB`)

`chatwoot`, `db_akademie`, `db_erp_lhutnik`, `db_eshop`, `db_gdpr_zkousky`, `db_hr_lide`, `db_memory`, `db_paperclip`, `gitea`, `keycloak`, `paperless`, `postgres`, `stalwart`, `traccar`, `umami`, `vikunja`, `zulip`.

- Funkce `polarita_finops.uvolni()` v `db_paperclip` je přepnuta do produkčního režimu **`PROD`** (`'rezim','PROD'`).

## 4. Konfigurace `ai` agentů, sdílené paměti a hlasového toku

- **Paperclip (20 rolí `3101`–`3801`, všechny ve stavu `idle` / `LIVE`):**
  - CEO `3101` (Marek Kovář): adaptér `gemini_local`, model `gemini-4-neon` (`thinkingLevel: HIGH`)
  - Všech 19 ostatních rolí (`3201`–`3801`): adaptér `gemini_local`, model `gemini-helium` (`thinkingLevel: HIGH`)
  - Jednotné opravy provozu: potlačení `E2BIG` v `gemini-cli`, živé probuzení agentů po hovoru přes Paperclip HTTP API (`http://127.0.0.1:3100`), MCP nástroj `memory` (`APP_TOOLS`) pro všech 20 rolí.
- **Sdílená CoALA paměť (`memory`, `10.239.32.30:8710`):**
  - Třívrstvá paměť (pracovní / epizodická / sémantická s `trust_tier` a temporálním `valid_from`/`valid_to`).
  - Nativní AppRole `memory-svc` v `openbao-test` (`TTL 120s`, `secret_id_num_uses=1`, `bound_cidrs=["10.239.33.1/32"]`), doručování přes `polarita-memory-openbao.service` do `tmpfs` `/run/memory-service` a `/run/polarita-memory`.
- **Hlasová ústředna a zpětné volání (`asterisk-test` + `voice-agent` + `polarita-voice-hub`):**
  - Příchozí/odchozí hovory přes SIP trunk Odorik (3/3 Registered), offline přepis `polarita-fect3d` v `sandbox-airgap`, kontext volajícího `/caller-context`, přehled CEO `/executive-activity`, hlasový úkol `/voice-case`, `CallbackDispatcher` s frontou odchozích zpětných hovorů po dokončení úkolu.

## 5. Trezor tajemství OpenBao, bezpečnostní perimetr a porty

- **OpenBao (`openbao-test`, `10.239.33.10:8200`):** OpenBao `v2.7.3`, Raft storage, `static` auto-pečeť + `shamir` recovery klíče (`3 z 5`). Připraven lokální předávací nástroj `ceremonial-openbao-1001.py` (`/usr/local/sbin/polarita-ceremonial-openbao` na `ejpovice`) pro bezpečnou rotaci 3 z 5 klíčů přímo na lokální TTY jednatele `1001` bez úniku tajemství do sítě či logů.
- **Veřejný síťový perimetr (`0` veřejných portů DB / SSH / SIP):**
  - `polarita-hq` leží za privátní sítí (`10.39.0.63/24`); veřejné domény (`www.polarita.cz`, `polarita.eu`, `firma.polarita.cz`) jsou publikovány přes Cloudflare Tunnel na `caddy-test`.
  - Na hostiteli neběží žádný veřejně vystavený databázový ani SIP socket; SSH (`22/tcp`) přes `ts-reditelstvi` povoleno výhradně pro `7` schválených Tailscale adres, SIP (`5060`, `10000-10040`) přes VPN pouze z `ts-reditelstvi` na `10.239.32.28`.

## 6. Dohled (`Checkmk` + `Watchdog`) a zálohování

- **Watchdog (`polarita-watchdog.py`):** minutový dohled (`29` aktivních časovačů `polarita-*.timer`); FinOps incidenty typu `soft` jsou hlášeny jako `warning` se čitelným jménem a PID agenta (bez falešných Telegram `CRITICAL` výstrah), `hard` zůstává `critical`. Funkce `_has_transcript()` kontroluje výstupy `/srv/polarita/data/voice-transcripts/*.fect3d.json` a ignoruje `.quarantine/` (`0` falešných varování na přepisy).
- **Interní PKI (`Caddy`):** adresa `vpn.polarita.test:8443` používá interní 12h certifikát Caddy (`tls internal`) automaticky obnovovaný démonem Caddy.
- **Periodické doručování tajemství (`polarita-memory-openbao.timer`):** běží jako jednorázová úloha každých `6 h` (`active (waiting)` s konkrétním časem dalšího spuštění).
- **Zálohy, DR obnova a retence (živě ověřeno 23. 12. 2026):**
  - Lokální záloha `polarita-restic-sber.service` (aktualizováno `otisk.py` pro všech `16` uživatelských DB vč. `db_memory`): **OK** (`0` chyb, snímek `484b0a2dda19...`), Checkmk sonda `Polarita Stari zalohy` = **OK (`0.0–0.3 h`)**.
  - Geograficky oddělená off-site replikace do Frankfurtu (`polarita-restic-offsite.service`): **OK** (`23` snímků, stáří `0.01 h`, `errors: []`).
  - Plná izolovaná DR obnova (`polarita-restic-obnova.service` v `sandbox_airgap`, vč. `db_memory`, `16` DB + PITR WAL `pgBackRest`, OpenBao Raft, Paperclip 20 rolí se sekcí 7 a živými FinOps kvótami `$15`, Zulip, Gitea, Headscale, RocksDB, `muj-profil`): **OK** (`obnova_s = 154 s`, `rto_ok: true`, `rpo_s = 6.146 s`, `offsite_rpo_ok: true`), Checkmk sonda `Polarita Posledni obnova` = **OK (`0.0 h`)**.
  - Retenční cyklus hovorů (`polarita-voice-retention.service` + `MixMonitor` `r(...-in.wav)t(...-out.wav)`): **OK** (`hold_errors_count: 0`, `alerts: []`), v celém systému `0` selhaných jednotek `systemd`.
