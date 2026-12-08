#!/usr/bin/env python3
"""Připojí veřejné telefonní linky Odorik (SIP Trunk PJSIP) k ústředně Asterisk 22
(`asterisk-test`) bez otevírání veřejného portu 5060 na internetu.

Veřejná čísla Polarita s.r.o. (Praha CZ-101):
  - 796321 -> +420 217 217 313 : Jednatel (1001 / Kancelář vedení 7011)
  - 796322 -> +420 217 217 314 : Recepce  (1000 -> ve dne 1001, v noci M-10 3602)
  - 796323 -> +420 217 217 315 : Servis   (9900 / 7014 -> Oddělení 14, M-11 P1)

Tajemství žijí výhradně šifrovaně v `/etc/polarita/asterisk/odorik-creds.cred`
(`systemd-creds`, 0600). Spouští se idempotentně na `polarita-hq`.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import time

ASTERISK_CT = "asterisk-test"
ASTERISK_IP = "10.239.32.28"
CRED_FILE = Path("/etc/polarita/asterisk/odorik-creds.cred")
ZONES_NFT = Path("/etc/polarita/zones.nft")
ODORIK_NFT = Path("/etc/polarita/asterisk-odorik.nft")
ODORIK_NFT_SVC = Path("/etc/systemd/system/polarita-odorik-nft.service")

ODORIK_HOST = "sip.odorik.cz"
ODORIK_PORT = 6688  # Doporučený port Odoriku mimo rozbité SIP ALG na portu 5060
ODORIK_NETS = "81.31.45.0/24, 89.185.255.0/24"

TRUNKS = [
    {
        "line": "796321",
        "did": "217217313",
        "label": "Jednatel",
        "slug": "jednatel",
        "cred_key": "sip_796321_password",
        "prefix": "*1",
    },
    {
        "line": "796322",
        "did": "217217314",
        "label": "Recepce",
        "slug": "recepce",
        "cred_key": "sip_796322_password",
        "prefix": "*2",
    },
    {
        "line": "796323",
        "did": "217217315",
        "label": "Servis",
        "slug": "servis",
        "cred_key": "sip_796323_password",
        "prefix": "*3",
    },
]


def run(cmd: list[str], *, input_text: str | None = None, check: bool = True) -> str:
    res = subprocess.run(cmd, input=input_text, text=True, capture_output=True, check=check)
    return res.stdout


def ct_exec(shell_cmd: str, *, input_text: str | None = None) -> str:
    return run(["incus", "exec", "-T", ASTERISK_CT, "--", "sh", "-c", shell_cmd], input_text=input_text)


def load_odorik_creds() -> dict[str, str]:
    if not CRED_FILE.is_file():
        raise FileNotFoundError(
            f"Chybí šifrovaný soubor {CRED_FILE}. "
            "Zašifruj JSON pomocí `systemd-creds encrypt --name=odorik-creds - /etc/polarita/asterisk/odorik-creds.cred`."
        )
    raw = run(["systemd-creds", "decrypt", "--name=odorik-creds", str(CRED_FILE), "-"])
    data = json.loads(raw)
    for t in TRUNKS:
        if not data.get(t["cred_key"]):
            raise ValueError(f"V {CRED_FILE} chybí klíč {t['cred_key']}")
    return data


def detect_wan_iface() -> str:
    out = run(["ip", "-4", "route", "show", "default"])
    for line in out.splitlines():
        parts = line.split()
        if "dev" in parts:
            return parts[parts.index("dev") + 1]
    return "enp5s0"


def configure_firewall() -> None:
    wan = detect_wan_iface()
    print(f"=== 1. FIREWALL & NAT PRO ODORIK SIP TRUNK (pouze {ASTERISK_IP} -> {ODORIK_NETS} přes {wan}) ===")

    # 1a. Povolení v /etc/polarita/zones.nft (idempotentní)
    zones_text = ZONES_NFT.read_text(encoding="utf-8")
    marker_fwd = "# polarita-odorik-egress"
    if marker_fwd not in zones_text:
        fwd_rules = (
            f"        {marker_fwd}\n"
            f'        iifname "app_internal" oifname "{wan}" ip saddr {ASTERISK_IP} ip daddr {{ {ODORIK_NETS} }} '
            f"udp dport {{ 5060, 6688, 1024-65535 }} ct state new,established,related counter accept\n"
            f'        iifname "app_internal" oifname "{wan}" ip saddr {ASTERISK_IP} ip daddr {{ {ODORIK_NETS} }} '
            f"tcp dport {{ 5060, 5061, 6688, 6689 }} ct state new,established,related counter accept\n"
            f'        iifname "{wan}" oifname "app_internal" ip saddr {{ {ODORIK_NETS} }} ip daddr {ASTERISK_IP} '
            f"ct state established,related counter accept\n"
        )
        anchor = '        iifname @zones counter drop\n'
        if anchor not in zones_text:
            raise RuntimeError("V zones.nft nebyl nalezen kotevní řádek pro forward pravidla.")
        zones_text = zones_text.replace(anchor, fwd_rules + anchor, 1)

    marker_dns = "# polarita-odorik-dns"
    if marker_dns not in zones_text:
        dns_rules = (
            f"        {marker_dns}\n"
            f'        iifname "app_internal" ip saddr {ASTERISK_IP} ip daddr 10.239.32.1 udp dport 53 accept\n'
            f'        iifname "app_internal" ip saddr {ASTERISK_IP} ip daddr 10.239.32.1 tcp dport 53 accept\n'
        )
        dns_anchor = '        iifname @zones udp sport 68 udp dport 67 accept\n'
        if dns_anchor not in zones_text:
            raise RuntimeError("V zones.nft nebyl nalezen kotevní řádek pro DNS pravidla.")
        zones_text = zones_text.replace(dns_anchor, dns_rules + dns_anchor, 1)

    ZONES_NFT.write_text(zones_text, encoding="utf-8")
    run(["nft", "-f", str(ZONES_NFT)])

    # 1b. Vyhrazená NAT masquerade tabulka jen pro odchozí spojení asterisk-test -> Odorik
    odorik_nft_content = f"""add table ip polarita_asterisk_odorik_nat
flush table ip polarita_asterisk_odorik_nat
table ip polarita_asterisk_odorik_nat {{
    chain po_smerovani {{
        type nat hook postrouting priority srcnat + 10; policy accept;
        iifname "app_internal" oifname "{wan}" ip saddr {ASTERISK_IP} ip daddr {{ {ODORIK_NETS} }} masquerade
    }}
}}
"""
    ODORIK_NFT.write_text(odorik_nft_content, encoding="utf-8")
    os.chmod(ODORIK_NFT, 0o600)
    run(["nft", "-f", str(ODORIK_NFT)])

    # Perzistence NAT tabulky po restartu VM
    svc_content = """[Unit]
Description=NAT masquerade pro odchozí Odorik SIP Trunk z asterisk-test
After=network-online.target nftables.service

[Service]
Type=oneshot
ExecStart=/usr/sbin/nft -f /etc/polarita/asterisk-odorik.nft
RemainAfterExit=yes

[Install]
WantedBy=multi-user.target
"""
    ODORIK_NFT_SVC.write_text(svc_content, encoding="utf-8")
    run(["systemctl", "daemon-reload"])
    run(["systemctl", "enable", "polarita-odorik-nft.service"])
    print("[OK] Firewall zones.nft a NAT polarita_asterisk_odorik_nat aktivní (0 veřejných příchozích portů).")


def configure_asterisk_odorik(creds: dict[str, str]) -> None:
    print("=== 2. KONFIGURACE PJSIP TRUNKŮ A DIALPLANU ODORIK V ASTERISK 22 ===")

    # 2.0 Připnout DNS záznam sip.odorik.cz do /etc/hosts v asterisk-test (app_internal nemá volný internetový DNS)
    hosts = ct_exec("cat /etc/hosts")
    hosts_lines = [ln for ln in hosts.splitlines() if "# polarita-odorik" not in ln]
    hosts_lines.append("81.31.45.51 sip.odorik.cz # polarita-odorik")
    hosts_lines.append("89.185.255.52 sip2.odorik.cz # polarita-odorik")
    ct_exec("cat > /etc/hosts", input_text="\n".join(hosts_lines) + "\n")

    # 2a. Přidat outbound moduly do modules.conf (idempotentně)
    mods = ct_exec("cat /etc/asterisk/modules.conf")
    needed = [
        "load => res_pjsip_outbound_registration.so",
        "load => res_pjsip_outbound_authenticator_digest.so",
    ]
    changed_mods = False
    for line in needed:
        if line not in mods:
            mods = mods.replace("load => res_pjsip_registrar.so\n", f"load => res_pjsip_registrar.so\n{line}\n", 1)
            changed_mods = True
    if changed_mods:
        ct_exec("cat > /etc/asterisk/modules.conf && chown asterisk:asterisk /etc/asterisk/modules.conf && chmod 640 /etc/asterisk/modules.conf", input_text=mods)

    # 2b. Vygenerovat /etc/asterisk/pjsip_odorik.conf
    blocks = [
        "; =============================================================================",
        "; ODORIK SIP TRUNKY POLARITA s.r.o. (odchozí registrace na sip.odorik.cz:6688)",
        "; Oddělený transport na portu 5062 bez Tailscale SDP přepisu.",
        "; =============================================================================",
        "",
        "[transport-odorik-udp]",
        "type=transport",
        "protocol=udp",
        "bind=0.0.0.0:5062",
        "local_net=10.239.32.0/24",
        "local_net=127.0.0.0/8",
        "",
    ]

    for t in TRUNKS:
        line = t["line"]
        did = t["did"]
        label = t["label"]
        pw = creds[t["cred_key"]]
        ep = f"odorik-{line}"
        blocks.extend([
            f"; --- {label}: +420 {did[:3]} {did[3:6]} {did[6:]} (linka {line}) ---",
            f"[{ep}-reg]",
            "type=registration",
            "transport=transport-odorik-udp",
            f"outbound_auth={ep}-auth",
            f"server_uri=sip:{ODORIK_HOST}:{ODORIK_PORT}",
            f"client_uri=sip:{line}@{ODORIK_HOST}",
            f"outbound_proxy=sip:{ODORIK_HOST}:{ODORIK_PORT}\\;lr",
            f"contact_user={did}",
            "retry_interval=60",
            "forbidden_retry_interval=120",
            "expiration=600",
            "line=yes",
            f"endpoint={ep}",
            "",
            f"[{ep}-auth]",
            "type=auth",
            "auth_type=userpass",
            f"username={line}",
            f"password={pw}",
            "",
            f"[{ep}]",
            "type=aor",
            f"contact=sip:{ODORIK_HOST}:{ODORIK_PORT}",
            "qualify_frequency=60",
            "",
            f"[{ep}]",
            "type=endpoint",
            "transport=transport-odorik-udp",
            "context=odorik-prichozi",
            "disallow=all",
            "allow=alaw",
            "allow=ulaw",
            f"outbound_auth={ep}-auth",
            f"aors={ep}",
            f"from_user={line}",
            f"from_domain={ODORIK_HOST}",
            "direct_media=no",
            "rtp_symmetric=yes",
            "force_rport=yes",
            "rewrite_contact=yes",
            "dtmf_mode=rfc4733",
            "timers=no",
            "language=en",
            "",
        ])

    pjsip_odorik = "\n".join(blocks)
    ct_exec(
        "cat > /etc/asterisk/pjsip_odorik.conf && chown asterisk:asterisk /etc/asterisk/pjsip_odorik.conf && chmod 640 /etc/asterisk/pjsip_odorik.conf",
        input_text=pjsip_odorik,
    )

    pjsip_main = ct_exec("cat /etc/asterisk/pjsip.conf")
    if "#include pjsip_odorik.conf" not in pjsip_main:
        pjsip_main = pjsip_main.rstrip() + "\n\n#include pjsip_odorik.conf\n"
        ct_exec(
            "cat > /etc/asterisk/pjsip.conf && chown asterisk:asterisk /etc/asterisk/pjsip.conf && chmod 640 /etc/asterisk/pjsip.conf",
            input_text=pjsip_main,
        )

    # 2c. Vygenerovat /etc/asterisk/extensions_odorik.conf (příchozí + odchozí směrování)
    extensions_odorik = """
; =============================================================================
; ODORIK PŘÍCHOZÍ A ODCHOZÍ SMĚROVÁNÍ POLARITA s.r.o.
;   217217313 (796321) -> Jednatel (1001 / Kancelář vedení 7011)
;   217217314 (796322) -> Recepce  (1000 -> ve dne 1001, noc M-10 3602)
;   217217315 (796323) -> Servis   (9900 / 7014 -> Oddělení 14, M-11 P1)
; =============================================================================

[odorik-prichozi]
; --- +420 217 217 313 : Jednatel ---
exten => 217217313,1,NoOp(Prichozi hovor JEDNATEL od ${CALLERID(all)})
 same => n,Set(CALLERID(name)=Jednatel ${CALLERID(num)})
 same => n,Set(RECFILE=/var/spool/asterisk/monitor/polarita-jednatel-${STRFTIME(${EPOCH},,%Y%m%d-%H%M%S)}-${UNIQUEID})
 same => n,MixMonitor(${RECFILE}.wav,b r(${RECFILE}-in.wav) t(${RECFILE}-out.wav))
 same => n,Dial(PJSIP/1001,25,t)
 same => n,Answer()
 same => n,Wait(0.5)
 same => n,VoiceMail(1001@polarita,u)
 same => n,Hangup()

exten => 796321,1,Goto(odorik-prichozi,217217313,1)

; --- +420 217 217 314 : Recepce ---
exten => 217217314,1,NoOp(Prichozi hovor RECEPCE od ${CALLERID(all)})
 same => n,Set(CALLERID(name)=Recepce ${CALLERID(num)})
 same => n,Goto(polarita-interni,1000,1)

exten => 796322,1,Goto(odorik-prichozi,217217314,1)

; --- +420 217 217 315 : Servis ---
exten => 217217315,1,NoOp(Prichozi hovor SERVIS od ${CALLERID(all)})
 same => n,Set(CALLERID(name)=Servis ${CALLERID(num)})
 same => n,Set(RECFILE=/var/spool/asterisk/monitor/polarita-servis-${STRFTIME(${EPOCH},,%Y%m%d-%H%M%S)}-${UNIQUEID})
 same => n,MixMonitor(${RECFILE}.wav,b r(${RECFILE}-in.wav) t(${RECFILE}-out.wav))
 same => n,Dial(PJSIP/1001,25,t)
 same => n,Answer()
 same => n,Wait(0.5)
 same => n,VoiceMail(9014@polarita,u)
 same => n,Hangup()

exten => 796323,1,Goto(odorik-prichozi,217217315,1)

; Fallback podle endpointu (pokud přijde s nebo jiný DID)
exten => _[s0-9+].!,1,NoOp(Fallback Odorik endpoint=${CHANNEL(endpoint)} exten=${EXTEN})
 same => n,GotoIf($["${CHANNEL(endpoint)}" = "odorik-796321"]?odorik-prichozi,217217313,1)
 same => n,GotoIf($["${CHANNEL(endpoint)}" = "odorik-796322"]?odorik-prichozi,217217314,1)
 same => n,GotoIf($["${CHANNEL(endpoint)}" = "odorik-796323"]?odorik-prichozi,217217315,1)
 same => n,Goto(odorik-prichozi,217217314,1)

[odorik-odchozi]
; Volba odchozí identity prefixem: *1=Jednatel, *2=Recepce, *3=Servis
exten => _*1X.,1,NoOp(Odchozi hovor JEDNATEL na ${EXTEN:2})
 same => n,Set(RECFILE=/var/spool/asterisk/monitor/polarita-out-jednatel-${STRFTIME(${EPOCH},,%Y%m%d-%H%M%S)}-${UNIQUEID})
 same => n,MixMonitor(${RECFILE}.wav,b r(${RECFILE}-in.wav) t(${RECFILE}-out.wav))
 same => n,Dial(PJSIP/${EXTEN:2}@odorik-796321,60,t)
 same => n,Hangup()

exten => _*2X.,1,NoOp(Odchozi hovor RECEPCE na ${EXTEN:2})
 same => n,Set(RECFILE=/var/spool/asterisk/monitor/polarita-out-recepce-${STRFTIME(${EPOCH},,%Y%m%d-%H%M%S)}-${UNIQUEID})
 same => n,MixMonitor(${RECFILE}.wav,b r(${RECFILE}-in.wav) t(${RECFILE}-out.wav))
 same => n,Dial(PJSIP/${EXTEN:2}@odorik-796322,60,t)
 same => n,Hangup()

exten => _*3X.,1,NoOp(Odchozi hovor SERVIS na ${EXTEN:2})
 same => n,Set(RECFILE=/var/spool/asterisk/monitor/polarita-out-servis-${STRFTIME(${EPOCH},,%Y%m%d-%H%M%S)}-${UNIQUEID})
 same => n,MixMonitor(${RECFILE}.wav,b r(${RECFILE}-in.wav) t(${RECFILE}-out.wav))
 same => n,Dial(PJSIP/${EXTEN:2}@odorik-796323,60,t)
 same => n,Hangup()

; Výchozí odchozí volání: 9místná česká čísla (např. 602123456) přes Jednatel (217217313)
exten => _XXXXXXXXX,1,NoOp(Odchozi CZ hovor na ${EXTEN} pres Jednatel 217217313)
 same => n,Set(RECFILE=/var/spool/asterisk/monitor/polarita-out-${EXTEN}-${STRFTIME(${EPOCH},,%Y%m%d-%H%M%S)}-${UNIQUEID})
 same => n,MixMonitor(${RECFILE}.wav,b r(${RECFILE}-in.wav) t(${RECFILE}-out.wav))
 same => n,Dial(PJSIP/${EXTEN}@odorik-796321,60,t)
 same => n,Hangup()

; Mezinárodní formát (+420... nebo 00...)
exten => _+X.,1,NoOp(Odchozi mezinarodni hovor na ${EXTEN} pres Jednatel 217217313)
 same => n,Set(RECFILE=/var/spool/asterisk/monitor/polarita-out-intl-${STRFTIME(${EPOCH},,%Y%m%d-%H%M%S)}-${UNIQUEID})
 same => n,MixMonitor(${RECFILE}.wav,b r(${RECFILE}-in.wav) t(${RECFILE}-out.wav))
 same => n,Dial(PJSIP/00${EXTEN:1}@odorik-796321,60,t)
 same => n,Hangup()

exten => _00X.,1,NoOp(Odchozi mezinarodni hovor na ${EXTEN} pres Jednatel 217217313)
 same => n,Set(RECFILE=/var/spool/asterisk/monitor/polarita-out-intl-${STRFTIME(${EPOCH},,%Y%m%d-%H%M%S)}-${UNIQUEID})
 same => n,MixMonitor(${RECFILE}.wav,b r(${RECFILE}-in.wav) t(${RECFILE}-out.wav))
 same => n,Dial(PJSIP/${EXTEN}@odorik-796321,60,t)
 same => n,Hangup()
"""
    ct_exec(
        "cat > /etc/asterisk/extensions_odorik.conf && chown asterisk:asterisk /etc/asterisk/extensions_odorik.conf && chmod 640 /etc/asterisk/extensions_odorik.conf",
        input_text=extensions_odorik.lstrip(),
    )

    ext_main = ct_exec("cat /etc/asterisk/extensions.conf")
    changed_ext = False
    if "include => odorik-odchozi" not in ext_main:
        ext_main = ext_main.replace(
            "[polarita-interni]\n",
            "[polarita-interni]\ninclude => odorik-odchozi\n",
            1,
        )
        changed_ext = True
    if "#include extensions_odorik.conf" not in ext_main:
        ext_main = ext_main.rstrip() + "\n\n#include extensions_odorik.conf\n"
        changed_ext = True
    if changed_ext:
        ct_exec(
            "cat > /etc/asterisk/extensions.conf && chown asterisk:asterisk /etc/asterisk/extensions.conf && chmod 640 /etc/asterisk/extensions.conf",
            input_text=ext_main,
        )

    # 2d. Restart Asterisk (nový transport + outbound moduly) a ověření registrace
    print("=== 3. RESTART ASTERISKU A OVĚŘENÍ REGISTRACE U ODORIKU ===")
    ct_exec("systemctl restart asterisk")
    for attempt in range(1, 16):
        time.sleep(2)
        regs = ct_exec("asterisk -rx 'pjsip show registrations' 2>/dev/null || true")
        registered = sum(1 for ln in regs.splitlines() if "odorik-" in ln and "Registered" in ln)
        if registered == len(TRUNKS):
            print(regs.strip())
            print(f"[OK] Všechny {registered}/{len(TRUNKS)} linky Odorik jsou živě registrovány (Registered)!")
            return
        if attempt == 15:
            print(regs.strip(), file=sys.stderr)
            raise RuntimeError(f"Registrováno pouze {registered}/{len(TRUNKS)} linek Odorik.")


def main() -> int:
    creds = load_odorik_creds()
    configure_firewall()
    configure_asterisk_odorik(creds)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
