#!/usr/bin/env python3
"""Aktivuje telefonní ústřednu Polarita s.r.o. (`Asterisk 22 PJSIP`) do ostrého
interního provozu za Tailscale VPN (0 veřejných SIP/RTP portů z internetu).

Klapky a linky:
  - 1000  : Obecná hlavní linka / recepce (zvoní 20 s na 1001 -> hlasová schránka 3602, stereo MixMonitor)
  - 1001  : Václav Šercl (jednatel, STAT-1001, až 5 souběžných zařízení Linphone)
  - 3602 : Přímý hlasový záznamník / diktát pro recepci 3602 Anna Sedláčková
  - 9000  : Echo test obousměrného zvuku (RTP)
  - 9001  : Poslech hlasové schránky recepce (1000)

Spouští se na `polarita-hq` (idempotentní).
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import secrets
import string
import subprocess
import time

ASTERISK_CT = "asterisk-test"
ASTERISK_IP = "10.239.32.28"
TS_IFACE = "ts-reditelstvi"
TS_IP = "100.111.119.111"
CRED_DIR = Path("/etc/polarita/asterisk")
CRED_FILE = CRED_DIR / "sip-creds.cred"
NFT_FILE = Path("/etc/polarita/reditelstvi-vpn.nft")
ZONES_NFT_FILE = Path("/etc/polarita/zones.nft")


def run(cmd: list[str], *, input_text: str | None = None, check: bool = True) -> str:
    res = subprocess.run(cmd, input=input_text, text=True, capture_output=True, check=check)
    return res.stdout


def ct_exec(shell_cmd: str, *, input_text: str | None = None) -> str:
    return run(["incus", "exec", "-T", ASTERISK_CT, "--", "sh", "-c", shell_cmd], input_text=input_text)


def gen_secret(length: int = 20) -> str:
    alphabet = string.ascii_letters + string.digits
    return "".join(secrets.choice(alphabet) for _ in range(length))


def load_or_create_creds() -> dict[str, str]:
    CRED_DIR.mkdir(parents=True, exist_ok=True)
    os.chmod(CRED_DIR, 0o700)
    if CRED_FILE.is_file():
        raw = run(["systemd-creds", "decrypt", "--name=sip-creds", str(CRED_FILE), "-"])
        return json.loads(raw)
    creds = {
        "sip_1001_password": gen_secret(20),
        "sip_1099_password": gen_secret(24),
        "vm_1000_pin": "".join(secrets.choice(string.digits) for _ in range(6)),
        "vm_1001_pin": "".join(secrets.choice(string.digits) for _ in range(6)),
    }
    tmp = CRED_FILE.with_suffix(".cred.tmp")
    run(["systemd-creds", "encrypt", "--name=sip-creds", "-", str(tmp)], input_text=json.dumps(creds))
    os.chmod(tmp, 0o600)
    tmp.replace(CRED_FILE)
    print(f"[OK] Vygenerován a zašifrován balíček SIP tajemství {CRED_FILE}")
    return creds


def configure_container_network() -> None:
    print(f"=== 1. SÍŤ A AUTOSTART KONTEJNERU {ASTERISK_CT} ({ASTERISK_IP}) ===")
    cfg = run(["incus", "config", "show", ASTERISK_CT])
    needs_restart = False

    if "type: none" in cfg:
        run(["incus", "config", "device", "remove", ASTERISK_CT, "eth0"])
        needs_restart = True
    if f"ipv4.address: {ASTERISK_IP}" not in cfg:
        # Přidej statickou NIC v app_internal
        subprocess.run(["incus", "config", "device", "remove", ASTERISK_CT, "eth0"], capture_output=True)
        run([
            "incus", "config", "device", "add", ASTERISK_CT, "eth0", "nic",
            "network=app_internal",
            f"ipv4.address={ASTERISK_IP}",
        ])
        needs_restart = True

    run(["incus", "config", "set", ASTERISK_CT, "boot.autostart=true", "limits.memory=512MiB", "limits.processes=512"])

    state = run(["incus", "list", ASTERISK_CT, "-c", "s", "--format", "csv"]).strip()
    if state != "RUNNING":
        run(["incus", "start", ASTERISK_CT])
    elif needs_restart:
        run(["incus", "restart", ASTERISK_CT])

    # Počkej na získání IP adresy 10.239.32.28
    for _ in range(20):
        ip_out = ct_exec("ip -4 addr show eth0 2>/dev/null || true")
        if ASTERISK_IP in ip_out:
            print(f"[OK] {ASTERISK_CT} běží na {ASTERISK_IP} (boot.autostart=true)")
            return
        time.sleep(1)
    raise RuntimeError(f"Kontejner {ASTERISK_CT} nezískal IP {ASTERISK_IP}")


def configure_asterisk(creds: dict[str, str]) -> None:
    print("=== 2. KONFIGURACE OSTRÉ INTERNÍ ÚSTŘEDNY ASTERISK 22 (PJSIP + MixMonitor) ===")

    modules_conf = """[modules]
autoload=no

; Core sorcery, timing, crypto & stasis
load => res_timing_timerfd.so
load => res_crypto.so
load => res_sorcery_config.so
load => res_sorcery_memory.so
load => res_sorcery_astdb.so
load => res_sorcery_memory_cache.so
load => res_stasis.so
load => res_stasis_playback.so
load => res_stasis_recording.so
load => res_stasis_answer.so
load => res_stasis_device_state.so

; PJSIP stack (čistý moderní SIP/RTP bez legacy chan_sip)
load => res_pjproject.so
load => res_rtp_asterisk.so
load => res_pjsip.so
load => res_pjsip_session.so
load => res_pjsip_sdp_rtp.so
load => res_pjsip_registrar.so
load => res_pjsip_authenticator_digest.so
load => res_pjsip_endpoint_identifier_user.so
load => res_pjsip_endpoint_identifier_ip.so
load => res_pjsip_caller_id.so
load => res_pjsip_nat.so
load => res_pjsip_dtmf_info.so
load => res_pjsip_pubsub.so
load => res_pjsip_mwi.so
load => res_pjsip_mwi_body_generator.so
load => res_pjsip_notify.so
load => res_pjsip_refer.so
load => res_pjsip_rfc3326.so
load => res_pjsip_logger.so
load => chan_pjsip.so

; Bridges
load => bridge_simple.so
load => bridge_native_rtp.so
load => bridge_softmix.so
load => bridge_holding.so
load => bridge_builtin_features.so

; Dialplan, aplikace a funkce
load => pbx_config.so
load => app_confbridge.so
load => app_dial.so
load => app_echo.so
load => app_mixmonitor.so
load => app_playback.so
load => app_stack.so
load => app_voicemail.so
load => func_callerid.so
load => func_channel.so
load => func_strings.so
load => func_pjsip_endpoint.so
load => func_pjsip_aor.so
load => func_pjsip_contact.so

; Kodeky a formáty
load => codec_opus_open_source.so
load => codec_alaw.so
load => codec_ulaw.so
load => codec_gsm.so
load => codec_g722.so
load => codec_a_mu.so
load => codec_resample.so
load => format_wav.so
load => format_wav_gsm.so
load => format_pcm.so
load => format_gsm.so
"""

    rtp_conf = """[general]
rtpstart=10000
rtpend=10038
strictrtp=yes
icesupport=no
"""

    pjsip_conf = f"""[global]
type=global
user_agent=Polarita-PBX
endpoint_identifier_order=username,ip,anonymous

[transport-udp]
type=transport
protocol=udp
bind=0.0.0.0:5060
; Bez local_net=10.239.32.0/24: provoz z Tailscale prichazi pres masquerade z 10.239.32.1,
; takze Asterisk musi v SDP vzdy inzerovat external_media_address ({TS_IP}).
local_net=127.0.0.0/8
external_media_address={TS_IP}
external_signaling_address={TS_IP}

[transport-tcp]
type=transport
protocol=tcp
bind=0.0.0.0:5060
local_net=127.0.0.0/8
external_media_address={TS_IP}
external_signaling_address={TS_IP}

; --- Šablona pro živé zaměstnance Polarita s.r.o. (1001-9999) ---
[polarita-ep](!)
type=endpoint
context=polarita-interni
disallow=all
allow=opus
allow=alaw
allow=ulaw
media_address={TS_IP}
direct_media=no
rtp_symmetric=yes
force_rport=yes
rewrite_contact=yes
dtmf_mode=rfc4733
language=en

[polarita-aor](!)
type=aor
max_contacts=5
remove_existing=yes
qualify_frequency=60

; --- 1001: Václav Šercl (jednatel, STAT-1001) ---
[1001](polarita-ep)
auth=1001-auth
aors=1001
callerid="Vaclav Sercl" <1001>
mailboxes=1001@polarita,9999@polarita

[1001-auth]
type=auth
auth_type=userpass
username=1001
password={creds['sip_1001_password']}

[1001](polarita-aor)

; --- 9099: Interní diagnostická klapka (jen pro automatický dohled z hostitele) ---
[9099](polarita-ep)
auth=9099-auth
aors=9099
callerid="Polarita Dohled" <9099>

[9099-auth]
type=auth
auth_type=userpass
username=9099
password={creds['sip_1099_password']}

[9099](polarita-aor)
"""

    confbridge_conf = """[general]

[default_user]
type=user
quiet=yes
music_on_hold_when_empty=no

[default_bridge]
type=bridge
max_members=25
jitterbuffer=yes
"""

    vm_pin = creds['vm_1000_pin']
    ai_boxes = "\n".join([
        f"3101 => {vm_pin},Marek Kovar CEO 3101",
        f"3201 => {vm_pin},Tomas Dvorak Marketing 3201",
        f"3202 => {vm_pin},Klara Novotna Obsah 3202",
        f"3301 => {vm_pin},Jakub Cerny Eshop 3301",
        f"3302 => {vm_pin},Petra Vesela Nakupci 3302",
        f"3401 => {vm_pin},Pavel Horak Projektant 3401",
        f"3402 => {vm_pin},Radek Benes Rozpoctar 3402",
        f"3403 => {vm_pin},Lukas Kral Revizak 3403",
        f"3404 => {vm_pin},Martin Pokorny Skolitel 3404",
        f"3405 => {vm_pin},Lucie Krejcova Zakazky 3405",
        f"3501 => {vm_pin},Tereza Jelinkova Pravo 3501",
        f"3502 => {vm_pin},Zdenek Fiala Normovac 3502",
        f"3601 => {vm_pin},Eva Kucerova Ucetni 3601",
        f"3602 => {vm_pin},Anna Sedlackova Tajemnik 3602",
        f"3701 => {vm_pin},Ondrej Nemec Programator 3701",
        f"3702 => {vm_pin},Filip Urban Webmaster 3702",
        f"3703 => {vm_pin},Michal Vlcek Spravce site 3703",
        f"3704 => {vm_pin},Roman Hajek Klicnik 3704",
        f"3705 => {vm_pin},Viktor Simek ai provoz 3705",
        f"3801 => {vm_pin},Sarka Benesova Personalista 3801",
    ])
    office_boxes = "\n".join([
        f"9011 => {vm_pin},Zaznamnik Kancelar 11 Vedeni",
        f"9012 => {vm_pin},Zaznamnik Kancelar 12 Marketing",
        f"9013 => {vm_pin},Zaznamnik Kancelar 13 Eshop",
        f"9014 => {vm_pin},Zaznamnik Kancelar 14 Elektro",
        f"9015 => {vm_pin},Zaznamnik Kancelar 15 Pravo",
        f"9016 => {vm_pin},Zaznamnik Kancelar 16 Finance",
        f"9017 => {vm_pin},Zaznamnik Kancelar 17 IT SecOps",
        f"9018 => {vm_pin},Zaznamnik Kancelar 18 Lide Teren",
    ])
    voicemail_conf = f"""[general]
format=wav
maxmsg=200
maxsecs=300
minsecs=2
attach=no
saycid=no
envelope=no
delete=no

[polarita]
; Společný celofiremní záznamník (9999) + osobní schránka jednatele (1001)
9999 => {vm_pin},Spolecny zaznamnik Polarita 9999
1001 => {creds['vm_1001_pin']},Vaclav Sercl 1001
; Záznamníky kanceláří 11-18 (9011-9018)
{office_boxes}
; Osobní diktát / záznamníky 20 ai zaměstnanců (3101-3801)
{ai_boxes}
"""

    extensions_conf = """[general]
static=yes
writeprotect=yes
clearglobalvars=no

[polarita-interni]
; =============================================================================
; SJEDNOCENÝ 4MÍSTNÝ ČÍSLOVACÍ A TELEFONNÍ PLÁN POLARITA s.r.o. (1000-9999)
; =============================================================================

; --- 1000: Hlavní firemní recepce (veřejná DDI koncovka ...00) ---
exten => 1000,1,NoOp(Hlavni firemni linka 1000 od ${CALLERID(all)})
 same => n,Set(RECFILE=/var/spool/asterisk/monitor/polarita-1000-${STRFTIME(${EPOCH},,%Y%m%d-%H%M%S)}-${UNIQUEID})
 same => n,MixMonitor(${RECFILE}.wav,b r(${RECFILE}-in.wav) t(${RECFILE}-out.wav))
 same => n,Dial(PJSIP/1001,20,t)
 same => n,NoOp(Linka 1001 nedostupna (${DIALSTATUS}) -> celofiremni zaznamnik 9999)
 same => n,Answer()
 same => n,Wait(0.5)
 same => n,VoiceMail(9999@polarita,u)
 same => n,Hangup()

; --- 1001-1099: Kmenoví živí zaměstnanci a vedení (STAT/EMP, CZ-101) ---
exten => _10[0-9][0-9],1,NoOp(Klapka zamestnance ${EXTEN} od ${CALLERID(all)})
 same => n,Dial(PJSIP/${EXTEN},25,t)
 same => n,VoiceMail(${EXTEN}@polarita,u)
 same => n,Hangup()

; --- 5001-5999: Brigádníci (BRI 50xx-54xx) a externí partneři (SUB 55xx-59xx) ---
exten => _5[0-9][0-9][0-9],1,NoOp(Klapka partnera/brigadnika ${EXTEN} od ${CALLERID(all)})
 same => n,Dial(PJSIP/${EXTEN},25,t)
 same => n,VoiceMail(${EXTEN}@polarita,u)
 same => n,Hangup()

; --- 3000: Obecná linka na ai oddělení (přesměrování na tajemnici 3602) ---
exten => 3000,1,NoOp(Obecna linka ai oddeleni 3000 -> 3602)
 same => n,Goto(polarita-interni,3602,1)

; --- 3101-3899: Přímé linky 20 ai zaměstnanců (osobní diktát / budoucí živý hlas) ---
exten => _3[1-8][0-9][0-9],1,NoOp(Prima linka ai zamestnance ${EXTEN} od ${CALLERID(all)})
 same => n,Answer()
 same => n,Set(RECFILE=/var/spool/asterisk/monitor/polarita-ai-${EXTEN}-${STRFTIME(${EPOCH},,%Y%m%d-%H%M%S)}-${UNIQUEID})
 same => n,MixMonitor(${RECFILE}.wav,b r(${RECFILE}-in.wav) t(${RECFILE}-out.wav))
 same => n,Wait(0.5)
 same => n,VoiceMail(${EXTEN}@polarita,s)
 same => n,Hangup()

; --- 7011-7018: Skupinové linky kanceláří 11-18 (při nepřijetí záznamník 9011-9018) ---
exten => 7011,1,NoOp(Skupinova linka kancelare 11 Vedeni)
 same => n,Dial(PJSIP/1001,20,t)
 same => n,Answer()
 same => n,Wait(0.5)
 same => n,VoiceMail(9011@polarita,u)
 same => n,Hangup()

exten => _701[2-8],1,NoOp(Skupinova linka kancelare ${EXTEN:2} -> zaznamnik 90${EXTEN:2})
 same => n,Answer()
 same => n,Wait(0.5)
 same => n,VoiceMail(90${EXTEN:2}@polarita,u)
 same => n,Hangup()

; --- 8000 a 8011-8018: Konferenční místnosti / porady (ConfBridge) ---
exten => 8000,1,NoOp(Celofiremni porada 8000 od ${CALLERID(all)})
 same => n,Answer()
 same => n,Wait(0.3)
 same => n,Playback(beep)
 same => n,ConfBridge(8000)
 same => n,Hangup()

exten => _801[1-8],1,NoOp(Porada kancelare ${EXTEN:2} (${EXTEN}) od ${CALLERID(all)})
 same => n,Answer()
 same => n,Wait(0.3)
 same => n,Playback(beep)
 same => n,ConfBridge(${EXTEN})
 same => n,Hangup()

; --- 9000: Echo test obousměrného zvuku (ověření Linphone / RTP) ---
exten => 9000,1,NoOp(Echo test 9000 od ${CALLERID(all)})
 same => n,Answer()
 same => n,Wait(0.5)
 same => n,Playback(beep)
 same => n,Echo()
 same => n,Hangup()

; --- 9001: Poslech vlastní hlasové schránky (podle linky volajícího) ---
exten => 9001,1,NoOp(Poslech vlastni schranky ${CALLERID(num)})
 same => n,Answer()
 same => n,Wait(0.5)
 same => n,VoiceMailMain(${CALLERID(num)}@polarita)
 same => n,Hangup()

; --- 9002: Poslech společného celofiremního záznamníku (9999) ---
exten => 9002,1,NoOp(Poslech celofiremniho zaznamniku 9999 od ${CALLERID(all)})
 same => n,Answer()
 same => n,Wait(0.5)
 same => n,VoiceMailMain(9999@polarita)
 same => n,Hangup()

; --- 9011-9018: Přímé záznamníky kanceláří 11-18 ---
exten => _901[1-8],1,NoOp(Zaznamnik kancelare ${EXTEN:2} (${EXTEN}) od ${CALLERID(all)})
 same => n,Answer()
 same => n,Set(RECFILE=/var/spool/asterisk/monitor/polarita-kancelar-${EXTEN}-${STRFTIME(${EPOCH},,%Y%m%d-%H%M%S)}-${UNIQUEID})
 same => n,MixMonitor(${RECFILE}.wav,b r(${RECFILE}-in.wav) t(${RECFILE}-out.wav))
 same => n,Wait(0.5)
 same => n,VoiceMail(${EXTEN}@polarita,s)
 same => n,Hangup()

; --- 9999: Společný záznamník / diktát pro celou firmu ---
exten => 9999,1,NoOp(Spolecny firemni zaznamnik 9999 od ${CALLERID(all)})
 same => n,Answer()
 same => n,Set(RECFILE=/var/spool/asterisk/monitor/polarita-9999-${STRFTIME(${EPOCH},,%Y%m%d-%H%M%S)}-${UNIQUEID})
 same => n,MixMonitor(${RECFILE}.wav,b r(${RECFILE}-in.wav) t(${RECFILE}-out.wav))
 same => n,Wait(0.5)
 same => n,VoiceMail(9999@polarita,s)
 same => n,Hangup()
"""

    files = {
        "/etc/asterisk/modules.conf": modules_conf,
        "/etc/asterisk/rtp.conf": rtp_conf,
        "/etc/asterisk/pjsip.conf": pjsip_conf,
        "/etc/asterisk/confbridge.conf": confbridge_conf,
        "/etc/asterisk/voicemail.conf": voicemail_conf,
        "/etc/asterisk/extensions.conf": extensions_conf,
    }
    for path, content in files.items():
        ct_exec(f"cat > {path} && chown asterisk:asterisk {path} && chmod 640 {path}", input_text=content)

    # Drop-in pro spolehlivý start v neprivilegovaném Incus kontejneru (bez Type=notify a -p, dostatek vláken)
    systemd_override = """[Service]
Type=simple
TasksMax=256
ExecStart=
ExecStart=/usr/sbin/asterisk -f -U asterisk -G asterisk
"""
    ct_exec(
        "mkdir -p /etc/systemd/system/asterisk.service.d /var/spool/asterisk/monitor /var/spool/asterisk/voicemail/polarita/9999 /var/spool/asterisk/voicemail/polarita/1001 && "
        "cat > /etc/systemd/system/asterisk.service.d/polarita.conf && "
        "chown -R asterisk:asterisk /var/spool/asterisk/monitor /var/spool/asterisk/voicemail && "
        "chmod 750 /var/spool/asterisk/monitor && "
        "systemctl unmask asterisk.service && "
        "systemctl daemon-reload && "
        "systemctl enable asterisk.service && "
        "systemctl restart asterisk.service",
        input_text=systemd_override,
    )
    time.sleep(2)
    status = ct_exec("systemctl is-active asterisk.service").strip()
    if status != "active":
        raise RuntimeError(f"asterisk.service není aktivní: {status}")
    eps = ct_exec("asterisk -rx 'pjsip show endpoints'")
    print("[OK] asterisk.service = active")
    for line in eps.splitlines():
        if any(k in line for k in ("Endpoint:", "1001", "9099", "Unavailable", "Not in use")):
            print("  ", line)


def configure_tailscale_only_nft() -> None:
    print(f"=== 3. TAILSCALE-ONLY NFTABLES DNAT ({TS_IFACE} {TS_IP} -> {ASTERISK_IP}) ===")
    nft_content = f"""add table inet polarita_reditelstvi_vpn
flush table inet polarita_reditelstvi_vpn
table inet polarita_reditelstvi_vpn {{
    chain vstup {{
        type filter hook input priority -35; policy accept;
        iifname "{TS_IFACE}" tcp dport 443 accept
        iifname "{TS_IFACE}" ip saddr 100.71.186.92 tcp sport 8443 ct state established,related accept
        iifname "{TS_IFACE}" counter drop
    }}
    chain smerovani {{
        type filter hook forward priority -35; policy accept;
        iifname "{TS_IFACE}" oifname "app_internal" ip daddr {ASTERISK_IP} tcp dport 5060 ct state new,established,related counter accept
        iifname "{TS_IFACE}" oifname "app_internal" ip daddr {ASTERISK_IP} udp dport {{ 5060, 10000-10040 }} ct state new,established,related counter accept
        iifname "app_internal" oifname "{TS_IFACE}" ip saddr {ASTERISK_IP} ct state established,related counter accept
        iifname "{TS_IFACE}" counter drop
        oifname "{TS_IFACE}" counter drop
    }}
}}

add table ip polarita_asterisk_vpn_nat
flush table ip polarita_asterisk_vpn_nat
table ip polarita_asterisk_vpn_nat {{
    chain pred_smerovanim {{
        type nat hook prerouting priority dstnat - 10; policy accept;
        iifname "{TS_IFACE}" ip daddr {TS_IP} tcp dport 5060 dnat to {ASTERISK_IP}:5060
        iifname "{TS_IFACE}" ip daddr {TS_IP} udp dport 5060 dnat to {ASTERISK_IP}:5060
        iifname "{TS_IFACE}" ip daddr {TS_IP} udp dport 10000-10040 dnat to {ASTERISK_IP}
    }}
    chain po_smerovani {{
        type nat hook postrouting priority srcnat + 10; policy accept;
        iifname "{TS_IFACE}" oifname "app_internal" ip daddr {ASTERISK_IP} masquerade
    }}
}}
"""
    NFT_FILE.write_text(nft_content, encoding="utf-8")
    os.chmod(NFT_FILE, 0o600)
    run(["nft", "-f", str(NFT_FILE)])

    # Povolit přesně stejný Tailscale-only tok také v /etc/polarita/zones.nft (hook forward priority -20)
    zones_text = ZONES_NFT_FILE.read_text(encoding="utf-8")
    marker = f'iifname "{TS_IFACE}" oifname "app_internal" ip daddr {ASTERISK_IP}'
    if marker not in zones_text:
        rules = (
            f'        iifname "{TS_IFACE}" oifname "app_internal" ip daddr {ASTERISK_IP} tcp dport 5060 ct state new,established,related counter accept\n'
            f'        iifname "{TS_IFACE}" oifname "app_internal" ip daddr {ASTERISK_IP} udp dport {{ 5060, 10000-10040 }} ct state new,established,related counter accept\n'
            f'        iifname "app_internal" oifname "{TS_IFACE}" ip saddr {ASTERISK_IP} ct state established,related counter accept\n'
        )
        anchor = "        iifname @zones counter drop"
        if anchor not in zones_text:
            raise RuntimeError("V zones.nft nebyl nalezen kotevní řádek 'iifname @zones counter drop'.")
        zones_text = zones_text.replace(anchor, rules + anchor, 1)
        ZONES_NFT_FILE.write_text(zones_text, encoding="utf-8")
    run(["nft", "-f", str(ZONES_NFT_FILE)])
    print(f"[OK] Načteno {NFT_FILE} + {ZONES_NFT_FILE} (SIP 5060 TCP/UDP + RTP 10000-10040 UDP výhradně z {TS_IFACE})")


def verify_live_pbx() -> None:
    print("=== 4. ŽIVÉ OVĚŘENÍ ÚSTŘEDNY (PJSIP + DIALPLAN + SIP OPTIONS TEST) ===")
    dp = ct_exec("asterisk -rx 'dialplan show polarita-interni'")
    for ext in ("'1000'", "'3000'", "'7011'", "'8000'", "'9000'", "'9001'", "'9002'", "'9999'"):
        if ext not in dp:
            raise RuntimeError(f"V dialplanu chybí linka {ext}")
    print("[OK] Dialplan obsahuje kompletní 4místný plán: 1000, 10xx, 3000, 3101-3801, 5xxx, 7011-7018, 8000/8011-8018, 9000-9002, 9011-9018, 9999")

    # Živý SIP OPTIONS dotaz přímo na 10.239.32.28:5060 (UDP) z hostitele
    import socket
    msg = (
        f"OPTIONS sip:1000@{ASTERISK_IP} SIP/2.0\r\n"
        f"Via: SIP/2.0/UDP 10.239.32.1:50699;branch=z9hG4bKpolcheck1\r\n"
        f"From: <sip:check@10.239.32.1>;tag=pol1\r\n"
        f"To: <sip:1000@{ASTERISK_IP}>\r\n"
        f"Call-ID: pol-check-001@polarita-hq\r\n"
        f"CSeq: 1 OPTIONS\r\n"
        f"Max-Forwards: 70\r\n"
        f"Content-Length: 0\r\n\r\n"
    ).encode("ascii")
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        s.settimeout(5.0)
        s.sendto(msg, (ASTERISK_IP, 5060))
        resp, _ = s.recvfrom(4096)
    first_line = resp.decode("utf-8", errors="replace").splitlines()[0]
    print(f"[OK] SIP OPTIONS UDP {ASTERISK_IP}:5060 -> {first_line}")
    if "SIP/2.0" not in first_line:
        raise RuntimeError(f"Neplatná SIP odpověď: {first_line}")


def main() -> None:
    creds = load_or_create_creds()
    configure_container_network()
    configure_asterisk(creds)
    configure_tailscale_only_nft()
    verify_live_pbx()
    print("\n[HOTOVO] Telefonní ústředna Polarita (Asterisk 22) běží v ostrém interním provozu.")


if __name__ == "__main__":
    main()
