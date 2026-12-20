#!/usr/bin/env python3
"""Ranní 07:00 briefing jednatele od Anny Sedláčkové (ai · 3602 · tajemnik).

Čistý Python 3 (pouze standardní knihovna, bez externích pip balíčků).
Sbírá živá provozní data na hostiteli `polarita-hq`:
  1. Čekající schválení v Decisions (`db_paperclip`, `approvals WHERE status='pending'`).
  2. Hovory za posledních 24 h (`voice-agent:/var/lib/polarita-voice-agent/live-calls.jsonl`
     + `polarita_vlna34.voice_call_tasks`) s odkazem `https://firma.polarita.cz/hovory`.
  3. Revize / lhůty / kalibrace končící do 14 dnů a otevřené SVJ požadavky z `db_erp_lhutnik`.
  4. Stav cash-flow a přijatých faktur z `polarita_vlna34`.
  5. Zdraví serveru: `load average`, dostupná RAM a swap, `Odorik SIP` registrace
     (`3/3 Registered` v `asterisk-test`), dostupnost `akademie.polarita.cz`
     a `firma.polarita.cz`.

Výstupy:
  - Telegram: stručná karta přes `/usr/local/bin/polarita-telegram-posli`
    (parametr služby jen s ASCII pomlčkou `-`, detail přísně `<= 380` znaků).
  - Zulip: detailní denní přehled do `#11-vedeni` (`topic: denni-prehled`) přes
    `brana.sock` (`agent_id: "3602"`, se záložním předáním při uzavřeném kanálu).
"""

from __future__ import annotations

import argparse
import base64
from collections.abc import Callable, Mapping
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import re
import socket
import subprocess
import sys
import time
from typing import Any
import urllib.error
import urllib.parse
import urllib.request
from zoneinfo import ZoneInfo

PRAGUE_TZ = ZoneInfo("Europe/Prague")
DEFAULT_BRANA_SOCK = Path(os.environ.get("POLARITA_BRANA_SOCK", "/run/pol-agent-brana/brana.sock"))
DEFAULT_CREDS_PATH = Path("/etc/polarita/agent-brana/brana-creds")
DEFAULT_TELEGRAM_BIN = Path(os.environ.get("POLARITA_TELEGRAM_BIN", "/usr/local/bin/polarita-telegram-posli"))
DEFAULT_POSTGRES_CONTAINER = os.environ.get("POLARITA_POSTGRES_VM", "postgres-test")
DEFAULT_VOICE_CONTAINER = os.environ.get("POLARITA_VOICE_VM", "voice-agent")
DEFAULT_ASTERISK_CONTAINER = os.environ.get("POLARITA_ASTERISK_VM", "asterisk-test")
DEFAULT_VOICE_JSONL = "/var/lib/polarita-voice-agent/live-calls.jsonl"

ZULIP_BASE_URL = "http://127.0.0.1:18465/api/v1"
ZULIP_STREAM = "11-vedeni"
ZULIP_TOPIC = "denni-prehled"
BRIEFING_AGENT_ID = "3602"
FALLBACK_RELAY_AGENT_ID = "3101"
CALLS_PORTAL_URL = "https://firma.polarita.cz/hovory"

TELEGRAM_SERVICE_NAME = "Ranni briefing - Anna 3602"
TELEGRAM_SERVICE_RE = re.compile(r"^[\w .:/()\-áčďéěíňóřšťúůýžÁČĎÉĚÍŇÓŘŠŤÚŮÝŽ]{1,160}$")
TELEGRAM_DETAIL_MAX_LEN = 380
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

HTTP_TARGETS: tuple[tuple[str, str], ...] = (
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


def _fmt_czk(amount: float | int) -> str:
    return f"{round(float(amount)):,}".replace(",", " ")


def sanitize_telegram_service(service: str) -> str:
    """Zajistí platný název služby pro `telegram_odesli.py` (pouze ASCII `-`, bez `—`)."""
    cleaned = service.replace("—", "-").replace("–", "-").replace("·", "-").strip()
    cleaned = re.sub(r"[^\w .:/()\-áčďéěíňóřšťúůýžÁČĎÉĚÍŇÓŘŠŤÚŮÝŽ]+", " ", cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()[:160]
    if not cleaned or not TELEGRAM_SERVICE_RE.fullmatch(cleaned):
        raise ValueError(f"Neplatný název služby pro Telegram: {service!r}")
    return cleaned


def truncate_telegram_detail(detail: str, max_len: int = TELEGRAM_DETAIL_MAX_LEN) -> str:
    """Ořízne text detailu na přísný limit `<= 380` znaků bez rozbití UTF-8."""
    compact = re.sub(r"\s+", " ", detail).strip()
    if len(compact) <= max_len:
        return compact
    if max_len <= 3:
        return compact[:max_len]
    return compact[: max_len - 3].rstrip() + "..."


def _run_psql_json(
    target_database: str,
    sql: str,
    *,
    postgres_container: str = DEFAULT_POSTGRES_CONTAINER,
    timeout: float = 45.0,
) -> Any:
    """Spustí read-only dotaz přes `incus exec -T postgres-test -- runuser -u postgres -- psql`."""
    cmd = [
        "incus",
        "exec",
        "-T",
        postgres_container,
        "--",
        "runuser",
        "-u",
        "postgres",
        "--",
        "psql",
        "-XqAt",
        "-v",
        "ON_ERROR_STOP=1",
        "-d",
        target_database,
        "-c",
        sql,
    ]
    done = subprocess.run(cmd, text=True, capture_output=True, timeout=timeout, check=False)
    if done.returncode != 0:
        err = (done.stderr or done.stdout or f"exit={done.returncode}").strip()
        raise RuntimeError(f"psql ({target_database}) selhal: {err}")
    raw = (done.stdout or "").strip()
    return json.loads(raw) if raw else {}


def parse_live_calls_jsonl(raw_text: str, now_utc: datetime, window_hours: int = 24) -> dict[str, Any]:
    """Vyhodnotí záznamy hovorů z `live-calls.jsonl` za posledních `window_hours` hodin."""
    cutoff = now_utc - timedelta(hours=window_hours)
    segments: list[dict[str, Any]] = []
    unique_call_ids: set[str] = set()
    total_duration_s = 0.0
    callers: list[str] = []

    for line in raw_text.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            rec = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(rec, dict):
            continue
        ts = _parse_utc_dt(rec.get("timestamp"))
        if ts is None or ts < cutoff:
            continue
        segments.append(rec)
        call_id = str(rec.get("call_id") or "").strip()
        if call_id:
            unique_call_ids.add(call_id)
        try:
            total_duration_s += max(0.0, float(rec.get("duration_s") or 0.0))
        except (TypeError, ValueError):
            pass
        caller = str(rec.get("caller_name") or rec.get("caller_phone") or "").strip()
        if caller and caller not in callers:
            callers.append(caller)

    return {
        "unique_calls_24h": len(unique_call_ids) if unique_call_ids else len(segments),
        "segments_24h": len(segments),
        "total_duration_s": round(total_duration_s, 1),
        "callers": callers[:5],
    }


def parse_meminfo(raw_text: str) -> dict[str, float]:
    """Vypočítá dostupnou RAM (MiB), celkovou RAM (MiB) a využití swapu (%) z `/proc/meminfo`."""
    values_kib: dict[str, float] = {}
    for line in raw_text.splitlines():
        if ":" not in line:
            continue
        key, rest = line.split(":", 1)
        parts = rest.strip().split()
        if not parts:
            continue
        try:
            values_kib[key.strip()] = float(parts[0])
        except ValueError:
            continue

    mem_total_mib = values_kib.get("MemTotal", 0.0) / 1024.0
    mem_avail_kib = values_kib.get("MemAvailable")
    if mem_avail_kib is None:
        mem_avail_kib = values_kib.get("MemFree", 0.0) + values_kib.get("Buffers", 0.0) + values_kib.get("Cached", 0.0)
    mem_available_mib = mem_avail_kib / 1024.0

    swap_total = values_kib.get("SwapTotal", 0.0)
    swap_free = values_kib.get("SwapFree", 0.0)
    swap_used_pct = ((swap_total - swap_free) / swap_total * 100.0) if swap_total > 0.0 else 0.0

    return {
        "mem_total_mib": round(mem_total_mib, 1),
        "mem_available_mib": round(mem_available_mib, 1),
        "swap_total_mib": round(swap_total / 1024.0, 1),
        "swap_used_pct": round(max(0.0, min(100.0, swap_used_pct)), 1),
    }


def parse_loadavg(raw_text: str) -> dict[str, float]:
    parts = raw_text.strip().split()
    if len(parts) < 3:
        raise ValueError(f"Neplatný obsah /proc/loadavg: {raw_text!r}")
    return {
        "load_1m": round(float(parts[0]), 2),
        "load_5m": round(float(parts[1]), 2),
        "load_15m": round(float(parts[2]), 2),
    }


def parse_odorik_sip_registrations(raw_output: str, expected: int = 3) -> dict[str, Any]:
    """Vyhodnotí výstup `asterisk -rx 'pjsip show registrations'` pro trunky Odorik."""
    registered: list[str] = []
    unregistered: list[str] = []
    for line in raw_output.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("<") or stripped.startswith("=") or stripped.startswith("Objects"):
            continue
        if "odorik" not in stripped.lower():
            continue
        parts = stripped.split()
        reg_name = parts[0] if parts else stripped
        if re.search(r"\bRegistered\b", stripped):
            registered.append(reg_name)
        else:
            unregistered.append(reg_name)

    return {
        "registered": len(registered),
        "expected": expected,
        "ok": len(registered) >= expected,
        "registrations": registered,
        "unregistered": unregistered,
    }


def probe_http_url(name: str, url: str, timeout: float = 6.0) -> dict[str, Any]:
    """Ověří HTTP dostupnost URL s timeoutem (HTTP < 500 = OK, >= 500 nebo 000 = chyba)."""
    opener = urllib.request.build_opener(_NoRedirectHandler())
    req = urllib.request.Request(url, method="GET", headers={"User-Agent": "Polarita-Briefing/1.0"})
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
    elapsed = round(time.monotonic() - t0, 2)
    ok = (error is None) and (0 < status_code < 500) and (elapsed <= timeout)
    if elapsed > timeout and error is None:
        error = f"timeout {elapsed:.2f}s > {timeout:.1f}s"
    return {
        "name": name,
        "url": url,
        "status_code": status_code,
        "elapsed_s": elapsed,
        "ok": ok,
        "error": error,
    }


def collect_decisions(
    *,
    psql_fn: Callable[[str, str], Any] = _run_psql_json,
) -> dict[str, Any]:
    sql = (
        "SELECT json_build_object("
        "  'pending_count', count(*)::int,"
        "  'items', coalesce(json_agg(json_build_object("
        "    'id', id::text, 'type', type, 'created_at', created_at"
        "  ) ORDER BY created_at ASC), '[]'::json)"
        ")::text "
        "FROM approvals WHERE status = 'pending';"
    )
    try:
        data = psql_fn("db_paperclip", sql)
        items = data.get("items") if isinstance(data, dict) else []
        return {
            "pending_count": int(data.get("pending_count", 0)) if isinstance(data, dict) else 0,
            "items": list(items)[:5] if isinstance(items, list) else [],
            "error": None,
        }
    except Exception as exc:  # noqa: BLE001
        return {"pending_count": 0, "items": [], "error": f"{type(exc).__name__}: {exc}"}


def collect_calls_24h(
    now_utc: datetime,
    *,
    voice_jsonl_path: str | None = None,
    voice_container: str = DEFAULT_VOICE_CONTAINER,
    psql_fn: Callable[[str, str], Any] = _run_psql_json,
) -> dict[str, Any]:
    jsonl_stats = {"unique_calls_24h": 0, "segments_24h": 0, "total_duration_s": 0.0, "callers": []}
    jsonl_error: str | None = None
    try:
        if voice_jsonl_path:
            p = Path(voice_jsonl_path)
            raw = p.read_text(encoding="utf-8") if p.is_file() else ""
        else:
            done = subprocess.run(
                ["incus", "exec", "-T", voice_container, "--", "cat", DEFAULT_VOICE_JSONL],
                text=True,
                capture_output=True,
                timeout=30,
                check=False,
            )
            if done.returncode == 0:
                raw = done.stdout
            elif "No such file" in (done.stderr or ""):
                raw = ""
            else:
                raise RuntimeError((done.stderr or f"exit={done.returncode}").strip())
        jsonl_stats = parse_live_calls_jsonl(raw, now_utc=now_utc, window_hours=24)
    except Exception as exc:  # noqa: BLE001
        jsonl_error = f"{type(exc).__name__}: {exc}"

    tasks_24h = 0
    open_tasks = 0
    recent_tasks: list[dict[str, Any]] = []
    tasks_error: str | None = None
    sql = (
        "SELECT json_build_object("
        "  'tasks_24h', count(*) FILTER (WHERE created_at >= NOW() - INTERVAL '24 hours')::int,"
        "  'open_tasks', count(*) FILTER (WHERE status = 'open')::int,"
        "  'recent', coalesce(("
        "    SELECT json_agg(row_to_json(r)) FROM ("
        "      SELECT id, call_id, caller_name, category, priority, status, created_at "
        "      FROM polarita_vlna34.voice_call_tasks "
        "      WHERE created_at >= NOW() - INTERVAL '24 hours' "
        "      ORDER BY created_at DESC LIMIT 5"
        "    ) r"
        "  ), '[]'::json)"
        ")::text "
        "FROM polarita_vlna34.voice_call_tasks;"
    )
    try:
        res = psql_fn("db_erp_lhutnik", sql)
        if isinstance(res, dict):
            tasks_24h = int(res.get("tasks_24h", 0))
            open_tasks = int(res.get("open_tasks", 0))
            recent_tasks = list(res.get("recent") or [])[:5]
    except Exception as exc:  # noqa: BLE001
        tasks_error = f"{type(exc).__name__}: {exc}"

    return {
        "unique_calls_24h": jsonl_stats["unique_calls_24h"],
        "segments_24h": jsonl_stats["segments_24h"],
        "total_duration_s": jsonl_stats["total_duration_s"],
        "callers": jsonl_stats["callers"],
        "tasks_24h": tasks_24h,
        "open_tasks": open_tasks,
        "recent_tasks": recent_tasks,
        "portal_url": CALLS_PORTAL_URL,
        "jsonl_error": jsonl_error,
        "tasks_error": tasks_error,
    }


def collect_deadlines_and_svj(
    *,
    psql_fn: Callable[[str, str], Any] = _run_psql_json,
) -> dict[str, Any]:
    sql = (
        "SELECT json_build_object("
        "  'plan_due_14d', coalesce(("
        "    SELECT json_agg(json_build_object("
        "      'kod', kod, 'popis', popis, 'pristi_kontrola', pristi_kontrola::text, 'po_lhute', po_lhute"
        "    ) ORDER BY pristi_kontrola ASC) "
        "    FROM polarita_test_lhutnik.plan "
        "    WHERE pristi_kontrola <= CURRENT_DATE + 14"
        "  ), '[]'::json),"
        "  'revize_due_14d', coalesce(("
        "    SELECT json_agg(json_build_object("
        "      'objekt', objekt, 'zarizeni', zarizeni, 'platnost', platnost::text"
        "    ) ORDER BY platnost ASC) "
        "    FROM polarita_test_spisy.revize_objektu "
        "    WHERE platnost <= CURRENT_DATE + 14"
        "  ), '[]'::json),"
        "  'meridla_due_14d', coalesce(("
        "    SELECT json_agg(json_build_object("
        "      'evidencni_cislo', evidencni_cislo, 'nazev', nazev, "
        "      'kalibrace_platna_do', kalibrace_platna_do::text, 'zbyva_dnu', zbyva_dnu"
        "    ) ORDER BY kalibrace_platna_do ASC) "
        "    FROM polarita_test_lhutnik.prehled_meridel "
        "    WHERE stav = 'aktivni' AND kalibrace_platna_do <= CURRENT_DATE + 14"
        "  ), '[]'::json),"
        "  'svj_open', coalesce(("
        "    SELECT json_agg(json_build_object("
        "      'request_id', request_id, 'title', title, 'priority', priority, 'status', status"
        "    ) ORDER BY created_at DESC) "
        "    FROM polarita_vlna34.svj_pozadavek "
        "    WHERE status NOT IN ('DONE', 'CLOSED', 'RESOLVED', 'CANCELLED')"
        "  ), '[]'::json)"
        ")::text;"
    )
    try:
        res = psql_fn("db_erp_lhutnik", sql)
        plan_due = list(res.get("plan_due_14d") or []) if isinstance(res, dict) else []
        revize_due = list(res.get("revize_due_14d") or []) if isinstance(res, dict) else []
        meridla_due = list(res.get("meridla_due_14d") or []) if isinstance(res, dict) else []
        svj_open = list(res.get("svj_open") or []) if isinstance(res, dict) else []
        return {
            "plan_due_14d": plan_due,
            "revize_due_14d": revize_due,
            "meridla_due_14d": meridla_due,
            "deadlines_total_14d": len(plan_due) + len(revize_due) + len(meridla_due),
            "svj_open": svj_open,
            "svj_open_count": len(svj_open),
            "error": None,
        }
    except Exception as exc:  # noqa: BLE001
        return {
            "plan_due_14d": [],
            "revize_due_14d": [],
            "meridla_due_14d": [],
            "deadlines_total_14d": 0,
            "svj_open": [],
            "svj_open_count": 0,
            "error": f"{type(exc).__name__}: {exc}",
        }


def collect_cashflow_invoices(
    *,
    psql_fn: Callable[[str, str], Any] = _run_psql_json,
) -> dict[str, Any]:
    sql = (
        "SELECT json_build_object("
        "  'invoices_total_count', (SELECT count(*)::int FROM polarita_vlna34.prijata_faktura_ocr),"
        "  'invoices_total_czk', coalesce((SELECT sum(celkem_s_dph)::float FROM polarita_vlna34.prijata_faktura_ocr), 0),"
        "  'pending_approval_count', ("
        "    SELECT count(*)::int FROM polarita_vlna34.prijata_faktura_ocr "
        "    WHERE substantive_status = 'ceka_na_schvaleni' OR liquidity_status = 'ceka_na_schvaleni'"
        "  ),"
        "  'pending_approval_czk', coalesce(("
        "    SELECT sum(celkem_s_dph)::float FROM polarita_vlna34.prijata_faktura_ocr "
        "    WHERE substantive_status = 'ceka_na_schvaleni' OR liquidity_status = 'ceka_na_schvaleni'"
        "  ), 0),"
        "  'ready_to_pay_count', ("
        "    SELECT count(*)::int FROM polarita_vlna34.prijata_faktura_ocr "
        "    WHERE liquidity_status = 'uvolnit_k_uhrade'"
        "  ),"
        "  'ready_to_pay_czk', coalesce(("
        "    SELECT sum(celkem_s_dph)::float FROM polarita_vlna34.prijata_faktura_ocr "
        "    WHERE liquidity_status = 'uvolnit_k_uhrade'"
        "  ), 0),"
        "  'deferred_count', ("
        "    SELECT count(*)::int FROM polarita_vlna34.prijata_faktura_ocr "
        "    WHERE liquidity_status = 'odlozit_kvuli_cashflow'"
        "  ),"
        "  'deferred_czk', coalesce(("
        "    SELECT sum(celkem_s_dph)::float FROM polarita_vlna34.prijata_faktura_ocr "
        "    WHERE liquidity_status = 'odlozit_kvuli_cashflow'"
        "  ), 0),"
        "  'contract_total_czk', coalesce((SELECT sum(contract_value_czk)::float FROM polarita_vlna34.spis_ctyri_osy), 0),"
        "  'billed_total_czk', coalesce((SELECT sum(billed_amount_czk)::float FROM polarita_vlna34.spis_ctyri_osy), 0),"
        "  'unbilled_total_czk', coalesce(("
        "    SELECT sum(GREATEST(contract_value_czk - billed_amount_czk, 0))::float FROM polarita_vlna34.spis_ctyri_osy"
        "  ), 0),"
        "  'ready_to_bill_cases', ("
        "    SELECT count(*)::int FROM polarita_vlna34.spis_ctyri_osy "
        "    WHERE technicka = 'dokonceno_technicky' AND fakturacni = 'nefakturovano'"
        "  )"
        ")::text;"
    )
    try:
        res = psql_fn("db_erp_lhutnik", sql)
        if not isinstance(res, dict):
            res = {}
        return {
            "invoices_total_count": int(res.get("invoices_total_count", 0)),
            "invoices_total_czk": round(float(res.get("invoices_total_czk", 0.0)), 2),
            "pending_approval_count": int(res.get("pending_approval_count", 0)),
            "pending_approval_czk": round(float(res.get("pending_approval_czk", 0.0)), 2),
            "ready_to_pay_count": int(res.get("ready_to_pay_count", 0)),
            "ready_to_pay_czk": round(float(res.get("ready_to_pay_czk", 0.0)), 2),
            "deferred_count": int(res.get("deferred_count", 0)),
            "deferred_czk": round(float(res.get("deferred_czk", 0.0)), 2),
            "contract_total_czk": round(float(res.get("contract_total_czk", 0.0)), 2),
            "billed_total_czk": round(float(res.get("billed_total_czk", 0.0)), 2),
            "unbilled_total_czk": round(float(res.get("unbilled_total_czk", 0.0)), 2),
            "ready_to_bill_cases": int(res.get("ready_to_bill_cases", 0)),
            "error": None,
        }
    except Exception as exc:  # noqa: BLE001
        return {
            "invoices_total_count": 0,
            "invoices_total_czk": 0.0,
            "pending_approval_count": 0,
            "pending_approval_czk": 0.0,
            "ready_to_pay_count": 0,
            "ready_to_pay_czk": 0.0,
            "deferred_count": 0,
            "deferred_czk": 0.0,
            "contract_total_czk": 0.0,
            "billed_total_czk": 0.0,
            "unbilled_total_czk": 0.0,
            "ready_to_bill_cases": 0,
            "error": f"{type(exc).__name__}: {exc}",
        }


def collect_server_health(
    *,
    asterisk_container: str = DEFAULT_ASTERISK_CONTAINER,
    http_timeout: float = 6.0,
    http_probe_fn: Callable[[str, str, float], dict[str, Any]] = probe_http_url,
) -> dict[str, Any]:
    load_info = {"load_1m": 0.0, "load_5m": 0.0, "load_15m": 0.0}
    try:
        load_info = parse_loadavg(Path("/proc/loadavg").read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        l1, l5, l15 = os.getloadavg()
        load_info = {"load_1m": round(l1, 2), "load_5m": round(l5, 2), "load_15m": round(l15, 2)}

    mem_info = {"mem_total_mib": 0.0, "mem_available_mib": 0.0, "swap_total_mib": 0.0, "swap_used_pct": 0.0}
    try:
        mem_info = parse_meminfo(Path("/proc/meminfo").read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        pass

    sip_info: dict[str, Any] = {"registered": 0, "expected": 3, "ok": False, "registrations": [], "unregistered": [], "error": None}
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
        sip_info = parse_odorik_sip_registrations(done.stdout, expected=3)
        sip_info["error"] = None
    except Exception as exc:  # noqa: BLE001
        sip_info["error"] = f"{type(exc).__name__}: {exc}"

    http_probes = [http_probe_fn(name, url, http_timeout) for name, url in HTTP_TARGETS]
    all_http_ok = all(p.get("ok") for p in http_probes)
    degraded = (
        load_info["load_5m"] > 10.0
        or mem_info["mem_available_mib"] < 400.0
        or mem_info["swap_used_pct"] > 85.0
        or not sip_info.get("ok", False)
        or not all_http_ok
    )

    return {
        **load_info,
        **mem_info,
        "sip": sip_info,
        "http_probes": http_probes,
        "all_http_ok": all_http_ok,
        "healthy": not degraded,
    }


def collect_briefing_snapshot(
    *,
    now_utc: datetime | None = None,
    psql_fn: Callable[[str, str], Any] = _run_psql_json,
    voice_jsonl_path: str | None = None,
    http_probe_fn: Callable[[str, str, float], dict[str, Any]] = probe_http_url,
) -> dict[str, Any]:
    now_dt = now_utc or utc_now()
    prague_dt = now_dt.astimezone(PRAGUE_TZ)
    return {
        "generated_at_utc": now_dt.isoformat(timespec="seconds"),
        "generated_at_prague": prague_dt.strftime("%d.%m.%Y %H:%M"),
        "date_cs": prague_dt.strftime("%d.%m.%Y"),
        "decisions": collect_decisions(psql_fn=psql_fn),
        "calls": collect_calls_24h(now_dt, voice_jsonl_path=voice_jsonl_path, psql_fn=psql_fn),
        "deadlines": collect_deadlines_and_svj(psql_fn=psql_fn),
        "cashflow": collect_cashflow_invoices(psql_fn=psql_fn),
        "server": collect_server_health(http_probe_fn=http_probe_fn),
    }


def format_telegram_card(snapshot: Mapping[str, Any]) -> dict[str, str]:
    """Sestaví stručnou kartu pro Telegram (`service` jen ASCII `-`, `detail` <= 380 znaků)."""
    decisions = snapshot.get("decisions", {})
    calls = snapshot.get("calls", {})
    deadlines = snapshot.get("deadlines", {})
    cashflow = snapshot.get("cashflow", {})
    server = snapshot.get("server", {})

    pending_dec = int(decisions.get("pending_count", 0))
    calls_cnt = int(calls.get("unique_calls_24h", 0))
    tasks_cnt = int(calls.get("tasks_24h", 0))
    dl_cnt = int(deadlines.get("deadlines_total_14d", 0))
    svj_cnt = int(deadlines.get("svj_open_count", 0))
    inv_pend = int(cashflow.get("pending_approval_count", 0))
    inv_pend_czk = _fmt_czk(cashflow.get("pending_approval_czk", 0))
    unbilled_czk = _fmt_czk(cashflow.get("unbilled_total_czk", 0))

    load_5m = float(server.get("load_5m", 0.0))
    ram_mib = int(round(float(server.get("mem_available_mib", 0.0))))
    sip = server.get("sip", {})
    sip_reg = int(sip.get("registered", 0))
    sip_exp = int(sip.get("expected", 3))

    probes = server.get("http_probes", [])
    bad_web = [p.get("name", "?") for p in probes if not p.get("ok")]
    web_txt = "OK" if not bad_web else f"POZOR({','.join(bad_web)})"

    parts = [
        f"Decisions: {pending_dec} cek.",
        f"Hovory 24h: {calls_cnt} ({tasks_cnt} uk.) {CALLS_PORTAL_URL}",
        f"Lhuty<=14d: {dl_cnt}, SVJ: {svj_cnt}",
        f"Faktury: {inv_pend} ke schv. ({inv_pend_czk} Kc), nefakt. {unbilled_czk} Kc",
        f"Server: load {load_5m:.2f}, RAM {ram_mib}M, SIP {sip_reg}/{sip_exp}, web {web_txt}",
    ]
    detail = truncate_telegram_detail(" | ".join(parts), max_len=TELEGRAM_DETAIL_MAX_LEN)
    service = sanitize_telegram_service(TELEGRAM_SERVICE_NAME)

    healthy = bool(server.get("healthy", True))
    status = "INFO" if healthy else "WARNING"
    kind = "TEST" if healthy else "PROBLEM"

    return {
        "service": service,
        "status": status,
        "kind": kind,
        "detail": detail,
    }


def format_zulip_briefing(snapshot: Mapping[str, Any]) -> str:
    """Sestaví detailní denní přehled v Markdownu do Zulipu `#11-vedeni` (`denni-prehled`)."""
    date_cs = snapshot.get("date_cs", "")
    ts_prague = snapshot.get("generated_at_prague", "")
    decisions = snapshot.get("decisions", {})
    calls = snapshot.get("calls", {})
    deadlines = snapshot.get("deadlines", {})
    cashflow = snapshot.get("cashflow", {})
    server = snapshot.get("server", {})

    lines: list[str] = [
        f"**Ranní briefing jednatele · {date_cs}** (`{ts_prague} Europe/Prague`)",
        "_Připravila Anna Sedláčková (ai · 3602 · tajemnik)_",
        "",
        "### 1. Čekající schválení (Decisions)",
    ]
    if decisions.get("error"):
        lines.append(f"- Chyba dotazu `db_paperclip`: `{decisions['error']}`")
    else:
        p_cnt = int(decisions.get("pending_count", 0))
        lines.append(f"- Čekajících schválení (`pending`): **{p_cnt}**")
        for item in decisions.get("items", [])[:5]:
            lines.append(f"  - `{item.get('id', '?')}` · typ `{item.get('type', '?')}` · vytvořeno `{item.get('created_at', '?')}`")

    lines.extend(["", "### 2. Telefonní hovory za posledních 24 h"])
    lines.append(
        f"- Živé hovory (`live-calls.jsonl`): **{calls.get('unique_calls_24h', 0)}** "
        f"({calls.get('segments_24h', 0)} úseků, celkem `{calls.get('total_duration_s', 0)} s`)"
    )
    if calls.get("callers"):
        lines.append(f"- Volající: {', '.join(calls['callers'])}")
    lines.append(
        f"- Úkoly z hovorů (`voice_call_tasks`): **{calls.get('tasks_24h', 0)}** za 24 h "
        f"(celkem otevřených: **{calls.get('open_tasks', 0)}**)"
    )
    for t in calls.get("recent_tasks", [])[:5]:
        lines.append(
            f"  - `#{t.get('id', '?')}` [{t.get('priority', 'P3')}] {t.get('caller_name') or 'volající'} "
            f"· `{t.get('category', '')}` ({t.get('status', 'open')})"
        )
    if calls.get("jsonl_error"):
        lines.append(f"- Poznámka (`live-calls.jsonl`): `{calls['jsonl_error']}`")
    if calls.get("tasks_error"):
        lines.append(f"- Poznámka (`voice_call_tasks`): `{calls['tasks_error']}`")
    lines.append(f"- Přehled hovorů a přepisů: {CALLS_PORTAL_URL}")

    lines.extend(["", "### 3. Revize, lhůty do 14 dnů a otevřené SVJ požadavky (`db_erp_lhutnik`)"])
    if deadlines.get("error"):
        lines.append(f"- Chyba dotazu `db_erp_lhutnik`: `{deadlines['error']}`")
    else:
        lines.append(
            f"- Lhůty / revize / kalibrace do 14 dnů (včetně po lhůtě): **{deadlines.get('deadlines_total_14d', 0)}**"
        )
        for item in deadlines.get("plan_due_14d", [])[:5]:
            flag = "PO LHŮTĚ" if item.get("po_lhute") else "do 14 dnů"
            lines.append(f"  - Plán `{item.get('kod')}` ({item.get('popis')}) — termín `{item.get('pristi_kontrola')}` ({flag})")
        for item in deadlines.get("revize_due_14d", [])[:5]:
            lines.append(f"  - Revize `{item.get('objekt')}` / `{item.get('zarizeni')}` — platnost do `{item.get('platnost')}`")
        for item in deadlines.get("meridla_due_14d", [])[:5]:
            lines.append(
                f"  - Kalibrace `{item.get('evidencni_cislo')}` ({item.get('nazev')}) — "
                f"do `{item.get('kalibrace_platna_do')}` (zbývá `{item.get('zbyva_dnu')}` d)"
            )
        lines.append(f"- Otevřené SVJ požadavky: **{deadlines.get('svj_open_count', 0)}**")
        for req in deadlines.get("svj_open", [])[:5]:
            lines.append(f"  - `{req.get('request_id')}` [{req.get('priority')}/{req.get('status')}] {req.get('title')}")

    lines.extend(["", "### 4. Cash-flow a faktury (`polarita_vlna34`)"])
    if cashflow.get("error"):
        lines.append(f"- Chyba dotazu cash-flow: `{cashflow['error']}`")
    else:
        lines.append(
            f"- Přijaté faktury OCR celkem: **{cashflow.get('invoices_total_count', 0)}** "
            f"(`{_fmt_czk(cashflow.get('invoices_total_czk', 0))} Kč` s DPH)"
        )
        lines.append(
            f"  - Čeká na schválení: **{cashflow.get('pending_approval_count', 0)}** "
            f"(`{_fmt_czk(cashflow.get('pending_approval_czk', 0))} Kč`)"
        )
        lines.append(
            f"  - Uvolněno k úhradě: **{cashflow.get('ready_to_pay_count', 0)}** "
            f"(`{_fmt_czk(cashflow.get('ready_to_pay_czk', 0))} Kč`)"
        )
        lines.append(
            f"  - Odloženo kvůli cash-flow: **{cashflow.get('deferred_count', 0)}** "
            f"(`{_fmt_czk(cashflow.get('deferred_czk', 0))} Kč`)"
        )
        lines.append(
            f"- Zakázky (4 osy): nasmlouváno `{_fmt_czk(cashflow.get('contract_total_czk', 0))} Kč` · "
            f"vyfakturováno `{_fmt_czk(cashflow.get('billed_total_czk', 0))} Kč` · "
            f"k dofakturování **`{_fmt_czk(cashflow.get('unbilled_total_czk', 0))} Kč`** "
            f"(technicky hotovo bez faktury: **{cashflow.get('ready_to_bill_cases', 0)}**)"
        )

    lines.extend(["", "### 5. Zdraví serveru `polarita-hq`"])
    sip = server.get("sip", {})
    sip_txt = f"**{sip.get('registered', 0)}/{sip.get('expected', 3)} Registered**"
    if sip.get("error"):
        sip_txt += f" (chyba: `{sip['error']}`)"
    lines.append(
        f"- Load average: `{server.get('load_1m', 0):.2f}` / `{server.get('load_5m', 0):.2f}` / `{server.get('load_15m', 0):.2f}`"
    )
    lines.append(
        f"- Paměť: volná/dostupná RAM **`{server.get('mem_available_mib', 0):.0f} MiB`** z `{server.get('mem_total_mib', 0):.0f} MiB` · "
        f"swap využit `{server.get('swap_used_pct', 0):.1f} %`"
    )
    lines.append(f"- Odorik SIP (`asterisk-test`): {sip_txt}")
    for probe in server.get("http_probes", []):
        st = "OK" if probe.get("ok") else "CHYBA"
        extra = f" ({probe['error']})" if probe.get("error") else ""
        lines.append(
            f"- Web `{probe.get('url')}`: **{st}** (HTTP `{probe.get('status_code', 0)}`, `{probe.get('elapsed_s', 0):.2f} s`{extra})"
        )

    return "\n".join(lines)[:3950]


def send_telegram_card(
    card: Mapping[str, str],
    *,
    telegram_bin: Path | str = DEFAULT_TELEGRAM_BIN,
    timeout: float = 55.0,
) -> dict[str, Any]:
    """Odešle kartu přes `/usr/local/bin/polarita-telegram-posli <sluzba> <stav> <druh> [detail]`."""
    service = sanitize_telegram_service(str(card["service"]))
    status = str(card["status"]).strip()
    kind = str(card["kind"]).strip()
    detail = truncate_telegram_detail(str(card.get("detail", "")), max_len=TELEGRAM_DETAIL_MAX_LEN)
    if (status, kind) not in TELEGRAM_ALLOWED_PAIRS:
        raise ValueError(f"Nepovolená kombinace Telegram stav/druh: {(status, kind)!r}")
    if len(detail) > TELEGRAM_DETAIL_MAX_LEN:
        raise ValueError(f"Detail překročil limit {TELEGRAM_DETAIL_MAX_LEN} znaků.")

    cmd = [str(telegram_bin), service, status, kind, detail]
    done = subprocess.run(cmd, text=True, capture_output=True, timeout=timeout, check=False)
    if done.returncode != 0:
        err = (done.stderr or done.stdout or f"exit={done.returncode}").strip()
        raise RuntimeError(f"polarita-telegram-posli selhal: {err}")
    return {
        "ok": True,
        "service": service,
        "status": status,
        "kind": kind,
        "detail_len": len(detail),
        "stdout": (done.stdout or "").strip(),
    }


def call_brana(
    app: str,
    action: str,
    args: dict[str, Any] | None = None,
    *,
    agent_id: str = BRIEFING_AGENT_ID,
    sock_path: Path | str = DEFAULT_BRANA_SOCK,
    timeout: float = 55.0,
) -> Any:
    payload = {"app": app, "action": action, "args": args or {}, "agent_id": agent_id}
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
        s.settimeout(timeout)
        s.connect(str(sock_path))
        s.sendall((json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8"))
        chunks: list[bytes] = []
        while True:
            buf = s.recv(65536)
            if not buf:
                break
            chunks.append(buf)
            if b"\n" in buf:
                break
    raw = b"".join(chunks).decode("utf-8", errors="replace").strip()
    if not raw:
        raise RuntimeError(f"Prázdná odpověď z brana.sock pro {app}.{action}.")
    resp = json.loads(raw)
    if not isinstance(resp, dict) or not resp.get("ok"):
        err = resp.get("error") if isinstance(resp, dict) else raw
        raise RuntimeError(f"Volání brana.sock {app}.{action} (agent {agent_id}) selhalo: {err}")
    return resp.get("data")


def _load_brana_creds(creds_file: str | None = None) -> dict[str, Any]:
    candidates: list[Path] = []
    if creds_file:
        candidates.append(Path(creds_file))
    env_creds = os.environ.get("POLARITA_BRANA_CREDS")
    if env_creds:
        candidates.append(Path(env_creds))
    cred_dir = os.environ.get("CREDENTIALS_DIRECTORY")
    if cred_dir:
        candidates.append(Path(cred_dir) / "brana-creds")
    candidates.append(DEFAULT_CREDS_PATH)

    for p in candidates:
        if p.is_file():
            return json.loads(p.read_text(encoding="utf-8"))

    cred_enc = Path("/etc/polarita/agent-brana/brana-creds.cred")
    if cred_enc.is_file():
        raw = subprocess.check_output(
            ["systemd-creds", "decrypt", "--name=brana-creds", str(cred_enc), "-"],
            text=True,
            timeout=15,
        )
        return json.loads(raw)
    raise RuntimeError("Chybí soubor tajemství brana-creds.")


def _is_timeout_exc(exc: BaseException) -> bool:
    return isinstance(exc, (TimeoutError, socket.timeout)) or "timed out" in str(exc).lower()


def send_zulip_briefing(
    content: str,
    *,
    stream: str = ZULIP_STREAM,
    topic: str = ZULIP_TOPIC,
    agent_id: str = BRIEFING_AGENT_ID,
    brana_sock: Path | str = DEFAULT_BRANA_SOCK,
    creds_file: str | None = None,
    brana_fn: Callable[..., Any] = call_brana,
) -> dict[str, Any]:
    """Odešle briefing do Zulipu `#11-vedeni` přes `brana.sock` (`agent_id="3602"`, s bezpečným fallbackem)."""
    stream_clean = stream.lstrip("#")
    sock_p = Path(brana_sock)
    errors: list[str] = []

    if sock_p.exists() or brana_fn is not call_brana:
        for pid in (agent_id, FALLBACK_RELAY_AGENT_ID):
            try:
                res = brana_fn(
                    "zulip",
                    "send_message",
                    {"stream": stream_clean, "topic": topic, "content": content[:4000]},
                    agent_id=pid,
                    sock_path=sock_p,
                )
                return {
                    "ok": True,
                    "transport": "brana.sock",
                    "requested_agent_id": agent_id,
                    "delivered_agent_id": pid,
                    "stream": stream_clean,
                    "topic": topic,
                    "response": res,
                }
            except Exception as exc:  # noqa: BLE001
                errors.append(f"brana({pid}): {exc}")
                if _is_timeout_exc(exc):
                    raise RuntimeError(
                        "Odeslání briefingu do Zulipu vypršelo (bez opakování kvůli ochraně před duplicitou): "
                        + "; ".join(errors)
                    ) from exc
                if pid == FALLBACK_RELAY_AGENT_ID:
                    break

    # Záložní přímé odeslání přes brana-creds
    try:
        creds = _load_brana_creds(creds_file)
        bots = creds.get("zulip_bots") or {}
        tailnet_host = str(creds.get("tailnet_host") or "localhost")
        for pid in (agent_id, FALLBACK_RELAY_AGENT_ID):
            bot = bots.get(pid)
            if not isinstance(bot, Mapping) or not bot.get("email") or not bot.get("api_key"):
                continue
            auth = base64.b64encode(f"{bot['email']}:{bot['api_key']}".encode("utf-8")).decode("ascii")
            headers = {
                "Accept": "application/json",
                "Content-Type": "application/x-www-form-urlencoded",
                "Host": f"{tailnet_host}:8444",
                "Authorization": f"Basic {auth}",
                "X-Forwarded-Proto": "https",
            }
            form_bytes = urllib.parse.urlencode(
                {"type": "stream", "to": stream_clean, "topic": topic, "content": content[:4000]}
            ).encode("utf-8")
            req = urllib.request.Request(f"{ZULIP_BASE_URL}/messages", data=form_bytes, headers=headers, method="POST")
            try:
                with urllib.request.urlopen(req, timeout=45) as resp:
                    parsed = json.loads(resp.read().decode("utf-8", errors="replace") or "{}")
                return {
                    "ok": True,
                    "transport": "zulip-direct",
                    "requested_agent_id": agent_id,
                    "delivered_agent_id": pid,
                    "stream": stream_clean,
                    "topic": topic,
                    "response": parsed,
                }
            except Exception as exc:  # noqa: BLE001
                errors.append(f"direct({pid}): {exc}")
                if _is_timeout_exc(exc):
                    break
    except Exception as exc:  # noqa: BLE001
        errors.append(f"creds: {exc}")

    raise RuntimeError("Odeslání briefingu do Zulipu selhalo: " + "; ".join(errors))


def run_briefing(
    *,
    send: bool = False,
    brana_sock: Path | str = DEFAULT_BRANA_SOCK,
    creds_file: str | None = None,
    telegram_bin: Path | str = DEFAULT_TELEGRAM_BIN,
    voice_jsonl_path: str | None = None,
    snapshot: Mapping[str, Any] | None = None,
    telegram_sender: Callable[..., dict[str, Any]] = send_telegram_card,
    zulip_sender: Callable[..., dict[str, Any]] = send_zulip_briefing,
) -> dict[str, Any]:
    data = dict(snapshot) if snapshot is not None else collect_briefing_snapshot(voice_jsonl_path=voice_jsonl_path)
    tg_card = format_telegram_card(data)
    zulip_md = format_zulip_briefing(data)

    report: dict[str, Any] = {
        "mode": "send" if send else "dry-run",
        "generated_at_utc": data.get("generated_at_utc"),
        "generated_at_prague": data.get("generated_at_prague"),
        "snapshot": data,
        "telegram_card": tg_card,
        "telegram_detail_len": len(tg_card["detail"]),
        "zulip_stream": f"#{ZULIP_STREAM}",
        "zulip_topic": ZULIP_TOPIC,
        "zulip_agent_id": BRIEFING_AGENT_ID,
        "zulip_markdown": zulip_md,
        "deliveries": {},
        "errors": [],
    }

    if send:
        try:
            report["deliveries"]["telegram"] = telegram_sender(tg_card, telegram_bin=telegram_bin)
        except Exception as exc:  # noqa: BLE001
            report["errors"].append(f"telegram: {type(exc).__name__}: {exc}")

        try:
            report["deliveries"]["zulip"] = zulip_sender(
                zulip_md,
                stream=ZULIP_STREAM,
                topic=ZULIP_TOPIC,
                agent_id=BRIEFING_AGENT_ID,
                brana_sock=brana_sock,
                creds_file=creds_file,
            )
        except Exception as exc:  # noqa: BLE001
            report["errors"].append(f"zulip: {type(exc).__name__}: {exc}")

    return report


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Ranní 07:00 Telegram + Zulip briefing jednatele od Anny Sedláčkové (3602)."
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true", help="Pouze sesbírá data a vypíše náhled bez odeslání.")
    mode.add_argument("--send", action="store_true", help="Ostrý běh — odešle Telegram kartu i Zulip přehled.")
    parser.add_argument("--brana-sock", default=str(DEFAULT_BRANA_SOCK), help="Cesta k Unix socketu brana.sock.")
    parser.add_argument("--creds-file", default=None, help="Volitelná cesta k nešifrovanému brana-creds JSON.")
    parser.add_argument("--telegram-bin", default=str(DEFAULT_TELEGRAM_BIN), help="Cesta k polarita-telegram-posli.")
    parser.add_argument("--voice-jsonl", default=None, help="Volitelná lokální cesta k live-calls.jsonl (pro testy).")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    do_send = bool(args.send) and not bool(args.dry_run)
    report = run_briefing(
        send=do_send,
        brana_sock=args.brana_sock,
        creds_file=args.creds_file,
        telegram_bin=args.telegram_bin,
        voice_jsonl_path=args.voice_jsonl,
    )
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 1 if report["errors"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
