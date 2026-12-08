#!/usr/bin/env python3
"""Idempotentní nasazení noční 24/7 telefonní recepční 3602 (`voice-agent`, M-10).

Spouští se na hostiteli `polarita-hq` jako root:
  python3 nasad-voice-agent.py [--dry-run] [--image images:debian/13]

Provádí:
  1. Vytvoří čistý Incus kontejner `voice-agent` (bez přípony `-test`) v síti
     `app_internal` se statickou IP `10.239.32.29`, `boot.autostart=true`,
     `limits.memory=512MiB`, `limits.processes=256`.
  2. Nasadí `polarita_voice_agent.py` a `polarita-voice-agent.service` do `voice-agent`,
     vytvoří neprivilegovaného uživatele `polarita-voice` a spustí službu (`active`).
  3. V `/etc/polarita/zones.nft` povolí komunikaci
     `asterisk-test (10.239.32.28) <-> voice-agent (10.239.32.29)` na TCP `9092` (`AudioSocket`).
  4. V `asterisk-test` povolí `app_audiosocket.so` (pokud je dostupný) a přidá
     `/etc/asterisk/extensions_voice_agent.conf` pro pilotní linky `3000` / `9900`
     i volitelný noční přepínač veřejné linky `217217314` (`Recepce`, mimo `Po–Pá 07:00–17:00`,
     vypínatelný proměnnou `VOICE_AGENT_NIGHT_ENABLED=1` s fail-safe fallbackem na záznamník).
"""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import subprocess
import sys
import time
import urllib.request

HERE = Path(__file__).resolve().parent
AGENT_PY = HERE / "polarita_voice_agent.py"
AGENT_SERVICE = HERE / "polarita-voice-agent.service"

VOICE_CT = "voice-agent"
VOICE_IP = "10.239.32.29"
VOICE_PORT = 9092
VOICE_HEALTH_PORT = 9093
DEFAULT_IMAGE = os.environ.get("POLARITA_VOICE_IMAGE", "images:debian/13")

ASTERISK_CT = "asterisk-test"
ASTERISK_IP = "10.239.32.28"
ZONES_NFT = Path("/etc/polarita/zones.nft")

ZONES_MARKER = "# polarita-voice-agent-audiosocket"


def run(cmd: list[str], *, input_text: str | None = None, check: bool = True) -> str:
    res = subprocess.run(cmd, input=input_text, text=True, capture_output=True, check=check)
    return res.stdout


def ct_exec(ct: str, shell_cmd: str, *, input_text: str | None = None, check: bool = True) -> str:
    return run(
        ["incus", "exec", "-T", ct, "--", "sh", "-c", shell_cmd],
        input_text=input_text,
        check=check,
    )


def render_zones_nft_with_voice_agent(zones_text: str) -> str:
    """Idempotentně doplní pravidla AudioSocket (`10.239.32.28 <-> 10.239.32.29:9092`) do `zones.nft`."""
    if ZONES_MARKER in zones_text:
        return zones_text

    rules = (
        f"        {ZONES_MARKER}\n"
        f'        iifname "app_internal" oifname "app_internal" ip saddr {ASTERISK_IP} ip daddr {VOICE_IP} '
        f"tcp dport {VOICE_PORT} ct state new,established,related counter accept\n"
        f'        iifname "app_internal" oifname "app_internal" ip saddr {VOICE_IP} ip daddr {ASTERISK_IP} '
        f"tcp sport {VOICE_PORT} ct state established,related counter accept\n"
    )
    anchor = "        iifname @zones counter drop\n"
    if anchor not in zones_text:
        raise RuntimeError("V /etc/polarita/zones.nft nebyl nalezen kotevní řádek 'iifname @zones counter drop'.")
    return zones_text.replace(anchor, rules + anchor, 1)


def patch_modules_conf(modules_text: str, *, audiosocket_available: bool) -> str:
    """Idempotentně povolí `app_audiosocket.so` v `/etc/asterisk/modules.conf`, pokud je dostupný."""
    if not audiosocket_available:
        return modules_text
    load_line = "load => app_audiosocket.so"
    if load_line in modules_text:
        return modules_text
    if "load => app_voicemail.so\n" in modules_text:
        return modules_text.replace(
            "load => app_voicemail.so\n",
            f"load => app_voicemail.so\n{load_line}\n",
            1,
        )
    return modules_text.rstrip() + f"\n{load_line}\n"


def render_extensions_voice_agent_conf(*, audiosocket_available: bool = True) -> str:
    """Vygeneruje `/etc/asterisk/extensions_voice_agent.conf` s pilotem 3000/9900 a nočním 217217314."""
    has_as = "1" if audiosocket_available else "0"
    return f"""; =============================================================================
; NOČNÍ 24/7 TELEFONNÍ RECEPČNÍ 3602 (`voice-agent`, Balíček S5 / Blok 17)
; Generováno skriptem nasad-voice-agent.py. Vypínatelné přes VOICE_AGENT_NIGHT_ENABLED.
; =============================================================================

[globals]
VOICE_AGENT_NIGHT_ENABLED=1
VOICE_AGENT_HOST={VOICE_IP}
VOICE_AGENT_PORT={VOICE_PORT}
VOICE_AGENT_AUDIOSOCKET_READY={has_as}

[polarita-voice-agent-3602]
exten => s,1,NoOp(Hlasova ai recepcni 3602 od ${{CALLERID(all)}} -> ${{VOICE_AGENT_HOST}}:${{VOICE_AGENT_PORT}})
 same => n,GotoIf($["${{VOICE_AGENT_NIGHT_ENABLED}}" != "1"]?fallback)
 same => n,GotoIf($["${{VOICE_AGENT_AUDIOSOCKET_READY}}" != "1"]?fallback)
 same => n,Answer()
 same => n,Set(RECFILE=/var/spool/asterisk/monitor/polarita-voice3602-${{STRFTIME(${{EPOCH}},,%Y%m%d-%H%M%S)}}-${{UNIQUEID}})
 same => n,MixMonitor(${{RECFILE}}.wav,b r(${{RECFILE}}-in.wav) t(${{RECFILE}}-out.wav))
 same => n,Set(VOICE_UUID=${{SHELL(cat /proc/sys/kernel/random/uuid | tr -d '\\n')}})
 same => n,TryExec(AudioSocket(${{VOICE_UUID}},${{VOICE_AGENT_HOST}}:${{VOICE_AGENT_PORT}}))
 same => n,NoOp(AudioSocket skoncil s TRYSTATUS=${{TRYSTATUS}} -> fail-safe kontrola)
 same => n,GotoIf($["${{TRYSTATUS}}" = "SUCCESS"]?done:fallback)
 same => n(fallback),NoOp(Fail-safe fallback recepce 3602 na hlasovou schranku / pohotovost)
 same => n,Answer()
 same => n,Wait(0.5)
 same => n,VoiceMail(3602@polarita,u)
 same => n,VoiceMail(9999@polarita,u)
 same => n(done),Hangup()

[polarita-voice-agent-pilot]
; Interní pilotní linky pro hlasovou recepční 3602
exten => 3000,1,NoOp(Pilotni linka ai recepce 3000 -> voice-agent 3602)
 same => n,Goto(polarita-voice-agent-3602,s,1)

exten => 9900,1,NoOp(Pilotni 24/7 linka 9900 -> voice-agent 3602)
 same => n,Goto(polarita-voice-agent-3602,s,1)

[polarita-voice-agent-recepce-noc]
; Volitelný noční přepínač na veřejné lince +420 217 217 314 (Recepce)
; Pracovní doba Po–Pá 07:00–17:00 -> živá obsluha (1000 -> 1001), mimo prac. dobu -> 3602
exten => 217217314,1,NoOp(Recepce 217217314 casovy prepinac od ${{CALLERID(all)}})
 same => n,GotoIfTime(07:00-17:00,mon-fri,*,*?den:noc)
 same => n(den),NoOp(Pracovni doba Po-Pa 07:00-17:00 -> linka 1000)
 same => n,Goto(polarita-interni,1000,1)
 same => n(noc),NoOp(Mimo pracovni dobu -> kontrola VOICE_AGENT_NIGHT_ENABLED=${{VOICE_AGENT_NIGHT_ENABLED}})
 same => n,GotoIf($["${{VOICE_AGENT_NIGHT_ENABLED}}" = "1"]?ai_noc:noc_fallback)
 same => n(ai_noc),Goto(polarita-voice-agent-3602,s,1)
 same => n(noc_fallback),NoOp(Nocni ai recepcni vypnuta -> fail-safe zaznamnik 9999)
 same => n,Answer()
 same => n,Wait(0.5)
 same => n,VoiceMail(9999@polarita,u)
 same => n,Hangup()
"""


def patch_extensions_conf(ext_text: str) -> str:
    """Idempotentně zapojí `extensions_voice_agent.conf` a pilotní kontext do `extensions.conf`."""
    out = ext_text
    # Odstraň případnou duplicitní starou definici 3000 v [polarita-interni], aby ji převzal pilotní kontext
    legacy_3000 = (
        "; --- 3000: Obecná linka na ai oddělení (přesměrování na tajemnici 3602) ---\n"
        "exten => 3000,1,NoOp(Obecna linka ai oddeleni 3000 -> 3602)\n"
        " same => n,Goto(polarita-interni,3602,1)\n\n"
    )
    if legacy_3000 in out:
        out = out.replace(legacy_3000, "")

    if "include => polarita-voice-agent-pilot" not in out:
        out = out.replace(
            "[polarita-interni]\n",
            "[polarita-interni]\ninclude => polarita-voice-agent-pilot\n",
            1,
        )
    if "#include extensions_voice_agent.conf" not in out:
        out = out.rstrip() + "\n\n#include extensions_voice_agent.conf\n"
    return out


def patch_extensions_odorik_conf(odorik_text: str) -> str:
    """Idempotentně přepojí veřejnou linku 217217314 (Recepce) na noční přepínač 3602."""
    old_block = (
        "exten => 217217314,1,NoOp(Prichozi hovor RECEPCE od ${CALLERID(all)})\n"
        " same => n,Set(CALLERID(name)=Recepce ${CALLERID(num)})\n"
        " same => n,Goto(polarita-interni,1000,1)"
    )
    new_block = (
        "exten => 217217314,1,NoOp(Prichozi hovor RECEPCE od ${CALLERID(all)})\n"
        " same => n,Set(CALLERID(name)=Recepce ${CALLERID(num)})\n"
        " same => n,Goto(polarita-voice-agent-recepce-noc,217217314,1)"
    )
    if old_block in odorik_text:
        return odorik_text.replace(old_block, new_block, 1)
    return odorik_text


def ensure_voice_agent_container(image: str) -> None:
    """Idempotentně vytvoří a nakonfiguruje čistý kontejner `voice-agent` na `10.239.32.29`."""
    print(f"=== 1. KONTEJNER {VOICE_CT} ({VOICE_IP}, app_internal) ===")
    exists = subprocess.run(["incus", "info", VOICE_CT], capture_output=True).returncode == 0
    if not exists:
        run([
            "incus",
            "launch",
            image,
            VOICE_CT,
            "-p",
            "default",
            "-p",
            "app_internal",
            "-c",
            "boot.autostart=true",
            "-c",
            "limits.memory=512MiB",
            "-c",
            "limits.processes=256",
            "-c",
            f"user.polarita.role={VOICE_CT}",
        ])

    cfg = run(["incus", "config", "show", VOICE_CT])
    needs_restart = False
    if f"ipv4.address: {VOICE_IP}" not in cfg:
        subprocess.run(["incus", "config", "device", "remove", VOICE_CT, "eth0"], capture_output=True)
        run([
            "incus",
            "config",
            "device",
            "add",
            VOICE_CT,
            "eth0",
            "nic",
            "network=app_internal",
            f"ipv4.address={VOICE_IP}",
            "security.ipv4_filtering=true",
            "security.mac_filtering=true",
        ])
        needs_restart = True

    run([
        "incus",
        "config",
        "set",
        VOICE_CT,
        "boot.autostart=true",
        "limits.memory=512MiB",
        "limits.processes=256",
        f"user.polarita.role={VOICE_CT}",
    ])

    state = run(["incus", "list", VOICE_CT, "-c", "s", "--format", "csv"]).strip()
    if state != "RUNNING":
        run(["incus", "start", VOICE_CT])
    elif needs_restart:
        run(["incus", "restart", VOICE_CT])

    for _ in range(30):
        ip_out = ct_exec(VOICE_CT, "ip -4 addr show dev eth0 2>/dev/null || true", check=False)
        if VOICE_IP in ip_out:
            break
        time.sleep(1)
    else:
        raise RuntimeError(f"Kontejner {VOICE_CT} nezískal IP {VOICE_IP}")

    ct_exec(VOICE_CT, "timeout 60 sh -ec 'until test -S /run/systemd/private; do sleep 1; done'")
    print(f"[OK] Kontejner {VOICE_CT} běží na {VOICE_IP} (boot.autostart=true, 512MiB, 256 proc).")


def deploy_voice_agent_service() -> None:
    """Nasadí `polarita_voice_agent.py` a `polarita-voice-agent.service` do `voice-agent`."""
    print(f"=== 2. NASAZENÍ SLUŽBY {AGENT_SERVICE.name} DO {VOICE_CT} ===")
    ct_exec(
        VOICE_CT,
        "id -u polarita-voice >/dev/null 2>&1 || useradd -r -s /usr/sbin/nologin -d /opt/polarita-voice-agent polarita-voice",
    )
    ct_exec(
        VOICE_CT,
        "mkdir -p /opt/polarita-voice-agent /var/lib/polarita-voice-agent /var/log/polarita-voice-agent && "
        "chown -R polarita-voice:polarita-voice /var/lib/polarita-voice-agent /var/log/polarita-voice-agent && "
        "chmod 755 /opt/polarita-voice-agent",
    )

    py_src = AGENT_PY.read_text(encoding="utf-8")
    svc_src = AGENT_SERVICE.read_text(encoding="utf-8")
    ct_exec(
        VOICE_CT,
        "cat > /opt/polarita-voice-agent/polarita_voice_agent.py && "
        "chmod 0755 /opt/polarita-voice-agent/polarita_voice_agent.py",
        input_text=py_src,
    )
    ct_exec(
        VOICE_CT,
        "cat > /etc/systemd/system/polarita-voice-agent.service && "
        "chmod 0644 /etc/systemd/system/polarita-voice-agent.service",
        input_text=svc_src,
    )
    ct_exec(
        VOICE_CT,
        "systemctl daemon-reload && systemctl enable polarita-voice-agent.service && systemctl restart polarita-voice-agent.service",
    )

    for _ in range(15):
        status = ct_exec(VOICE_CT, "systemctl is-active polarita-voice-agent.service || true", check=False).strip()
        if status == "active":
            break
        time.sleep(1)
    else:
        raise RuntimeError("Služba polarita-voice-agent.service nenaběhla do stavu active.")

    health_url = f"http://{VOICE_IP}:{VOICE_HEALTH_PORT}/health"
    last_err: Exception | None = None
    for _ in range(10):
        try:
            with urllib.request.urlopen(health_url, timeout=3) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            print(f"[OK] polarita-voice-agent.service = active, /health OK: model={data.get('model')} region={data.get('region')}")
            break
        except Exception as exc:
            last_err = exc
            out = ct_exec(
                VOICE_CT,
                "python3 -c \"import urllib.request; print(urllib.request.urlopen('http://127.0.0.1:9093/health').read().decode())\"",
                check=False,
            ).strip()
            if out.startswith("{") and '"ok"' in out:
                print(f"[OK] polarita-voice-agent.service = active, lokální /health: {out}")
                break
            time.sleep(1)
    else:
        raise RuntimeError(f"Služba polarita-voice-agent.service neodpověděla na /health: {last_err}")


def configure_firewall() -> None:
    """Povolí komunikaci `asterisk-test (10.239.32.28) <-> voice-agent (10.239.32.29)` na TCP 9092."""
    print(f"=== 3. FIREWALL {ZONES_NFT} ({ASTERISK_IP} <-> {VOICE_IP}:{VOICE_PORT}) ===")
    if not ZONES_NFT.is_file():
        raise FileNotFoundError(f"Chybí {ZONES_NFT}")
    current = ZONES_NFT.read_text(encoding="utf-8")
    updated = render_zones_nft_with_voice_agent(current)
    if updated != current:
        ZONES_NFT.write_text(updated, encoding="utf-8")
    run(["nft", "-c", "-f", str(ZONES_NFT)])
    run(["nft", "-f", str(ZONES_NFT)])
    print(f"[OK] Pravidlo {ZONES_MARKER} aktivní v {ZONES_NFT}.")


def configure_asterisk_integration() -> None:
    """Povolí `app_audiosocket.so` a přidá `extensions_voice_agent.conf` v `asterisk-test`."""
    print(f"=== 4. INTEGRACE ASTERISK ({ASTERISK_CT}) ===")
    so_check = ct_exec(
        ASTERISK_CT,
        "test -f /usr/lib/x86_64-linux-gnu/asterisk/modules/app_audiosocket.so || "
        "test -f /usr/lib/asterisk/modules/app_audiosocket.so && echo YES || echo NO",
        check=False,
    ).strip()
    audiosocket_available = so_check == "YES"

    mods = ct_exec(ASTERISK_CT, "cat /etc/asterisk/modules.conf")
    new_mods = patch_modules_conf(mods, audiosocket_available=audiosocket_available)
    if new_mods != mods:
        ct_exec(
            ASTERISK_CT,
            "cat > /etc/asterisk/modules.conf && chown asterisk:asterisk /etc/asterisk/modules.conf && chmod 640 /etc/asterisk/modules.conf",
            input_text=new_mods,
        )

    ext_voice = render_extensions_voice_agent_conf(audiosocket_available=audiosocket_available)
    ct_exec(
        ASTERISK_CT,
        "cat > /etc/asterisk/extensions_voice_agent.conf && "
        "chown asterisk:asterisk /etc/asterisk/extensions_voice_agent.conf && "
        "chmod 640 /etc/asterisk/extensions_voice_agent.conf",
        input_text=ext_voice,
    )

    ext_main = ct_exec(ASTERISK_CT, "cat /etc/asterisk/extensions.conf")
    new_ext_main = patch_extensions_conf(ext_main)
    if new_ext_main != ext_main:
        ct_exec(
            ASTERISK_CT,
            "cat > /etc/asterisk/extensions.conf && chown asterisk:asterisk /etc/asterisk/extensions.conf && chmod 640 /etc/asterisk/extensions.conf",
            input_text=new_ext_main,
        )

    has_odorik = ct_exec(
        ASTERISK_CT,
        "test -f /etc/asterisk/extensions_odorik.conf && echo YES || echo NO",
        check=False,
    ).strip()
    if has_odorik == "YES":
        odorik_text = ct_exec(ASTERISK_CT, "cat /etc/asterisk/extensions_odorik.conf")
        new_odorik = patch_extensions_odorik_conf(odorik_text)
        if new_odorik != odorik_text:
            ct_exec(
                ASTERISK_CT,
                "cat > /etc/asterisk/extensions_odorik.conf && "
                "chown asterisk:asterisk /etc/asterisk/extensions_odorik.conf && "
                "chmod 640 /etc/asterisk/extensions_odorik.conf",
                input_text=new_odorik,
            )

    if audiosocket_available:
        ct_exec(ASTERISK_CT, "asterisk -rx 'module load app_audiosocket.so' 2>/dev/null || true", check=False)
    ct_exec(ASTERISK_CT, "asterisk -rx 'dialplan reload'")
    print(f"[OK] Dialplan extensions_voice_agent.conf načten (app_audiosocket.so={'ANO' if audiosocket_available else 'FALLBACK'}).")


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Idempotentní nasazení voice-agent (M-10).")
    parser.add_argument("--image", default=DEFAULT_IMAGE, help="Incus image pro voice-agent")
    parser.add_argument("--dry-run", action="store_true", help="Vypíše plán a konfigurace bez zásahu do systému.")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    if args.dry_run:
        print(json.dumps({
            "container": VOICE_CT,
            "ip": VOICE_IP,
            "network": "app_internal",
            "limits": {"memory": "512MiB", "processes": 256},
            "boot_autostart": True,
            "audiosocket_port": VOICE_PORT,
            "health_port": VOICE_HEALTH_PORT,
            "asterisk_ct": ASTERISK_CT,
            "asterisk_ip": ASTERISK_IP,
        }, ensure_ascii=False, indent=2))
        return 0

    ensure_voice_agent_container(args.image)
    deploy_voice_agent_service()
    configure_firewall()
    configure_asterisk_integration()
    print("\n[HOTOVO] Noční 24/7 telefonní recepční 3602 (voice-agent) nasazena a aktivní.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
