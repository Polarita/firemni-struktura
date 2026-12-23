#!/usr/bin/env python3
"""Minutový provozní watchdog Polarita s.r.o. (krok M-03 Master plánu + B3 infra hlídka).

Čistý Python 3 (pouze standardní knihovna, bez externích pip balíčků).
Provádí 4 deterministické hlídky a odesílá deduplikované alerty / RESOLVED
hlášení do interního Zulipu (`#17-it-secops`, téma `watchdog`) a u kritických
stavů deduplikovaně také na Telegram přes `polarita-telegram-posli`:
  1. `check_stuck_agents`: zaseklé `heartbeat_runs` (`running` > 25 min) a agenti
     ve stavu `paused` / `pausing` bez otevřeného `budget_incidents` (> 15 min).
  2. `check_transcription_queue`: fronta nahrávek v `/var/spool/asterisk/monitor`
     bez přepisu `.txt`/`.json` (> 15 min) nebo soubory `.err` (neexistuje-li
     adresář před nasazením M-04/M-07, vrací čistý stav `ok`).
  3. `check_finops_quota`: otevřené `budget_incidents`, individuální čerpání
     kvóty agenta >= 90 % a celofiremní měsíční útrata >= 80 % ze stropu 470 USD.
  4. `check_infra_health`: zátěž `load_5m > 10.0` (hystereze `RESOLVED` < 8.0),
     dostupná RAM < 400 MiB nebo swap > 85 %, `Odorik SIP` registrace v
     `asterisk-test` < 3 (`Registered`) a HTTP dostupnost
     `https://akademie.polarita.cz/login/index.php` a `https://firma.polarita.cz/`
     (timeout > 6 s nebo HTTP >= 500 / 000).
"""

from __future__ import annotations

import argparse
import base64
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Callable

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

import polarita_pg_client  # noqa: E402

DEFAULT_CREDS_PATH = Path("/etc/polarita/agent-brana/brana-creds")
DEFAULT_SPOOL_DIR = "/var/spool/asterisk/monitor"
DEFAULT_TRANSCRIPTS_DIR = "/srv/polarita/data/voice-transcripts"
DEFAULT_STATE_PATH = "/var/lib/polarita-watchdog/state.json"
DEFAULT_LOG_PATH = "/var/lib/polarita-watchdog/watchdog.jsonl"
DEFAULT_TELEGRAM_BIN = os.environ.get("POLARITA_TELEGRAM_BIN", "/usr/local/bin/polarita-telegram-posli")
DEFAULT_ASTERISK_CONTAINER = os.environ.get("POLARITA_ASTERISK_VM", "asterisk-test")
ZULIP_BASE_URL = "http://127.0.0.1:18465/api/v1"
ZULIP_STREAM = "17-it-secops"
ZULIP_TOPIC = "watchdog"
AUDIO_SUFFIXES = {".wav", ".ogg", ".flac"}
STATUS_UNKNOWN = "UNKNOWN"
STATUS_UNKNOWN_LABEL = "nelze vyhodnotit"

TELEGRAM_SERVICE_NAME = "Watchdog - polarita-hq"
TELEGRAM_SERVICE_RE = re.compile(r"^[\w .:/()\-áčďéěíňóřšťúůýžÁČĎÉĚÍŇÓŘŠŤÚŮÝŽ]{1,160}$")
TELEGRAM_DETAIL_MAX_LEN = 380
ZULIP_MESSAGE_MAX_LEN = 4000
TELEGRAM_ALLOWED_PAIRS: frozenset[tuple[str, str]] = frozenset(
    {
        ("CRITICAL", "PROBLEM"),
        ("DOWN", "PROBLEM"),
        ("WARNING", "PROBLEM"),
        ("OK", "RECOVERY"),
        ("UP", "RECOVERY"),
        ("INFO", "TEST"),
    }
)
INFRA_HTTP_TARGETS: tuple[tuple[str, str], ...] = (
    ("akademie", "https://akademie.polarita.cz/login/index.php"),
    ("firma", "https://firma.polarita.cz/"),
)


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Vrací 3xx odpověď přímo bez následování přesměrování na SSO."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: ANN001, ANN201
        return None


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _parse_utc_dt(value: Any) -> datetime | None:
    """Normalizuje datetime / ISO-8601 řetězec / epoch timestamp na UTC datetime."""
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value.astimezone(timezone.utc)
    if isinstance(value, (int, float)):
        return datetime.fromtimestamp(float(value), tz=timezone.utc)
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        text = re.sub(r"([+-]\d{2})$", r"\1:00", text)
        try:
            dt = datetime.fromisoformat(text)
        except ValueError:
            return None
        return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)
    return None


def resolve_creds_path(cli_creds_file: str | None = None) -> Path:
    if cli_creds_file:
        return Path(cli_creds_file)
    env_creds = os.environ.get("POLARITA_WATCHDOG_CREDS")
    if env_creds:
        return Path(env_creds)
    cred_dir = os.environ.get("CREDENTIALS_DIRECTORY")
    if cred_dir:
        return Path(cred_dir) / "brana-creds"
    return DEFAULT_CREDS_PATH


def load_credentials(creds_path: Path) -> dict[str, Any]:
    if creds_path.is_file():
        raw = creds_path.read_text(encoding="utf-8")
    else:
        cred_enc = creds_path.with_suffix(".cred")
        if not cred_enc.is_file():
            cred_enc = Path("/etc/polarita/agent-brana/brana-creds.cred")
        if cred_enc.is_file():
            import subprocess
            raw = subprocess.check_output(
                ["systemd-creds", "decrypt", "--name=brana-creds", str(cred_enc), "-"],
                text=True,
                timeout=15,
            )
        else:
            raise RuntimeError(f"Chybí soubor tajemství: {creds_path}")
    data = json.loads(raw)
    if not isinstance(data, dict):
        raise RuntimeError(f"Neplatný formát JSON v {creds_path}")
    return data


def pg_query_scalar(
    host: str,
    port: int,
    db: str,
    user: str,
    password: str,
    sql: str,
    timeout: float = 5.0,
    *,
    ca_file: str | Path | None = None,
    server_hostname: str | None = None,
) -> str | None:
    """Deleguje TLS (verify-full) + SCRAM-SHA-256 dotaz do sdíleného klienta `polarita_pg_client`."""
    return polarita_pg_client.pg_query_scalar(
        host=host,
        port=port,
        db=db,
        user=user,
        password=password,
        sql=sql,
        timeout=timeout,
        ca_file=ca_file,
        server_hostname=server_hostname,
    )


def pg_query_json(creds: dict[str, Any], sql: str, timeout: float = 10.0) -> list[dict[str, Any]]:
    host = creds.get("pg_ro_host")
    pw = creds.get("pg_ro_password")
    if not host or not pw:
        raise RuntimeError("Chybí konfigurace PG připojení (pg_ro_host / pg_ro_password).")
    raw = pg_query_scalar(
        host=str(host),
        port=int(creds.get("pg_ro_port", 5432)),
        db=str(creds.get("pg_ro_db", "db_paperclip")),
        user=str(creds.get("pg_ro_user", "brana_ro")),
        password=str(pw),
        sql=sql,
        timeout=timeout,
        ca_file=creds.get("pg_ro_ca_file"),
        server_hostname=creds.get("pg_ro_server_hostname"),
    )
    if not raw:
        return []
    parsed = json.loads(raw)
    return parsed if isinstance(parsed, list) else []


def check_stuck_agents(
    rows: list[dict[str, Any]],
    now_utc: datetime | str | int | float,
    max_running_minutes: int = 25,
) -> dict[str, Any]:
    """Hlídka 1: Zaseklé `heartbeat_runs` a nečekaně pozastavení agenti bez `budget_incidents`."""
    now_dt = _parse_utc_dt(now_utc)
    if now_dt is None:
        raise ValueError("Neplatný parametr now_utc.")

    running_limit = timedelta(minutes=max_running_minutes)
    pause_limit = timedelta(minutes=15)
    alerts: list[dict[str, Any]] = []

    for row in rows:
        if not isinstance(row, dict):
            continue
        kind = str(row.get("kind") or "").strip().lower()
        status = str(row.get("status") or row.get("run_status") or "").strip().lower()
        lifecycle = str(row.get("lifecycle_state") or "").strip().lower()
        pid = row.get("agent_pid") or row.get("pid") or row.get("agent_id") or "unknown"
        name = row.get("agent_name") or row.get("name") or ""
        agent_label = f"{pid} ({name})" if name else str(pid)

        is_run_row = kind == "heartbeat_run" or (kind != "agent" and status == "running" and "started_at" in row)
        if is_run_row and status == "running":
            started_at = _parse_utc_dt(row.get("started_at"))
            if started_at is not None:
                age = now_dt - started_at
                if age > running_limit:
                    run_id = row.get("run_id") or row.get("id") or "unknown"
                    age_min = age.total_seconds() / 60.0
                    alerts.append(
                        {
                            "fingerprint": f"stuck-run:{run_id}",
                            "check": "stuck_agents",
                            "severity": "critical",
                            "summary": (
                                f"Zaseklý heartbeat běh agenta {agent_label} "
                                f"ve stavu running {age_min:.1f} min (> {max_running_minutes} min, run={run_id})"
                            ),
                            "details": {
                                "run_id": str(run_id),
                                "agent_pid": str(pid),
                                "age_minutes": round(age_min, 1),
                            },
                        }
                    )
            continue

        is_paused_or_pausing = status == "paused" or lifecycle == "pausing"
        if is_paused_or_pausing:
            has_open_incident = bool(
                row.get("has_open_budget_incident")
                or row.get("has_open_incident")
                or row.get("open_budget_incident")
                or row.get("budget_incident_id")
                or (row.get("incident_id") and row.get("resolved_at") is None)
            )
            if has_open_incident:
                continue
            since_dt = _parse_utc_dt(
                row.get("paused_at")
                or row.get("state_changed_at")
                or row.get("updated_at")
                or row.get("started_at")
            )
            if since_dt is not None:
                age = now_dt - since_dt
                if age > pause_limit:
                    age_min = age.total_seconds() / 60.0
                    state_txt = f"lifecycle_state={lifecycle}" if lifecycle == "pausing" else f"status={status}"
                    alerts.append(
                        {
                            "fingerprint": f"stuck-paused:{pid}",
                            "check": "stuck_agents",
                            "severity": "warning",
                            "summary": (
                                f"Agent {agent_label} je ve stavu {state_txt} "
                                f"bez otevřeného budget_incidents již {age_min:.1f} min (> 15 min)"
                            ),
                            "details": {
                                "agent_pid": str(pid),
                                "status": status,
                                "lifecycle_state": lifecycle,
                                "age_minutes": round(age_min, 1),
                            },
                        }
                    )

    return {
        "check": "stuck_agents",
        "status": "alert" if alerts else "ok",
        "alerts": alerts,
        "checked_rows": len(rows),
    }


def _has_transcript(
    audio_path: Path,
    spool_root: Path,
    transcripts_dir: Path | None = None,
) -> bool:
    stem = audio_path.stem
    name = audio_path.name
    base_stem = stem
    for leg_suffix in ("-in", "-out", ".in", ".out"):
        if base_stem.endswith(leg_suffix):
            base_stem = base_stem[: -len(leg_suffix)]
            break
    candidate_stems = list(dict.fromkeys((stem, base_stem, name)))
    candidate_dirs = [
        audio_path.parent,
        audio_path.parent / "done",
        spool_root / "done",
    ]
    if transcripts_dir is not None and transcripts_dir.is_dir():
        candidate_dirs.append(transcripts_dir)
    for directory in candidate_dirs:
        for cand in candidate_stems:
            for ext in (".txt", ".json", ".fect3d.json", ".transcript.json"):
                if (directory / f"{cand}{ext}").is_file():
                    return True
    return False


def check_transcription_queue(
    spool_dir: str | Path,
    max_age_minutes: int = 15,
    now_ts: float | int | datetime | None = None,
    transcripts_dir: str | Path | None = None,
) -> dict[str, Any]:
    """Hlídka 2: Fronta hlasových nahrávek k přepisu v `spool_dir`."""
    spool_path = Path(spool_dir)
    transcripts_path = Path(transcripts_dir) if transcripts_dir else None
    if not spool_path.exists() or not spool_path.is_dir():
        return {
            "check": "transcription_queue",
            "status": "ok",
            "alerts": [],
            "spool_exists": False,
            "stale_audio": [],
            "error_files": [],
        }

    if now_ts is None:
        now = time.time()
    elif isinstance(now_ts, datetime):
        now = now_ts.timestamp()
    else:
        now = float(now_ts)

    cutoff = now - (max_age_minutes * 60.0)
    stale_audio: list[dict[str, Any]] = []
    error_files: list[str] = []
    alerts: list[dict[str, Any]] = []

    for entry in sorted(spool_path.rglob("*")):
        if not entry.is_file():
            continue
        rel_parts = entry.relative_to(spool_path).parts
        rel_str = entry.relative_to(spool_path).as_posix()
        suffix = entry.suffix.lower()

        if suffix == ".err":
            error_files.append(rel_str)
            alerts.append(
                {
                    "fingerprint": f"transcription-err:{rel_str}",
                    "check": "transcription_queue",
                    "severity": "critical",
                    "summary": f"Chyba přepisu nahrávky: nalezen soubor {rel_str}",
                    "details": {"file": rel_str},
                }
            )
            continue

        if any(part in ("done", ".quarantine") for part in rel_parts[:-1]):
            continue

        if suffix in AUDIO_SUFFIXES:
            mtime = entry.stat().st_mtime
            if mtime < cutoff and not _has_transcript(entry, spool_path, transcripts_dir=transcripts_path):
                age_min = (now - mtime) / 60.0
                stale_audio.append({"file": rel_str, "age_minutes": round(age_min, 1)})
                alerts.append(
                    {
                        "fingerprint": f"transcription-stale:{rel_str}",
                        "check": "transcription_queue",
                        "severity": "warning",
                        "summary": (
                            f"Nahrávka {rel_str} čeká na přepis {age_min:.1f} min "
                            f"(> {max_age_minutes} min) bez .txt/.json"
                        ),
                        "details": {"file": rel_str, "age_minutes": round(age_min, 1)},
                    }
                )

    return {
        "check": "transcription_queue",
        "status": "alert" if alerts else "ok",
        "alerts": alerts,
        "spool_exists": True,
        "stale_audio": stale_audio,
        "error_files": error_files,
    }


def check_finops_quota(
    agents_rows: list[dict[str, Any]],
    open_incidents: list[dict[str, Any]],
    company_cap_cents: int = 47000,
    agent_warn_pct: float = 90.0,
    company_warn_pct: float = 80.0,
) -> dict[str, Any]:
    """Hlídka 3: Otevřené FinOps incidenty, individuální kvóty agentů a firemní strop."""
    alerts: list[dict[str, Any]] = []

    agents_by_id: dict[str, tuple[str, str]] = {}
    for row in agents_rows:
        if not isinstance(row, dict):
            continue
        aid = str(row.get("agent_id") or row.get("id") or "").strip()
        if aid:
            agents_by_id[aid] = (
                str(row.get("pid") or row.get("agent_pid") or "").strip(),
                str(row.get("name") or row.get("agent_name") or "").strip(),
            )

    for inc in open_incidents:
        if not isinstance(inc, dict) or inc.get("resolved_at") is not None:
            continue
        inc_id = inc.get("id") or inc.get("incident_id") or inc.get("scope_id") or inc.get("agent_id") or "unknown"
        scope = inc.get("scope_id") or inc.get("agent_id") or inc.get("scope_type") or "?"
        fallback_pid, fallback_name = agents_by_id.get(str(scope), ("", ""))
        pid = str(inc.get("agent_pid") or fallback_pid or "").strip()
        name = str(inc.get("agent_name") or fallback_name or "").strip()
        if name and pid and pid in name:
            scope_label = name
        elif pid and name:
            scope_label = f"{pid} ({name})"
        elif name or pid:
            scope_label = name or pid
        else:
            scope_label = str(scope)

        threshold_type = inc.get("threshold_type") or inc.get("status") or "open"
        threshold_norm = str(threshold_type).strip().lower()
        severity = "warning" if threshold_norm == "soft" else "critical"

        spend_txt = ""
        try:
            obs_val = float(inc.get("amount_observed") or 0.0)
            lim_val = float(inc.get("amount_limit") or 0.0)
            if lim_val > 0.0:
                spend_txt = f", ${obs_val / 100.0:.2f}/${lim_val / 100.0:.2f}"
        except (TypeError, ValueError):
            spend_txt = ""

        alerts.append(
            {
                "fingerprint": f"finops-incident:{inc_id}",
                "check": "finops_quota",
                "severity": severity,
                "summary": f"Otevřený FinOps budget_incident {inc_id} ({scope_label}, stav={threshold_type}{spend_txt})",
                "details": {
                    "incident_id": str(inc_id),
                    "scope": str(scope),
                    "scope_label": scope_label,
                    "agent_pid": pid or None,
                    "agent_name": name or None,
                    "threshold_type": str(threshold_type),
                },
            }
        )

    total_spent = 0.0
    for row in agents_rows:
        if not isinstance(row, dict):
            continue
        budget = float(row.get("budget_monthly_cents") or 0.0)
        spent = float(row.get("spent_monthly_cents") or 0.0)
        total_spent += spent
        if budget > 0.0:
            pct = (spent / budget) * 100.0
            if pct >= float(agent_warn_pct):
                pid = row.get("pid") or row.get("agent_pid") or row.get("id") or row.get("agent_id") or "unknown"
                name = row.get("name") or row.get("agent_name") or ""
                label = f"{pid} ({name})" if name else str(pid)
                alerts.append(
                    {
                        "fingerprint": f"finops-agent-quota:{pid}",
                        "check": "finops_quota",
                        "severity": "critical" if pct >= 100.0 else "warning",
                        "summary": (
                            f"FinOps kvóta agenta {label}: {pct:.1f} % "
                            f"({spent:.0f}/{budget:.0f} centů, práh {agent_warn_pct:.0f} %)"
                        ),
                        "details": {
                            "agent_pid": str(pid),
                            "pct_used": round(pct, 1),
                            "spent_monthly_cents": round(spent, 2),
                            "budget_monthly_cents": round(budget, 2),
                        },
                    }
                )

    company_warn_cents = float(company_cap_cents) * float(company_warn_pct) / 100.0
    if company_cap_cents > 0 and total_spent >= company_warn_cents:
        company_pct = (total_spent / float(company_cap_cents)) * 100.0
        alerts.append(
            {
                "fingerprint": "finops-company-quota",
                "check": "finops_quota",
                "severity": "critical" if total_spent >= float(company_cap_cents) else "warning",
                "summary": (
                    f"Celofiremní útrata FinOps dosáhla {company_pct:.1f} % stropu "
                    f"({total_spent:.0f}/{company_cap_cents} centů, práh {company_warn_pct:.0f} %)"
                ),
                "details": {
                    "total_spent_cents": round(total_spent, 2),
                    "company_cap_cents": company_cap_cents,
                    "pct_used": round(company_pct, 1),
                },
            }
        )

    return {
        "check": "finops_quota",
        "status": "alert" if alerts else "ok",
        "alerts": alerts,
        "total_spent_cents": round(total_spent, 2),
        "company_cap_cents": company_cap_cents,
    }


def parse_loadavg(raw_text: str) -> dict[str, float]:
    """Načte hodnoty load average (1m, 5m, 15m) z textu `/proc/loadavg`."""
    parts = raw_text.strip().split()
    if len(parts) < 3:
        raise ValueError(f"Neplatný formát /proc/loadavg: {raw_text!r}")
    return {
        "load_1m": round(float(parts[0]), 2),
        "load_5m": round(float(parts[1]), 2),
        "load_15m": round(float(parts[2]), 2),
    }


def parse_meminfo(raw_text: str) -> dict[str, float]:
    """Vypočte dostupnou RAM (MiB) a využití swapu (%) z `/proc/meminfo`."""
    vals_kib: dict[str, float] = {}
    for line in raw_text.splitlines():
        if ":" not in line:
            continue
        key, rest = line.split(":", 1)
        parts = rest.strip().split()
        if not parts:
            continue
        try:
            vals_kib[key.strip()] = float(parts[0])
        except ValueError:
            continue

    mem_total_mib = vals_kib.get("MemTotal", 0.0) / 1024.0
    mem_avail_kib = vals_kib.get("MemAvailable")
    if mem_avail_kib is None:
        mem_avail_kib = vals_kib.get("MemFree", 0.0) + vals_kib.get("Buffers", 0.0) + vals_kib.get("Cached", 0.0)
    mem_available_mib = mem_avail_kib / 1024.0

    swap_total = vals_kib.get("SwapTotal", 0.0)
    swap_free = vals_kib.get("SwapFree", 0.0)
    swap_used_pct = ((swap_total - swap_free) / swap_total * 100.0) if swap_total > 0.0 else 0.0
    return {
        "mem_total_mib": round(mem_total_mib, 1),
        "mem_available_mib": round(mem_available_mib, 1),
        "swap_total_mib": round(swap_total / 1024.0, 1),
        "swap_used_pct": round(max(0.0, min(100.0, swap_used_pct)), 1),
    }


def parse_odorik_sip_registrations(raw_output: str, expected: int = 3) -> dict[str, Any]:
    """Vyhodnotí počet `Registered` trunků Odorik z `pjsip show registrations`."""
    registered: list[str] = []
    unregistered: list[str] = []
    for line in raw_output.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("<") or stripped.startswith("=") or stripped.startswith("Objects"):
            continue
        if "odorik" not in stripped.lower():
            continue
        name = stripped.split()[0]
        if re.search(r"\bRegistered\b", stripped):
            registered.append(name)
        else:
            unregistered.append(name)
    return {
        "registered": len(registered),
        "expected": expected,
        "registrations": registered,
        "unregistered": unregistered,
    }


def probe_http_url(name: str, url: str, timeout: float = 6.0) -> dict[str, Any]:
    """Ověří HTTP dostupnost cílového URL s timeoutem (HTTP < 500 = OK, >= 500 / 000 = chyba)."""
    opener = urllib.request.build_opener(_NoRedirectHandler())
    req = urllib.request.Request(url, method="GET", headers={"User-Agent": "Polarita-Watchdog/1.0"})
    t0 = time.monotonic()
    status_code = 0
    error: str | None = None
    try:
        with opener.open(req, timeout=timeout) as resp:
            status_code = int(getattr(resp, "status", 200) or 200)
    except urllib.error.HTTPError as exc:
        status_code = int(exc.code)
        if status_code >= 500:
            error = f"HTTP {status_code}"
    except Exception as exc:  # noqa: BLE001
        status_code = 0
        error = f"{type(exc).__name__}: {exc}"
    elapsed_s = round(time.monotonic() - t0, 2)
    if elapsed_s > timeout and error is None:
        error = f"timeout {elapsed_s:.2f}s > {timeout:.1f}s"
    return {
        "name": name,
        "url": url,
        "status_code": status_code,
        "elapsed_s": elapsed_s,
        "error": error,
    }


def collect_infra_snapshot(
    *,
    asterisk_container: str = DEFAULT_ASTERISK_CONTAINER,
    http_timeout: float = 6.0,
    http_probe_fn: Callable[[str, str, float], dict[str, Any]] = probe_http_url,
    http_targets: tuple[tuple[str, str], ...] = INFRA_HTTP_TARGETS,
) -> dict[str, Any]:
    """Nasbírá živý infrastrukturní snímek hostitele `polarita-hq`."""
    load_error: str | None = None
    try:
        load_info = parse_loadavg(Path("/proc/loadavg").read_text(encoding="utf-8"))
    except Exception as exc1:  # noqa: BLE001
        try:
            l1, l5, l15 = os.getloadavg()
            load_info = {"load_1m": round(l1, 2), "load_5m": round(l5, 2), "load_15m": round(l15, 2)}
        except Exception as exc2:  # noqa: BLE001
            load_error = f"{type(exc1).__name__}: {exc1}; {type(exc2).__name__}: {exc2}"
            load_info = {"load_1m": None, "load_5m": None, "load_15m": None}

    mem_error: str | None = None
    try:
        mem_info = parse_meminfo(Path("/proc/meminfo").read_text(encoding="utf-8"))
    except Exception as exc:  # noqa: BLE001
        mem_error = f"{type(exc).__name__}: {exc}"
        mem_info = {"mem_total_mib": None, "mem_available_mib": None, "swap_total_mib": None, "swap_used_pct": None}

    sip_registered: int | None = None
    sip_error: str | None = None
    try:
        done = subprocess.run(
            ["incus", "exec", "-T", asterisk_container, "--", "asterisk", "-rx", "pjsip show registrations"],
            text=True,
            capture_output=True,
            timeout=30,
            check=False,
        )
        if done.returncode != 0:
            raise RuntimeError((done.stderr or done.stdout or f"exit={done.returncode}").strip())
        parsed_sip = parse_odorik_sip_registrations(done.stdout)
        sip_registered = int(parsed_sip["registered"])
    except Exception as exc:  # noqa: BLE001
        sip_error = f"{type(exc).__name__}: {exc}"

    http_probes = [http_probe_fn(name, url, http_timeout) for name, url in http_targets]
    return {
        **load_info,
        **mem_info,
        "load_error": load_error,
        "mem_error": mem_error,
        "sip_registered": sip_registered,
        "sip_error": sip_error,
        "http_probes": http_probes,
    }


def check_infra_health(
    snapshot: dict[str, Any],
    *,
    prev_active_alerts: dict[str, Any] | None = None,
    load_5m_crit: float = 10.0,
    load_5m_recover: float = 8.0,
    mem_min_mib: float = 400.0,
    swap_max_pct: float = 85.0,
    sip_expected: int = 3,
    http_timeout_s: float = 6.0,
) -> dict[str, Any]:
    """Hlídka 4: Zdraví infrastruktury (`load_5m`, RAM/swap, Odorik SIP, HTTP weby)."""
    alerts: list[dict[str, Any]] = []
    unknown_fps: list[str] = []
    prev_active = prev_active_alerts if isinstance(prev_active_alerts, dict) else {}

    # 1. Load average 5m s hysterezí (> 10.0 alert, < 8.0 RESOLVED)
    load_5m = snapshot.get("load_5m")
    if snapshot.get("load_error") or load_5m is None:
        if snapshot.get("load_error"):
            unknown_fps.append("infra-load-5m")
    else:
        load_5m_val = float(load_5m)
        was_active = "infra-load-5m" in prev_active
        if load_5m_val > float(load_5m_crit) or (was_active and load_5m_val >= float(load_5m_recover)):
            alerts.append(
                {
                    "fingerprint": "infra-load-5m",
                    "check": "infra_health",
                    "severity": "critical",
                    "summary": (
                        f"Vysoká zátěž polarita-hq: load_5m={load_5m_val:.2f} "
                        f"(práh > {load_5m_crit:.1f}, obnova < {load_5m_recover:.1f})"
                    ),
                    "details": {
                        "load_5m": round(load_5m_val, 2),
                        "threshold_crit": load_5m_crit,
                        "threshold_recover": load_5m_recover,
                    },
                }
            )

    # 2. RAM < 400 MiB / Swap > 85 %
    mem_avail = snapshot.get("mem_available_mib")
    if snapshot.get("mem_error"):
        unknown_fps.extend(["infra-mem-low", "infra-swap-high"])
    else:
        if mem_avail is not None:
            mem_val = float(mem_avail)
            if mem_val < float(mem_min_mib):
                alerts.append(
                    {
                        "fingerprint": "infra-mem-low",
                        "check": "infra_health",
                        "severity": "critical",
                        "summary": f"Nízká dostupná RAM polarita-hq: {mem_val:.0f} MiB (< {mem_min_mib:.0f} MiB)",
                        "details": {"mem_available_mib": round(mem_val, 1), "min_mib": mem_min_mib},
                    }
                )

        swap_pct = snapshot.get("swap_used_pct")
        if swap_pct is not None:
            swap_val = float(swap_pct)
            if swap_val > float(swap_max_pct):
                alerts.append(
                    {
                        "fingerprint": "infra-swap-high",
                        "check": "infra_health",
                        "severity": "critical",
                        "summary": f"Vysoké využití swapu polarita-hq: {swap_val:.1f} % (> {swap_max_pct:.0f} %)",
                        "details": {"swap_used_pct": round(swap_val, 1), "max_pct": swap_max_pct},
                    }
                )

    # 3. Odorik SIP registrace v asterisk-test (< 3 Registered)
    sip_error = snapshot.get("sip_error")
    sip_reg = snapshot.get("sip_registered")
    if sip_error or sip_reg is None or int(sip_reg) < int(sip_expected):
        reg_display = "chyba" if sip_reg is None else str(int(sip_reg))
        err_suffix = f" ({sip_error})" if sip_error else ""
        alerts.append(
            {
                "fingerprint": "infra-odorik-sip",
                "check": "infra_health",
                "severity": "critical",
                "summary": (
                    f"Odorik SIP registrace v asterisk-test: {reg_display}/{sip_expected} Registered{err_suffix}"
                ),
                "details": {
                    "registered": sip_reg,
                    "expected": sip_expected,
                    "error": sip_error,
                },
            }
        )

    # 4. HTTP dostupnost akademie.polarita.cz a firma.polarita.cz
    for probe in snapshot.get("http_probes") or []:
        if not isinstance(probe, dict):
            continue
        name = str(probe.get("name") or "web").strip()
        url = str(probe.get("url") or "").strip()
        code = int(probe.get("status_code") or 0)
        elapsed = float(probe.get("elapsed_s") or 0.0)
        err = probe.get("error")
        is_failed = bool(err) or code == 0 or code >= 500 or elapsed > float(http_timeout_s)
        if is_failed:
            code_str = f"{code:03d}" if code == 0 else str(code)
            reason = str(err) if err else (f"HTTP {code_str}" if (code == 0 or code >= 500) else f"timeout {elapsed:.2f}s")
            alerts.append(
                {
                    "fingerprint": f"infra-http:{name}",
                    "check": "infra_health",
                    "severity": "critical",
                    "summary": f"Web {url} nedostupný/pomalý: HTTP {code_str}, {elapsed:.2f} s ({reason})",
                    "details": {
                        "name": name,
                        "url": url,
                        "status_code": code,
                        "elapsed_s": round(elapsed, 2),
                        "error": err,
                    },
                }
            )

    infra_status = STATUS_UNKNOWN if (unknown_fps and not alerts) else ("alert" if alerts else "ok")
    return {
        "check": "infra_health",
        "status": infra_status,
        "status_label": STATUS_UNKNOWN_LABEL if unknown_fps else ("alert" if alerts else "ok"),
        "alerts": alerts,
        "unknown_fingerprints": unknown_fps,
        "metrics": {
            "load_5m": snapshot.get("load_5m"),
            "mem_available_mib": snapshot.get("mem_available_mib"),
            "swap_used_pct": snapshot.get("swap_used_pct"),
            "sip_registered": snapshot.get("sip_registered"),
            "sip_error": snapshot.get("sip_error"),
            "load_error": snapshot.get("load_error"),
            "mem_error": snapshot.get("mem_error"),
            "http_probes": snapshot.get("http_probes") or [],
        },
    }


def _ensure_channel_tracking(entry: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """Zajistí samostatnou evidenci doručení pro kanály `zulip` a `telegram` (včetně migrace staršího state.json)."""
    channels = entry.get("channels")
    if isinstance(channels, dict):
        out: dict[str, dict[str, Any]] = {}
        for ch in ("zulip", "telegram"):
            raw_ch = channels.get(ch)
            if isinstance(raw_ch, dict):
                out[ch] = {
                    "last_sent_ts": raw_ch.get("last_sent_ts"),
                    "last_error": raw_ch.get("last_error"),
                }
            else:
                out[ch] = {"last_sent_ts": None, "last_error": None}
        entry["channels"] = out
        return out

    legacy_ts = entry.get("last_sent_ts")
    legacy_val = float(legacy_ts) if isinstance(legacy_ts, (int, float)) and float(legacy_ts) > 0.0 else None
    out = {
        "zulip": {"last_sent_ts": legacy_val, "last_error": None},
        "telegram": {"last_sent_ts": legacy_val, "last_error": None},
    }
    entry["channels"] = out
    return out


def _channel_due(last_sent_ts: Any, now_ts: float, cooldown_sec: float) -> bool:
    if last_sent_ts is None:
        return True
    try:
        val = float(last_sent_ts)
    except (TypeError, ValueError):
        return True
    if val <= 0.0:
        return True
    return (now_ts - val) >= cooldown_sec


def reconcile_alert_state(
    state: dict[str, Any],
    current_alerts: list[dict[str, Any]],
    now_ts: float,
    cooldown_minutes: int = 30,
    *,
    unknown_checks: set[str] | frozenset[str] | list[str] | None = None,
    unknown_fingerprints: set[str] | frozenset[str] | list[str] | None = None,
    commit_sent: bool = True,
) -> tuple[dict[str, Any], list[dict[str, Any]], list[dict[str, Any]]]:
    """Deduplikuje alerty podle `fingerprint` + per-channel cooldownu a odhalí vyřešené (`RESOLVED`).

    Bezpečnostní pojistky (N27):
    - Incidenty ze skupin kontrol ve stavu `UNKNOWN` („nelze vyhodnotit“) se NIKDY automaticky neuzavírají.
    - Při `commit_sent=False` se `last_sent_ts` ani odstranění z `pending_resolved` nepotvrdí dříve,
      než daný notifikační kanál (`zulip` / `telegram`) skutečně úspěšně doručí zprávu.
    """
    prev_active = state.get("active_alerts") if isinstance(state, dict) else None
    active: dict[str, dict[str, Any]] = {}
    for k, v in (prev_active or {}).items():
        if isinstance(v, dict):
            copied = dict(v)
            if isinstance(v.get("channels"), dict):
                copied["channels"] = {
                    str(ck): dict(cv) for ck, cv in v["channels"].items() if isinstance(cv, dict)
                }
            active[str(k)] = copied

    prev_pending_resolved = state.get("pending_resolved") if isinstance(state, dict) else None
    pending_resolved: dict[str, dict[str, Any]] = {}
    for k, v in (prev_pending_resolved or {}).items():
        if isinstance(v, dict) and isinstance(v.get("alert"), dict):
            pending_resolved[str(k)] = {
                "alert": dict(v["alert"]),
                "pending_channels": [str(c) for c in (v.get("pending_channels") or []) if str(c)],
            }

    unk_checks = {str(c) for c in (unknown_checks or ())}
    unk_fps = {str(f) for f in (unknown_fingerprints or ())}
    current_by_fp = {a["fingerprint"]: a for a in current_alerts}
    cooldown_sec = float(cooldown_minutes) * 60.0

    # Pokud se dříve čekající RESOLVED incident znovu otevřel, zrušíme jeho pending_resolved záznam.
    for fp in list(pending_resolved.keys()):
        if fp in current_by_fp:
            pending_resolved.pop(fp, None)

    resolved_alerts: list[dict[str, Any]] = []
    for fp in list(active.keys()):
        if fp not in current_by_fp:
            prev = active[fp]
            prev_check = str(prev.get("check") or "")
            if prev_check in unk_checks or fp in unk_fps:
                # Výpadek zdroje / sondy: ponecháme incident otevřený ve stavu UNKNOWN (nelze vyhodnotit).
                prev["evaluation_status"] = STATUS_UNKNOWN
                prev["evaluation_label"] = STATUS_UNKNOWN_LABEL
                continue
            active.pop(fp)
            res_item = {
                "fingerprint": fp,
                "check": prev.get("check", ""),
                "severity": prev.get("severity", "warning"),
                "summary": prev.get("summary", fp),
                "first_seen_ts": prev.get("first_seen_ts"),
                "resolved_ts": now_ts,
            }
            resolved_alerts.append(res_item)
            if not commit_sent:
                req_channels = ["zulip", "telegram"] if res_item["severity"] == "critical" else ["zulip"]
                pending_resolved[fp] = {
                    "alert": dict(res_item),
                    "pending_channels": req_channels,
                }

    alerts_to_send: list[dict[str, Any]] = []
    for fp, alert in current_by_fp.items():
        sev = str(alert.get("severity") or "warning")
        if fp not in active:
            alerts_to_send.append(alert)
            entry: dict[str, Any] = {
                "first_seen_ts": now_ts,
                "last_sent_ts": now_ts if commit_sent else None,
                "last_seen_ts": now_ts,
                "severity": sev,
                "check": alert.get("check"),
                "summary": alert.get("summary"),
                "evaluation_status": "alert",
                "channels": {
                    "zulip": {"last_sent_ts": now_ts if commit_sent else None, "last_error": None},
                    "telegram": {"last_sent_ts": (now_ts if (commit_sent and sev == "critical") else None), "last_error": None},
                },
            }
            active[fp] = entry
        else:
            entry = active[fp]
            channels = _ensure_channel_tracking(entry)
            zulip_due = _channel_due(channels["zulip"].get("last_sent_ts"), now_ts, cooldown_sec)
            telegram_due = sev == "critical" and _channel_due(
                channels["telegram"].get("last_sent_ts"), now_ts, cooldown_sec
            )
            if zulip_due or telegram_due:
                alerts_to_send.append(alert)
                if commit_sent:
                    if zulip_due:
                        channels["zulip"]["last_sent_ts"] = now_ts
                    if telegram_due:
                        channels["telegram"]["last_sent_ts"] = now_ts
                    entry["last_sent_ts"] = now_ts
            entry["last_seen_ts"] = now_ts
            entry["severity"] = sev
            entry["check"] = alert.get("check")
            entry["summary"] = alert.get("summary")
            entry["evaluation_status"] = "alert"
            entry.pop("evaluation_label", None)

    new_state = {
        "updated_at": datetime.fromtimestamp(now_ts, tz=timezone.utc).isoformat(timespec="seconds"),
        "active_alerts": active,
        "pending_resolved": pending_resolved,
    }
    return new_state, alerts_to_send, resolved_alerts


def select_channel_pending_notifications(
    state: dict[str, Any],
    current_alerts: list[dict[str, Any]],
    now_ts: float,
    cooldown_minutes: int = 30,
) -> dict[str, dict[str, list[dict[str, Any]]]]:
    """Určí nezávislé fronty alertů a RESOLVED zpráv pro každý kanál (`zulip`, `telegram`) dle jeho stavu doručení."""
    active = state.get("active_alerts") if isinstance(state, dict) else {}
    pending_resolved = state.get("pending_resolved") if isinstance(state, dict) else {}
    cooldown_sec = float(cooldown_minutes) * 60.0

    queues: dict[str, dict[str, list[dict[str, Any]]]] = {
        "zulip": {"alerts": [], "resolved": []},
        "telegram": {"alerts": [], "resolved": []},
    }

    for alert in current_alerts:
        fp = alert["fingerprint"]
        sev = str(alert.get("severity") or "warning")
        entry = active.get(fp) if isinstance(active, dict) else None
        channels = _ensure_channel_tracking(entry) if isinstance(entry, dict) else {
            "zulip": {"last_sent_ts": None, "last_error": None},
            "telegram": {"last_sent_ts": None, "last_error": None},
        }
        if _channel_due(channels["zulip"].get("last_sent_ts"), now_ts, cooldown_sec):
            queues["zulip"]["alerts"].append(alert)
        if sev == "critical" and _channel_due(channels["telegram"].get("last_sent_ts"), now_ts, cooldown_sec):
            queues["telegram"]["alerts"].append(alert)

    if isinstance(pending_resolved, dict):
        for _fp, item in pending_resolved.items():
            if not isinstance(item, dict) or not isinstance(item.get("alert"), dict):
                continue
            p_channels = set(str(c) for c in (item.get("pending_channels") or []))
            res_alert = item["alert"]
            if "zulip" in p_channels:
                queues["zulip"]["resolved"].append(res_alert)
            if "telegram" in p_channels and str(res_alert.get("severity") or "") == "critical":
                queues["telegram"]["resolved"].append(res_alert)

    return queues


def record_channel_delivery_result(
    state: dict[str, Any],
    channel: str,
    *,
    sent_alert_fps: list[str] | tuple[str, ...] = (),
    sent_resolved_fps: list[str] | tuple[str, ...] = (),
    now_ts: float,
    error: str | None = None,
) -> None:
    """Potvrdí doručení (nebo zaznamená chybu bez posunu cooldownu) nezávisle pro jeden kanál."""
    active = state.setdefault("active_alerts", {})
    pending_resolved = state.setdefault("pending_resolved", {})

    for fp in sent_alert_fps:
        entry = active.get(fp)
        if not isinstance(entry, dict):
            continue
        channels = _ensure_channel_tracking(entry)
        ch_state = channels.setdefault(channel, {"last_sent_ts": None, "last_error": None})
        if error is None:
            ch_state["last_sent_ts"] = now_ts
            ch_state["last_error"] = None
            sev = str(entry.get("severity") or "warning")
            required_chs = ("zulip", "telegram") if sev == "critical" else ("zulip",)
            if all(channels.get(c, {}).get("last_sent_ts") is not None for c in required_chs):
                entry["last_sent_ts"] = now_ts
        else:
            ch_state["last_error"] = str(error)

    if error is None:
        for fp in sent_resolved_fps:
            item = pending_resolved.get(fp)
            if not isinstance(item, dict):
                continue
            rem = [c for c in (item.get("pending_channels") or []) if c != channel]
            if rem:
                item["pending_channels"] = rem
            else:
                pending_resolved.pop(fp, None)


def select_zulip_bot(creds: dict[str, Any]) -> tuple[str, dict[str, str]]:
    bots = creds.get("zulip_bots")
    if not isinstance(bots, dict):
        raise RuntimeError("V brana-creds chybí sekce zulip_bots.")
    for pid in ("3701", "3705", "3101"):
        bot = bots.get(pid)
        if isinstance(bot, dict) and bot.get("email") and bot.get("api_key"):
            return pid, {"email": str(bot["email"]), "api_key": str(bot["api_key"])}
    raise RuntimeError("V zulip_bots chybí bot 3701, 3705 i 3101.")


def send_zulip_message(
    creds: dict[str, Any],
    content: str,
    stream: str = ZULIP_STREAM,
    topic: str = ZULIP_TOPIC,
    timeout: int = 15,
) -> dict[str, Any]:
    bot_pid, bot = select_zulip_bot(creds)
    tailnet_host = str(creds.get("tailnet_host") or os.environ.get("POLARITA_TAILNET_HOST") or "localhost")
    auth = base64.b64encode(f"{bot['email']}:{bot['api_key']}".encode("utf-8")).decode("ascii")
    headers = {
        "Accept": "application/json",
        "Content-Type": "application/x-www-form-urlencoded",
        "Host": f"{tailnet_host}:8444",
        "Authorization": f"Basic {auth}",
        "X-Forwarded-Proto": "https",
    }
    form_bytes = urllib.parse.urlencode(
        {"type": "stream", "to": stream, "topic": topic, "content": content[:ZULIP_MESSAGE_MAX_LEN]}
    ).encode("utf-8")
    req = urllib.request.Request(f"{ZULIP_BASE_URL}/messages", data=form_bytes, headers=headers, method="POST")
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        text = resp.read().decode("utf-8", errors="replace")
        parsed = json.loads(text) if text.strip() else {}
    return {"bot_pid": bot_pid, "stream": stream, "topic": topic, "response": parsed}


def _format_zulip_batch(
    items: list[dict[str, Any]],
    *,
    now_iso: str,
    resolved: bool,
    max_len: int = ZULIP_MESSAGE_MAX_LEN,
) -> tuple[str, list[str]]:
    """Sestaví Zulip zprávu po jednotlivých položkách do `max_len` a vrátí `(text, included_fingerprints)` (X10)."""
    if not items:
        return "", []
    total = len(items)

    def _make_header(count: int) -> str:
        count_lbl = f"{count}" if count == total else f"{count}/{total}"
        if resolved:
            return f"**[RESOLVED]** `{now_iso}` ({count_lbl} vyřešeno):"
        return f"**[WATCHDOG ALERT]** `{now_iso}` ({count_lbl} hlášení):"

    # Rezervujeme délku pro nejdelší možnou hlavičku (např. "10/10"), aby finální zpráva nikdy nepřetekla `max_len`.
    worst_header = _make_header(total) if total == 1 else (
        f"**[RESOLVED]** `{now_iso}` ({total}/{total} vyřešeno):"
        if resolved
        else f"**[WATCHDOG ALERT]** `{now_iso}` ({total}/{total} hlášení):"
    )
    included_lines: list[str] = []
    included_fps: list[str] = []
    current_body_len = len(worst_header)

    for item in items:
        fp = str(item["fingerprint"])
        summary = str(item.get("summary", ""))
        if resolved:
            line = f"- `{fp}` — {summary}"
        else:
            sev = str(item.get("severity", "warning")).upper()
            line = f"- **[{sev}]** `{fp}` — {summary}"
        added_len = 1 + len(line)
        if current_body_len + added_len <= max_len:
            included_lines.append(line)
            included_fps.append(fp)
            current_body_len += added_len
        elif not included_lines:
            # Jediná položka je delší než celý limit — zkrátíme pouze její text, aby nezablokovala frontu.
            avail = max_len - len(worst_header) - 1
            if avail >= 4:
                trimmed = line[: avail - 3].rstrip() + "..."
            else:
                trimmed = line[: max(0, avail)]
            included_lines.append(trimmed)
            included_fps.append(fp)
            break
        else:
            break

    header = _make_header(len(included_fps))
    return "\n".join([header, *included_lines]), included_fps


def format_alert_batch(
    alerts: list[dict[str, Any]],
    now_iso: str,
    *,
    max_len: int = ZULIP_MESSAGE_MAX_LEN,
) -> tuple[str, list[str]]:
    """Sestaví dávku alertů pro Zulip `<= max_len` a vrátí `(text, included_fingerprints)`."""
    return _format_zulip_batch(alerts, now_iso=now_iso, resolved=False, max_len=max_len)


def format_resolved_batch(
    resolved: list[dict[str, Any]],
    now_iso: str,
    *,
    max_len: int = ZULIP_MESSAGE_MAX_LEN,
) -> tuple[str, list[str]]:
    """Sestaví dávku RESOLVED zpráv pro Zulip `<= max_len` a vrátí `(text, included_fingerprints)`."""
    return _format_zulip_batch(resolved, now_iso=now_iso, resolved=True, max_len=max_len)


def format_alert_message(
    alerts: list[dict[str, Any]],
    now_iso: str,
    *,
    max_len: int = ZULIP_MESSAGE_MAX_LEN,
) -> str:
    text, _ = format_alert_batch(alerts, now_iso, max_len=max_len)
    return text


def format_resolved_message(
    resolved: list[dict[str, Any]],
    now_iso: str,
    *,
    max_len: int = ZULIP_MESSAGE_MAX_LEN,
) -> str:
    text, _ = format_resolved_batch(resolved, now_iso, max_len=max_len)
    return text


def sanitize_telegram_service(service: str) -> str:
    """Validuje název služby pro `telegram_odesli.py` (pouze ASCII `-`, délka <= 160)."""
    cleaned = service.replace("—", "-").replace("–", "-").replace("·", "-").strip()
    cleaned = re.sub(r"[^\w .:/()\-áčďéěíňóřšťúůýžÁČĎÉĚÍŇÓŘŠŤÚŮÝŽ]+", " ", cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()[:160]
    if not cleaned or not TELEGRAM_SERVICE_RE.fullmatch(cleaned):
        raise ValueError(f"Neplatný název služby pro Telegram: {service!r}")
    return cleaned


def format_telegram_detail_batch(
    items: list[dict[str, Any]],
    *,
    resolved: bool = False,
    max_len: int = TELEGRAM_DETAIL_MAX_LEN,
) -> tuple[str, list[str]]:
    """Sestaví kompaktní Telegram detail po položkách přísně `<= max_len` a vrátí `(text, included_fingerprints)` (X10)."""
    if not items:
        return "", []
    prefix = "OBNOVENO: " if resolved else "ALERT: "
    included_parts: list[str] = []
    included_fps: list[str] = []

    for item in items:
        fp = str(item.get("fingerprint", "?"))
        part = re.sub(r"\s+", " ", f"{fp}: {item.get('summary', '')}").strip()
        candidate = (prefix + "; ".join([*included_parts, part])).strip()
        if len(candidate) <= max_len:
            included_parts.append(part)
            included_fps.append(fp)
        elif not included_parts:
            trimmed = candidate[: max(0, max_len - 3)].rstrip() + "..." if max_len >= 4 else candidate[: max(0, max_len)]
            included_parts.append(trimmed[len(prefix) :] if trimmed.startswith(prefix) else trimmed)
            included_fps.append(fp)
            return trimmed, included_fps
        else:
            break

    return (prefix + "; ".join(included_parts)).strip(), included_fps


def format_telegram_detail(
    items: list[dict[str, Any]],
    *,
    resolved: bool = False,
    max_len: int = TELEGRAM_DETAIL_MAX_LEN,
) -> str:
    """Sestaví kompaktní Telegram detail přísně `<= 380` znaků."""
    text, _ = format_telegram_detail_batch(items, resolved=resolved, max_len=max_len)
    return text


def send_telegram_alert(
    service: str,
    status: str,
    kind: str,
    detail: str,
    *,
    telegram_bin: str | Path = DEFAULT_TELEGRAM_BIN,
    timeout: float = 30.0,
) -> dict[str, Any]:
    """Odešle kritický alert nebo RESOLVED zprávu na Telegram přes `polarita-telegram-posli`."""
    clean_service = sanitize_telegram_service(service)
    if (status, kind) not in TELEGRAM_ALLOWED_PAIRS:
        raise ValueError(f"Nepovolený pár Telegram stav/druh: {(status, kind)!r}")
    clean_detail = re.sub(r"\s+", " ", detail).strip()
    if len(clean_detail) > TELEGRAM_DETAIL_MAX_LEN:
        clean_detail = clean_detail[: TELEGRAM_DETAIL_MAX_LEN - 3].rstrip() + "..."

    done = subprocess.run(
        [str(telegram_bin), clean_service, status, kind, clean_detail],
        text=True,
        capture_output=True,
        timeout=timeout,
        check=False,
    )
    if done.returncode != 0:
        err = (done.stderr or done.stdout or f"exit={done.returncode}").strip()
        raise RuntimeError(f"polarita-telegram-posli selhal: {err}")
    return {
        "service": clean_service,
        "status": status,
        "kind": kind,
        "detail_len": len(clean_detail),
        "stdout": (done.stdout or "").strip(),
    }


def fetch_db_snapshots(creds: dict[str, Any]) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[dict[str, Any]]]:
    stuck_runs_sql = (
        "SELECT coalesce(json_agg(row_to_json(t)), '[]'::json)::text FROM ("
        "  SELECT 'heartbeat_run' AS kind, hr.id AS run_id, hr.agent_id, "
        "         a.metadata->>'polaritaId' AS agent_pid, a.name AS agent_name, "
        "         hr.status, hr.started_at "
        "  FROM heartbeat_runs hr "
        "  LEFT JOIN agents a ON a.id = hr.agent_id "
        "  WHERE hr.status = 'running'"
        ") t;"
    )
    paused_agents_sql = (
        "SELECT coalesce(json_agg(row_to_json(t)), '[]'::json)::text FROM ("
        "  SELECT 'agent' AS kind, a.id AS agent_id, "
        "         a.metadata->>'polaritaId' AS agent_pid, a.name AS agent_name, "
        "         a.status, "
        "         coalesce(to_jsonb(a)->>'lifecycle_state', a.metadata->>'lifecycle_state') AS lifecycle_state, "
        "         a.updated_at, "
        "         EXISTS ("
        "           SELECT 1 FROM budget_incidents bi "
        "           WHERE bi.resolved_at IS NULL "
        "             AND (to_jsonb(bi)->>'agent_id' = a.id::text "
        "                  OR (to_jsonb(bi)->>'scope_type' = 'agent' AND to_jsonb(bi)->>'scope_id' = a.id::text))"
        "         ) AS has_open_budget_incident "
        "  FROM agents a "
        "  WHERE a.status = 'paused' "
        "     OR coalesce(to_jsonb(a)->>'lifecycle_state', a.metadata->>'lifecycle_state') = 'pausing'"
        ") t;"
    )
    agents_budget_sql = (
        "SELECT coalesce(json_agg(row_to_json(t)), '[]'::json)::text FROM ("
        "  SELECT id AS agent_id, metadata->>'polaritaId' AS pid, name, status, "
        "         budget_monthly_cents, spent_monthly_cents "
        "  FROM agents"
        ") t;"
    )
    open_incidents_sql = (
        "SELECT coalesce(json_agg(row_to_json(t)), '[]'::json)::text FROM ("
        "  SELECT bi.*, a.metadata->>'polaritaId' AS agent_pid, a.name AS agent_name "
        "  FROM budget_incidents bi "
        "  LEFT JOIN agents a ON (bi.scope_type = 'agent' AND bi.scope_id = a.id) "
        "  WHERE bi.resolved_at IS NULL"
        ") t;"
    )

    stuck_rows = pg_query_json(creds, stuck_runs_sql) + pg_query_json(creds, paused_agents_sql)
    agents_rows = pg_query_json(creds, agents_budget_sql)
    open_incidents = pg_query_json(creds, open_incidents_sql)
    return stuck_rows, agents_rows, open_incidents


def load_state(state_path: Path) -> dict[str, Any]:
    if not state_path.is_file():
        return {"active_alerts": {}}
    try:
        data = json.loads(state_path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {"active_alerts": {}}
    except (OSError, json.JSONDecodeError):
        return {"active_alerts": {}}


def save_state(state_path: Path, state: dict[str, Any]) -> None:
    state_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = state_path.with_suffix(".json.tmp")
    tmp_path.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    tmp_path.replace(state_path)


def append_jsonl(log_path: Path, entry: dict[str, Any]) -> None:
    log_path.parent.mkdir(parents=True, exist_ok=True)
    with log_path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(entry, ensure_ascii=False) + "\n")


def run_once(args: argparse.Namespace) -> dict[str, Any]:
    now_dt = utc_now()
    now_ts = now_dt.timestamp()
    now_iso = now_dt.isoformat(timespec="seconds")

    creds_path = resolve_creds_path(args.creds_file)
    creds = load_credentials(creds_path)

    pg_error: str | None = None
    stuck_rows: list[dict[str, Any]] = []
    agents_rows: list[dict[str, Any]] = []
    open_incidents: list[dict[str, Any]] = []

    try:
        stuck_rows, agents_rows, open_incidents = fetch_db_snapshots(creds)
    except Exception as exc:  # noqa: BLE001
        pg_error = f"{type(exc).__name__}: {exc}"

    checks: dict[str, Any] = {}
    all_alerts: list[dict[str, Any]] = []
    unknown_checks: set[str] = set()
    unknown_fingerprints: set[str] = set()

    if pg_error is not None:
        pg_alert = {
            "fingerprint": "watchdog-pg-error",
            "check": "postgresql",
            "severity": "critical",
            "summary": f"Selhal read-only dotaz do PostgreSQL db_paperclip: {pg_error}",
            "details": {"error": pg_error},
        }
        unknown_checks.update({"stuck_agents", "finops_quota"})
        checks["stuck_agents"] = {
            "check": "stuck_agents",
            "status": STATUS_UNKNOWN,
            "status_label": STATUS_UNKNOWN_LABEL,
            "error": pg_error,
            "alerts": [],
        }
        checks["finops_quota"] = {
            "check": "finops_quota",
            "status": STATUS_UNKNOWN,
            "status_label": STATUS_UNKNOWN_LABEL,
            "error": pg_error,
            "alerts": [],
        }
        all_alerts.append(pg_alert)
    else:
        stuck_res = check_stuck_agents(stuck_rows, now_dt, max_running_minutes=args.max_running_minutes)
        finops_res = check_finops_quota(
            agents_rows,
            open_incidents,
            company_cap_cents=args.company_cap_cents,
            agent_warn_pct=args.agent_warn_pct,
            company_warn_pct=args.company_warn_pct,
        )
        checks["stuck_agents"] = stuck_res
        checks["finops_quota"] = finops_res
        all_alerts.extend(stuck_res["alerts"])
        all_alerts.extend(finops_res["alerts"])

    try:
        trans_res = check_transcription_queue(
            args.spool_dir,
            max_age_minutes=args.transcription_max_age_minutes,
            now_ts=now_ts,
            transcripts_dir=getattr(args, "transcripts_dir", None),
        )
        checks["transcription_queue"] = trans_res
        all_alerts.extend(trans_res["alerts"])
    except Exception as exc:  # noqa: BLE001
        trans_err = f"{type(exc).__name__}: {exc}"
        unknown_checks.add("transcription_queue")
        checks["transcription_queue"] = {
            "check": "transcription_queue",
            "status": STATUS_UNKNOWN,
            "status_label": STATUS_UNKNOWN_LABEL,
            "error": trans_err,
            "alerts": [],
        }
        all_alerts.append(
            {
                "fingerprint": "watchdog-transcription-error",
                "check": "watchdog_probe",
                "severity": "critical",
                "summary": f"Selhala kontrola fronty přepisů (nelze vyhodnotit): {trans_err}",
                "details": {"error": trans_err},
            }
        )

    state_path = Path(args.state_file)
    prev_state = load_state(state_path)
    prev_active = prev_state.get("active_alerts") if isinstance(prev_state, dict) else {}

    if not getattr(args, "skip_infra", False):
        try:
            infra_snapshot = collect_infra_snapshot(
                asterisk_container=getattr(args, "asterisk_container", DEFAULT_ASTERISK_CONTAINER),
                http_timeout=float(getattr(args, "http_timeout", 6.0)),
            )
            infra_res = check_infra_health(
                infra_snapshot,
                prev_active_alerts=prev_active if isinstance(prev_active, dict) else {},
                load_5m_crit=float(getattr(args, "load_5m_crit", 10.0)),
                load_5m_recover=float(getattr(args, "load_5m_recover", 8.0)),
                mem_min_mib=float(getattr(args, "mem_min_mib", 400.0)),
                swap_max_pct=float(getattr(args, "swap_max_pct", 85.0)),
                sip_expected=int(getattr(args, "sip_expected", 3)),
                http_timeout_s=float(getattr(args, "http_timeout", 6.0)),
            )
            checks["infra_health"] = infra_res
            all_alerts.extend(infra_res["alerts"])
            unknown_fingerprints.update(infra_res.get("unknown_fingerprints") or [])
        except Exception as exc:  # noqa: BLE001
            infra_err = f"{type(exc).__name__}: {exc}"
            unknown_checks.add("infra_health")
            checks["infra_health"] = {
                "check": "infra_health",
                "status": STATUS_UNKNOWN,
                "status_label": STATUS_UNKNOWN_LABEL,
                "error": infra_err,
                "alerts": [],
            }
            all_alerts.append(
                {
                    "fingerprint": "watchdog-infra-error",
                    "check": "watchdog_probe",
                    "severity": "critical",
                    "summary": f"Selhala infrastrukturní sonda (nelze vyhodnotit): {infra_err}",
                    "details": {"error": infra_err},
                }
            )

    new_state, alerts_to_send, resolved_alerts = reconcile_alert_state(
        prev_state,
        all_alerts,
        now_ts=now_ts,
        cooldown_minutes=args.cooldown_minutes,
        unknown_checks=unknown_checks,
        unknown_fingerprints=unknown_fingerprints,
        commit_sent=False,
    )
    channel_queues = select_channel_pending_notifications(
        new_state,
        all_alerts,
        now_ts=now_ts,
        cooldown_minutes=args.cooldown_minutes,
    )

    zulip_results: list[dict[str, Any]] = []
    zulip_errors: list[str] = []
    telegram_results: list[dict[str, Any]] = []
    telegram_errors: list[str] = []

    zulip_alerts = channel_queues["zulip"]["alerts"]
    zulip_resolved = channel_queues["zulip"]["resolved"]
    telegram_alerts = channel_queues["telegram"]["alerts"]
    telegram_resolved = channel_queues["telegram"]["resolved"]
    tg_bin = getattr(args, "telegram_bin", DEFAULT_TELEGRAM_BIN)

    zulip_alerts_sent_fps: list[str] = []
    zulip_resolved_sent_fps: list[str] = []
    telegram_alerts_sent_fps: list[str] = []
    telegram_resolved_sent_fps: list[str] = []
    zulip_alerts_deferred_fps: list[str] = []
    zulip_resolved_deferred_fps: list[str] = []
    telegram_alerts_deferred_fps: list[str] = []
    telegram_resolved_deferred_fps: list[str] = []

    if not args.dry_run:
        if zulip_alerts:
            z_msg, z_fps = format_alert_batch(zulip_alerts, now_iso)
            z_fps_set = set(z_fps)
            zulip_alerts_deferred_fps = [a["fingerprint"] for a in zulip_alerts if a["fingerprint"] not in z_fps_set]
            try:
                zulip_results.append(send_zulip_message(creds, z_msg))
                record_channel_delivery_result(new_state, "zulip", sent_alert_fps=z_fps, now_ts=now_ts)
                zulip_alerts_sent_fps = z_fps
            except Exception as exc:  # noqa: BLE001
                err_msg = f"alert: {type(exc).__name__}: {exc}"
                zulip_errors.append(err_msg)
                record_channel_delivery_result(new_state, "zulip", sent_alert_fps=z_fps, now_ts=now_ts, error=err_msg)
        if zulip_resolved:
            zr_msg, zr_fps = format_resolved_batch(zulip_resolved, now_iso)
            zr_fps_set = set(zr_fps)
            zulip_resolved_deferred_fps = [r["fingerprint"] for r in zulip_resolved if r["fingerprint"] not in zr_fps_set]
            try:
                zulip_results.append(send_zulip_message(creds, zr_msg))
                record_channel_delivery_result(new_state, "zulip", sent_resolved_fps=zr_fps, now_ts=now_ts)
                zulip_resolved_sent_fps = zr_fps
            except Exception as exc:  # noqa: BLE001
                err_msg = f"resolved: {type(exc).__name__}: {exc}"
                zulip_errors.append(err_msg)
                record_channel_delivery_result(new_state, "zulip", sent_resolved_fps=zr_fps, now_ts=now_ts, error=err_msg)
        if telegram_alerts:
            t_detail, t_fps = format_telegram_detail_batch(telegram_alerts, resolved=False)
            t_fps_set = set(t_fps)
            telegram_alerts_deferred_fps = [a["fingerprint"] for a in telegram_alerts if a["fingerprint"] not in t_fps_set]
            try:
                telegram_results.append(
                    send_telegram_alert(
                        TELEGRAM_SERVICE_NAME,
                        "CRITICAL",
                        "PROBLEM",
                        t_detail,
                        telegram_bin=tg_bin,
                    )
                )
                record_channel_delivery_result(new_state, "telegram", sent_alert_fps=t_fps, now_ts=now_ts)
                telegram_alerts_sent_fps = t_fps
            except Exception as exc:  # noqa: BLE001
                err_msg = f"alert: {type(exc).__name__}: {exc}"
                telegram_errors.append(err_msg)
                record_channel_delivery_result(new_state, "telegram", sent_alert_fps=t_fps, now_ts=now_ts, error=err_msg)
        if telegram_resolved:
            tr_detail, tr_fps = format_telegram_detail_batch(telegram_resolved, resolved=True)
            tr_fps_set = set(tr_fps)
            telegram_resolved_deferred_fps = [r["fingerprint"] for r in telegram_resolved if r["fingerprint"] not in tr_fps_set]
            try:
                telegram_results.append(
                    send_telegram_alert(
                        TELEGRAM_SERVICE_NAME,
                        "OK",
                        "RECOVERY",
                        tr_detail,
                        telegram_bin=tg_bin,
                    )
                )
                record_channel_delivery_result(new_state, "telegram", sent_resolved_fps=tr_fps, now_ts=now_ts)
                telegram_resolved_sent_fps = tr_fps
            except Exception as exc:  # noqa: BLE001
                err_msg = f"resolved: {type(exc).__name__}: {exc}"
                telegram_errors.append(err_msg)
                record_channel_delivery_result(new_state, "telegram", sent_resolved_fps=tr_fps, now_ts=now_ts, error=err_msg)
        save_state(state_path, new_state)

    has_unknown = bool(unknown_checks or unknown_fingerprints)
    if has_unknown:
        overall_status = STATUS_UNKNOWN
    elif all_alerts:
        overall_status = "alert"
    else:
        overall_status = "ok"

    delivered_alert_fps = sorted(set(zulip_alerts_sent_fps) | set(telegram_alerts_sent_fps))
    report = {
        "timestamp": now_iso,
        "status": overall_status,
        "status_label": STATUS_UNKNOWN_LABEL if has_unknown else overall_status,
        "unknown_checks": sorted(unknown_checks),
        "unknown_fingerprints": sorted(unknown_fingerprints),
        "dry_run": bool(args.dry_run),
        "alerts_active_count": len(all_alerts),
        "alerts_sent_count": len(delivered_alert_fps) if not args.dry_run else 0,
        "alerts_would_send_count": len(alerts_to_send),
        "resolved_count": len(resolved_alerts),
        "alerts_to_send": alerts_to_send,
        "resolved_alerts": resolved_alerts,
        "checks": checks,
        "zulip_sent": zulip_results,
        "zulip_errors": zulip_errors,
        "telegram_sent": telegram_results,
        "telegram_errors": telegram_errors,
        "channel_delivery": {
            "zulip": {
                "alerts_sent": zulip_alerts_sent_fps,
                "alerts_deferred": zulip_alerts_deferred_fps,
                "resolved_sent": zulip_resolved_sent_fps,
                "resolved_deferred": zulip_resolved_deferred_fps,
                "errors": zulip_errors,
            },
            "telegram": {
                "alerts_sent": telegram_alerts_sent_fps,
                "alerts_deferred": telegram_alerts_deferred_fps,
                "resolved_sent": telegram_resolved_sent_fps,
                "resolved_deferred": telegram_resolved_deferred_fps,
                "errors": telegram_errors,
            },
        },
    }

    if not args.dry_run:
        append_jsonl(
            Path(args.log_file),
            {
                "timestamp": now_iso,
                "status": overall_status,
                "unknown_checks": sorted(unknown_checks),
                "alerts_active": [a["fingerprint"] for a in all_alerts],
                "alerts_sent": delivered_alert_fps,
                "resolved": [r["fingerprint"] for r in resolved_alerts],
                "zulip_errors": zulip_errors,
                "telegram_errors": telegram_errors,
                "pg_error": pg_error,
            },
        )

    return report


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Minutový provozní watchdog Polarita s.r.o. (M-03)")
    parser.add_argument("--once", action="store_true", help="Jednorázový běh (pro systemd timer).")
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Neodesílá nic do Zulipu ani nemění stavový soubor, vytiskne JSON report na stdout.",
    )
    parser.add_argument("--creds-file", default=None, help="Přepis cesty k brana-creds JSON souboru.")
    parser.add_argument(
        "--spool-dir",
        default=os.environ.get("POLARITA_WATCHDOG_SPOOL", DEFAULT_SPOOL_DIR),
        help="Adresář hlasové fronty k přepisu.",
    )
    parser.add_argument(
        "--transcripts-dir",
        default=os.environ.get("POLARITA_WATCHDOG_TRANSCRIPTS", DEFAULT_TRANSCRIPTS_DIR),
        help="Adresář s výstupními přepisy (*.fect3d.json).",
    )
    parser.add_argument(
        "--state-file",
        default=os.environ.get("POLARITA_WATCHDOG_STATE", DEFAULT_STATE_PATH),
        help="Stavový soubor pro deduplikaci alertů.",
    )
    parser.add_argument(
        "--log-file",
        default=os.environ.get("POLARITA_WATCHDOG_LOG", DEFAULT_LOG_PATH),
        help="Cesta k JSONL provoznímu logu.",
    )
    parser.add_argument("--cooldown-minutes", type=int, default=30)
    parser.add_argument("--max-running-minutes", type=int, default=25)
    parser.add_argument("--transcription-max-age-minutes", type=int, default=15)
    parser.add_argument("--company-cap-cents", type=int, default=47000)
    parser.add_argument("--agent-warn-pct", type=float, default=90.0)
    parser.add_argument("--company-warn-pct", type=float, default=80.0)
    parser.add_argument("--load-5m-crit", type=float, default=10.0)
    parser.add_argument("--load-5m-recover", type=float, default=8.0)
    parser.add_argument("--mem-min-mib", type=float, default=400.0)
    parser.add_argument("--swap-max-pct", type=float, default=85.0)
    parser.add_argument("--sip-expected", type=int, default=3)
    parser.add_argument("--http-timeout", type=float, default=6.0)
    parser.add_argument("--asterisk-container", default=DEFAULT_ASTERISK_CONTAINER)
    parser.add_argument("--telegram-bin", default=DEFAULT_TELEGRAM_BIN)
    parser.add_argument("--skip-infra", action="store_true", help="Přeskočí 4. infrastrukturní hlídku.")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        report = run_once(args)
    except Exception as exc:  # noqa: BLE001
        err_payload = {"timestamp": utc_now().isoformat(timespec="seconds"), "status": "fatal", "error": str(exc)}
        print(json.dumps(err_payload, ensure_ascii=False), file=sys.stderr)
        return 1

    if args.dry_run:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
