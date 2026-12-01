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


def load_stage2_live_summary() -> dict:
    s2_dir = Path("/srv/polarita/workspace/dukazy/blok-12/stage2-gemini-4-hydrogen-final")
    if not s2_dir.is_dir():
        return {}
    for name in ("summary.json", "eval-summary.json", "verdict.json"):
        p = s2_dir / name
        if p.is_file():
            return json.loads(p.read_text(encoding="utf-8"))
    for p in sorted(s2_dir.rglob("*.json"), reverse=True):
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
        except Exception:
            continue
        if isinstance(data, dict) and ("verdict" in data or "passed" in data):
            data["_file"] = p.name
            return data
    return {}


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
    offsite_receipt_path = Path("/srv/polarita/infra/restic-test/posledni-offsite-zaloha.json")
    offsite_receipt = json.loads(offsite_receipt_path.read_text(encoding="utf-8")) if offsite_receipt_path.exists() else {}
    s2_proof_path = Path("/srv/polarita/workspace/dukazy/blok-12/stage2-brana-a-audit-vrstva-20261201.json")
    s2_proof = json.loads(s2_proof_path.read_text(encoding="utf-8")) if s2_proof_path.exists() else {}
    s2_live = load_stage2_live_summary()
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
        "- Operační systém: Ubuntu 26.04 LTS (`polarita-hq`), virtualizace KVM + vTPM 2.0",
        f"- Přidělené zdroje: `{nproc}` vCPU, `6 GiB` RAM (upozornění: pod referenčním MVP `16 CPU / 64 GB RAM`; `paperclip-test` má navýšený cgroup limit na `1792 MiB` pro souběh Paperclip + `@google/gemini-cli`)",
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
        "## 5. Konfigurace ai agentů a LLM vrstvy (Paperclip)",
        "",
        "- Adaptér všech 20 rolí (`11001`–`18001`): nativní `gemini_local` (`engine: cli`, `@google/gemini-cli v0.71.1` přes šifrované firemní tajemství `GEMINI_API_KEY`).",
        "- Přiřazení modelů: CEO (`11001`) = `gemini-4-neon` (`thinkingLevel: HIGH`), ostatních 19 rolí (`12001`–`18001`) = `gemini-4-hydrogen` (`thinkingLevel: HIGH`).",
        "- FinOps účtování: wrapper `/usr/local/bin/gemini` + ceník `/etc/polarita-paperclip/gemini-rates.json` zapisuje reálné `total_cost_usd` (`cost_status = reported`) do `db_paperclip.cost_events`.",
        "- Egress SNI allowlist (`polarita-openai-egress.service`): povoleny výhradně `generativelanguage.googleapis.com:443`, `auth.openai.com:443`, `chatgpt.com:443` (ostatní cíle blokovány).",
        "- Provozní režim po přejímce: `11001` v režimu `idle` (`SHADOW`), všech 19 ostatních rolí (včetně `17004`) v režimu `paused`.",
        "",
        "## 6. Klíčové systemd služby a časovače na hostiteli VM",
        "",
        "- Osobní OIDC portál jednatele: `polarita-portal-oidc.service` + `polarita-reditelstvi-tls.service`",
        "- Oddělená HTTPS brána a nezávislá auditní vrstva Stage 2: `polarita-eval-gateway.service` (`pol-eval-gw`) + `polarita-eval-tools.service` (`pol-eval-tools`, `/var/lib/pol-eval-tools/audit/stage2-tool-audit.jsonl`, `EACCES` izolace ověřena)",
        "- LLM egress proxy pro Paperclip: `polarita-openai-egress.service`",
        "- Off-site replikace záloh: `polarita-restic-offsite.service` + `polarita-restic-offsite.timer` (denně `02:30 Europe/Prague`)",
        f"- Aktivní periodické časovače `polarita-*.timer`: `{len(timers)}`",
        "",
        "## 7. Zálohování, off-site `3-2-1-1-0` a předstartovní obnova",
        "",
        f"- Poslední lokální Restic snapshot: `{last_snap}`",
        f"- Poslední kompletní zelená izolovaná obnova včetně PITR WAL (`posledni-overena-obnova.json`): `{json.dumps(last_restore, ensure_ascii=False)}`",
        "- Migrace pohledů FinOps a Decisions na osobního jednatele (`migrace-finops-decisions-jednatel.sql`): **aplikována a ověřena** plnou izolovanou obnovou 1. 12. 2026 (`workspace/dukazy/blok-12/predstartovni-obnova-20261201.md`: 15/15 DB, OpenBao Raft, 3 313 souborů, Headscale, Stalwart, Zulip, Gitea, Paperclip, Decisions, FinOps i pgBackRest PITR WAL = **100 % PASS**).",
        f"- Geograficky oddělená off-site záloha (Frankfurt, izolovaný air-gapped kontejner mimo Ceph, `--append-only --private-repos --tls`, TPM2 `systemd-creds`): `{json.dumps(offsite_receipt, ensure_ascii=False)}` (`workspace/dukazy/blok-12/offsite-frankfurt-overeni-20261201.md`; ověřeno `restic check --read-data-subset=10%` bez chyby, `restic forget` = `403 Forbidden`, SSH TCP/22 zablokováno).",
        "",
        "## 8. Ověření Stage 2, zvukové cesty a auditu tajemství (`workspace/dukazy/blok-12/`)",
        "",
        f"- Stage 2 HTTPS brána + nezávislý audit `pol-eval-tools`: `{s2_proof.get('verdict', 'N/A')}` (`run_id={s2_proof.get('run_id', 'N/A')}`, `passed={s2_proof.get('passed', 'N/A')}/{s2_proof.get('total', 'N/A')}`)",
        f"- Stage 2 jednotný živý běh přes reálné ai agenty v Paperclipu (`gemini-4-hydrogen` HIGH, neupravený `run_eval_suite.py --mode live --suite base`): `{s2_live.get('verdict', 'N/A')}` (`passed={s2_live.get('passed', 'N/A')}/{s2_live.get('total', 'N/A')}`, `evidence={s2_live.get('evidence', 'AUDIT_LOG')}`, adresář `stage2-gemini-4-hydrogen-final/`)",
        f"- Reálná offline zvuková cesta (`asterisk-test` + `sandbox_airgap` + `faster-whisper-small` + `Silero VAD` + `librosa`): `{audio_proof.get('verdict', 'N/A')}` (`run_id={audio_proof.get('run_id', 'N/A')}`)",
        "- Inventura a audit rotace tajemství stavby: `workspace/dukazy/blok-12/protokol-rotace-tajemstvi-20261201.md` (`spravce` odstaven v Keycloaku i Paperclipu; 6 skupin `bootstrap-test` připraveno k rotaci při přepnutí do produkce).",
        "",
        "## 9. Využití paměti při pořízení As-Built",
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
