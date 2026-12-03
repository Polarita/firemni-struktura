# Telefonní ústředna Polarita s.r.o. (`Asterisk 22 PJSIP`) — ostrý interní provoz

Telefonní ústředna **Asterisk 22** (`asterisk-test`, statická IP `10.239.32.28` v zóně `app_internal`, `boot.autostart=true`) běží v **ostrém interním provozu** za šifrovanou sítí **Tailscale VPN** (`0` veřejných SIP/RTP portů z internetu).

## 1. Číselný plán a linky firmy (`[polarita-interni]`)

| Linka / klapka | Účel | Chování |
| :--- | :--- | :--- |
| **`1000`** | **Obecná hlavní linka / Recepce Polarita s.r.o.** | Zapne stereo nahrávání `MixMonitor` (`-in.wav` / `-out.wav` do `/var/spool/asterisk/monitor/`), zvoní **20 s** na lince **`1001`** (jednatel — všechna přihlášená zařízení najednou), při nepřijetí spadne do hlasové schránky recepce `1000` (`16002 Anna Sedláčková`). |
| **`1001`** | **Václav Šercl (`STAT-1001`, jednatel)** | Přímá klapka jednatele (až `5` souběžných zařízení Linphone: mobil + PC + notebook), při nepřijetí po `25 s` hlasová schránka `1001`. |
| **`16002`** | **Přímý hlasový záznamník / diktát (`16002 Anna Sedláčková`)** | Okamžitý záznam hlasového vzkazu či diktátu do hlasové schránky `1000` + stereo `MixMonitor`. |
| **`9000`** | **Echo test obousměrného zvuku (RTP)** | Přehraje pípnutí a okamžitě vrací zpět vlastní hlas volajícího (rychlý test mikrofonu, sluchátka a RTP přes VPN). |
| **`9001`** | **Poslech hlasové schránky recepce (`1000`)** | Přihlášení do `VoiceMailMain(1000@polarita)` pomocí 6místného PINu. |
| `1002`–`9999` | Budoucí živí zaměstnanci (`EMP` / `BRI` / `SUB`) | Osobní SIP klapka se vždy shoduje se 4místným osobním číslem (`novy-zamestnanec.py`). |

## 2. Připojení aplikace Linphone (Android / iOS / Windows / Linux)

1. Na zařízení zapněte **Tailscale VPN** (stejný účet, jako používáte pro `reditelstvi.polarita.cz`).
2. V aplikaci **Linphone** zvolte **Použít SIP účet** (*Use SIP account*) a vyplňte:
   - **Uživatelské jméno (Username):** `1001`
   - **Doména / SIP server (Domain):** `reditelstvi.polarita.cz` *(nebo přímo IP `100.111.119.111`)*
   - **Transport:** `UDP` nebo `TCP` (port `5060` — provoz je end-to-end šifrovaný v tunelu Tailscale WireGuard)
   - **Heslo (Password):** uloženo zašifrovaně na `polarita-hq` v `/etc/polarita/asterisk/sip-creds.cred` (`systemd-creds`, nikdy není v Gitu ani ve Vaultu).
     - Bezpečné zobrazení na vyžádání z `polarita-hq`:
       ```bash
       sudo systemd-creds decrypt --name=sip-creds /etc/polarita/asterisk/sip-creds.cred -
       ```
3. Po zobrazení zelené ikony **Připojeno (`Registered`)** vytočte:
   - **`9000`** pro okamžitý test obousměrného zvuku,
   - **`1000`** pro test hlavní linky recepce (spadne do záznamníku `16002`),
   - **`9001`** pro poslech vzkazů (PIN `vm_1000_pin` ze stejného šifrovaného balíčku).

## 3. Síťová bezpečnost a provozní parametry

- **Zero Public Exposure:** Ústředna je dostupná **výhradně přes rozhraní `ts-reditelstvi` (`100.111.119.111`)** pomocí DNAT pravidel v `/etc/polarita/reditelstvi-vpn.nft` a `/etc/polarita/zones.nft` (`tcp/udp 5060` + `udp 10000-10040`). Z veřejného internetu není otevřený jediný SIP ani RTP port.
- **Minimalizace útočné plochy:** `modules.conf` používá `autoload=no` (načteno výhradně čisté jádro `PJSIP`, `RTP`, `MixMonitor`, `VoiceMail`, `Echo` a kodeky `Opus / A-law / u-law`, bez legacy `chan_sip`).
- **Zdroje a nasazení:** idempotentní skript `nasazeni/produkce/zapni-asterisk.py` (nasazen na `polarita-hq:/srv/polarita/infra/produkce/zapni-asterisk.py`), `limits.memory=512MiB`, `limits.processes=512`, `TasksMax=256`.
- **Budoucí připojení vnějšího `SIP Trunku` (`DID`):** až bude sjednán český VoIP `SIP Trunk` (`SIPS/SRTP`), doplní se do `pjsip.conf` jen jeden odchozí registrační blok a směrování příchozího `DID` na linku `1000` — stávající klapky a Linphone zůstanou beze změny.
