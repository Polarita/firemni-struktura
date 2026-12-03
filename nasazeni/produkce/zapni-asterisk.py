#!/usr/bin/env python3
"""Aktivuje telefonní ústřednu Polarita s.r.o. (`Asterisk 22 PJSIP`) do ostrého
interního provozu za Tailscale VPN (0 veřejných SIP/RTP portů z internetu).

Klapky a linky:
  - 1000  : Obecná hlavní linka / recepce (zvoní 20 s na 1001 -> hlasová schránka 16002, stereo MixMonitor)
  - 1001  : Václav Šercl (jednatel, STAT-1001, až 5 souběžných zařízení Linphone)
  - 16002 : Přímý hlasový záznamník / diktát pro recepci 16002 Anna Sedláčková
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
mailboxes=1001@polarita,1000@polarita

[1001-auth]
type=auth
auth_type=userpass
username=1001
password={creds['sip_1001_password']}

[1001](polarita-aor)

; --- 1099: Interní diagnostická klapka (jen pro automatický dohled z hostitele) ---
[1099](polarita-ep)
auth=1099-auth
aors=1099
callerid="Polarita Dohled" <1099>

[1099-auth]
type=auth
auth_type=userpass
username=1099
password={creds['sip_1099_password']}

[1099](polarita-aor)
"""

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
1000 => {creds['vm_1000_pin']},Recepce Polarita 16002
1001 => {creds['vm_1001_pin']},Vaclav Sercl 1001
"""

    extensions_conf = """[general]
static=yes
writeprotect=yes
clearglobalvars=no

[polarita-interni]
; --- 1000: Obecná hlavní linka / Recepce Polarita s.r.o. ---
; Zvoní 20 s na klapce 1001 (jednatel); při nepřijetí spadne do hlasové schránky recepce 16002.
exten => 1000,1,NoOp(Hlavni firemni linka 1000 od ${CALLERID(all)})
 same => n,Set(RECFILE=/var/spool/asterisk/monitor/polarita-1000-${STRFTIME(${EPOCH},,%Y%m%d-%H%M%S)}-${UNIQUEID})
 same => n,MixMonitor(${RECFILE}.wav,b r(${RECFILE}-in.wav) t(${RECFILE}-out.wav))
 same => n,Dial(PJSIP/1001,20,t)
 same => n,NoOp(Linka 1001 nedostupna (${DIALSTATUS}) -> recepce 16002 / hlasova schranka 1000)
 same => n,Answer()
 same => n,Wait(0.5)
 same => n,VoiceMail(1000@polarita,u)
 same => n,Hangup()

; --- 1001: Přímá klapka Václav Šercl (STAT-1001) ---
exten => 1001,1,NoOp(Prima klapka 1001 od ${CALLERID(all)})
 same => n,Dial(PJSIP/1001,25,t)
 same => n,VoiceMail(1001@polarita,u)
 same => n,Hangup()

; --- 16002: Přímý hlasový záznamník / diktát pro recepci 16002 Anna Sedláčková ---
exten => 16002,1,NoOp(Prima recepce a diktat 16002 od ${CALLERID(all)})
 same => n,Answer()
 same => n,Set(RECFILE=/var/spool/asterisk/monitor/polarita-16002-${STRFTIME(${EPOCH},,%Y%m%d-%H%M%S)}-${UNIQUEID})
 same => n,MixMonitor(${RECFILE}.wav,b r(${RECFILE}-in.wav) t(${RECFILE}-out.wav))
 same => n,Wait(0.5)
 same => n,VoiceMail(1000@polarita,s)
 same => n,Hangup()

; --- 9000: Echo test obousměrného zvuku (ověření Linphone / RTP) ---
exten => 9000,1,NoOp(Echo test 9000 od ${CALLERID(all)})
 same => n,Answer()
 same => n,Wait(0.5)
 same => n,Playback(beep)
 same => n,Echo()
 same => n,Hangup()

; --- 9001: Poslech hlasové schránky recepce (1000) ---
exten => 9001,1,NoOp(Poslech schranky 1000 od ${CALLERID(all)})
 same => n,Answer()
 same => n,Wait(0.5)
 same => n,VoiceMailMain(1000@polarita)
 same => n,Hangup()
"""

    files = {
        "/etc/asterisk/modules.conf": modules_conf,
        "/etc/asterisk/rtp.conf": rtp_conf,
        "/etc/asterisk/pjsip.conf": pjsip_conf,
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
        "mkdir -p /etc/systemd/system/asterisk.service.d /var/spool/asterisk/monitor /var/spool/asterisk/voicemail/polarita/1000 /var/spool/asterisk/voicemail/polarita/1001 && "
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
        if any(k in line for k in ("Endpoint:", "1001", "1099", "Unavailable", "Not in use")):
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
    for ext in ("'1000'", "'1001'", "'16002'", "'9000'", "'9001'"):
        if ext not in dp:
            raise RuntimeError(f"V dialplanu chybí linka {ext}")
    print("[OK] Dialplan obsahuje všechny ostré linky: 1000, 1001, 16002, 9000, 9001")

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
