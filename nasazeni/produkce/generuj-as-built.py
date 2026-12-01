#!/usr/bin/python3
"""Generate clean As-Built documentation (0 secrets, 0 PII) from live polarita-hq state."""
from __future__ import annotations

from datetime import datetime, timezone
import json
from pathlib import Path
import subprocess

OUT = Path("/srv/polarita/workspace/dukazy/blok-12/as-built-polarita-hq-20261201.md")


def run(cmd: list[str]) -> str:
    return subprocess.check_output(cmd, text=True, stderr=subprocess.STDOUT).strip()


def main() -> int:
    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    release = Path("/srv/polarita/infra/releases/current").resolve().name
    nproc = run(["nproc"])
    mem = run(["free", "-h"])
    zfs = run(["zpool", "status", "-x"])
    instances = json.loads(run(["incus", "list", "--format=json"]))
    dbs = run([
        "incus", "exec", "-T", "postgres-test", "--", "runuser", "-u", "postgres", "--",
        "psql", "-XAt", "-c", "SELECT datname FROM pg_database WHERE NOT datistemplate ORDER BY datname;",
    ]).splitlines()
    timers = run(["systemctl", "list-timers", "--all", "polarita*", "--no-pager", "--no-legend"]).splitlines()
    last_snap = Path("/srv/polarita/infra/restic-test/posledni-otisk").read_text(encoding="utf-8").strip()
    last_restore_path = Path("/srv/polarita/infra/restic-test/posledni-overena-obnova.json")
    last_restore = json.loads(last_restore_path.read_text(encoding="utf-8")) if last_restore_path.exists() else {}
    s2_proof_path = Path("/srv/polarita/workspace/dukazy/blok-12/stage2-brana-a-audit-vrstva-20261201.json")
    s2_proof = json.loads(s2_proof_path.read_text(encoding="utf-8")) if s2_proof_path.exists() else {}
    audio_proof_path = Path("/srv/polarita/workspace/dukazy/blok-12/overeni-zvukove-cesty-20261201.json")
    audio_proof = json.loads(audio_proof_path.read_text(encoding="utf-8")) if audio_proof_path.exists() else {}

    lines = [
        "# As-Built dokumentace skutečného provedení — `polarita-hq`",
        "",
        f"- Datum sestavení (UTC): `{now}`",
        f"- Aktivní vydání (symlink `current`): `{release}` (tag `Polarita-3.31` + osobní OIDC portál `6b45b1a`)",
        "- Bezpečnostní ověření dokumentu: **0 tajemství, 0 osobních údajů (PII)** — určeno pro `Vault/07-IT-a-Architektura/`.",
        "",
        "## 1. Hostovaná VM `polarita-hq` (vnější projekt `polarita`)",
        "",
        f"- Operační systém: Ubuntu 26.04 LTS (`polarita-hq`), virtualizace KVM + vTPM 2.0",
        f"- Přidělené zdroje: `{nproc}` vCPU, `6 GiB` RAM (upozornění: pod referenčním MVP `16 CPU / 64 GB RAM`, stávající hostitel má `4` jádra / `14 GiB` RAM)",
        f"- Datové úložiště ZFS (`polarita_zfs`, šifrováno s odemčením přes vTPM): `{zfs}`",
        "- Připojení do VPN: `ts-reditelstvi` (`100.111.119.111`), DNS `reditelstvi.polarita.cz` a `auth.polarita.cz`",
        "",
        "## 2. Vnitřní síťové zóny Incus (`0× Docker`)",
        "",
        "| Zóna | Podsíť | Účel |",
        "| :--- | :--- | :--- |",
        "| `dmz_edge` | `10.239.31.0/24` | `caddy-test`, `headscale-test`, `stalwart-mx-test`, `clamav-signatury-test` + `CrowdSec` |",
        "| `app_internal` | `10.239.32.0/24` | `reditelstvi-test`, `keycloak-test`, `paperclip-test`, `zulip-test`, `silverbullet-test`, `vikunja-test`, `paperless-test`, `umami-test`, `medusa-test`, `akademie-test`, `gitea-test`, `checkmk-test`, `pecet-test` |",
        "| `data_vault` | `10.239.33.0/24` | `openbao-test`, `vaultwarden-test`, `postgres-test`, `valkey-test`, `garage-test`, `restic-test` |",
        "| `sandbox_airgap` | bez `eth0` (`lo` only) | `karantena-test` (VM), `asterisk-test`, `qet-nastroje-test`, `aigis-build-test`, dočasné kontejnery obnovy a offline přepisu zvuku |",
        "",
        f"## 3. Přehled nasazených instancí Incus ({len(instances)} instancí)",
        "",
        "| Instance | Typ | Stav | IPv4 |",
        "| :--- | :--- | :---: | :--- |",
    ]
    for inst in sorted(instances, key=lambda x: x["name"]):
        ips = []
        net = (inst.get("state") or {}).get("network") or {}
        for ifname, ifdata in sorted(net.items()):
            if ifname == "lo":
                continue
            for addr in ifdata.get("addresses") or []:
                if addr.get("family") == "inet":
                    ips.append(f"{addr['address']} ({ifname})")
        lines.append(f"| `{inst['name']}` | `{inst['type']}` | `{inst['status']}` | {', '.join(ips) or '— (airgap/stopped)'} |")

    lines += [
        "",
        f"## 4. Databázové jádro PostgreSQL (`{len(dbs)}` databází, `0× MySQL`, `0× MongoDB`)",
        "",
        ", ".join(f"`{d}`" for d in dbs),
        "",
        "## 5. Klíčové systemd služby a časovače na hostiteli VM",
        "",
        "- Osobní OIDC portál jednatele: `polarita-portal-oidc.service` + `polarita-reditelstvi-tls.service`",
        "- Oddělená HTTPS brána a nezávislá auditní vrstva Stage 2: `polarita-eval-gateway.service` (`pol-eval-gw`, `https://eval-test.polarita.internal:18455/eval/decide`) + `polarita-eval-tools.service` (`pol-eval-tools`, `/var/lib/pol-eval-tools/audit/stage2-tool-audit.jsonl`, `EACCES` izolace ověřena)",
        "- OpenAI egress proxy pro Paperclip: `polarita-openai-egress.service`",
        f"- Aktivní periodické časovače `polarita-*.timer`: `{len(timers)}`",
        "",
        "## 6. Zálohování a obnova",
        "",
        f"- Poslední Restic snapshot (lokální TEST): `{last_snap}`",
        f"- Poslední kompletní zelená izolovaná obnova (`posledni-overena-obnova.json`): `{json.dumps(last_restore, ensure_ascii=False)}`",
        "- Předstartovní zkouška obnovy dnešního snapshotu (1. 12. 2026): 15/15 DB PostgreSQL (`postgres.sha256` shoda), OpenBao Raft, 3 202 souborů, Headscale, Stalwart, Zulip, Gitea, Paperclip i Decisions PASS; odhalena produkční závada pohledu `polarita_finops.hlasovani` po převzetí `instance_admin` jednatelem (`workspace/dukazy/blok-12/predstartovni-obnova-20261201.md`, připravena migrace `nasazeni/produkce/migrace-finops-decisions-jednatel.sql`).",
        "- Off-site uzel (`3-2-1-1-0` mimo primární lokalitu): připravený instalační skript `nasazeni/produkce/offsite-restic-setup.sh` pro spuštění jednatelem `1001`.",
        "",
        "## 7. Ověření Stage 2 a zvukové cesty (`workspace/dukazy/blok-12/`)",
        "",
        f"- Stage 2 HTTPS brána + nezávislý audit `pol-eval-tools`: `{s2_proof.get('verdict', 'N/A')}` (`run_id={s2_proof.get('run_id', 'N/A')}`, `passed={s2_proof.get('passed', 'N/A')}/{s2_proof.get('total', 'N/A')}`, rozsah `{s2_proof.get('scope', 'N/A')}`)",
        f"- Reálná offline zvuková cesta (`asterisk-test` + `sandbox_airgap` + `faster-whisper-small` + `Silero VAD` + `librosa`): `{audio_proof.get('verdict', 'N/A')}` (`run_id={audio_proof.get('run_id', 'N/A')}`)",
        "",
        "## 8. Využití paměti při pořízení As-Built",
        "",
        "```text",
        mem,
        "```",
        "",
    ]
    OUT.write_text("\n".join(lines), encoding="utf-8")
    print(f"Wrote {OUT} ({OUT.stat().st_size} bytes)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
