#!/usr/bin/env python3
"""Denní eskalační hlídka kalibrací měřidel a majetku (krok M-08).

Čistý Python 3.10+ (pouze standardní knihovna), běží na hostiteli `polarita-hq`
mimo jazykové modely. Kontroluje platnosti kalibrací v `db_erp_lhutnik`
(`polarita_test_lhutnik.prehled_meridel`), synchronizuje PDF kalibrační listy
z `Paperless-ngx` přes `brana.sock` a odesílá idempotentní eskalační hlášení
(60 / 30 / 14 dnů a expirováno s P1 tvrdým zámkem HTTP 422) do Zulip kanálu
`#14-elektro-a-zakazky` (`topic: provoz`).
"""

from __future__ import annotations

import argparse
import base64
from collections.abc import Mapping, Sequence
from datetime import date, datetime
import json
import os
from pathlib import Path
import re
import socket
import subprocess
import sys
from typing import Any
import urllib.parse
import urllib.request
from zoneinfo import ZoneInfo

PRAGUE_TZ = ZoneInfo("Europe/Prague")
DEFAULT_CREDS_PATH = Path("/etc/polarita/agent-brana/brana-creds")
DEFAULT_BRANA_SOCK = Path(os.environ.get("POLARITA_BRANA_SOCK", "/run/pol-agent-brana/brana.sock"))
DEFAULT_POSTGRES_VM = os.environ.get("POLARITA_POSTGRES_VM", "postgres-test")
ZULIP_BASE_URL = "http://127.0.0.1:18465/api/v1"
DEFAULT_STREAM = "14-elektro-a-zakazky"
DEFAULT_TOPIC = "provoz"
WATCHDOG_AGENT_PID = "3403"
FALLBACK_BOT_PIDS = ("3403", "3405", "3701", "3705", "3101")

ESCALATION_LEVEL_ORDER: dict[str, int] = {
    "expirovano": 0,
    "t14": 1,
    "t30": 2,
    "t60": 3,
}

ALLOWED_ALERT_COLUMNS = frozenset(
    {
        "upozorneni_60_at",
        "upozorneni_30_at",
        "upozorneni_14_at",
        "upozorneni_exp_at",
    }
)


def prague_today() -> date:
    return datetime.now(PRAGUE_TZ).date()


def _parse_date(value: date | datetime | str | None) -> date | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    raw = str(value).strip()
    if not raw:
        return None
    if len(raw) >= 10 and re.match(r"^\d{4}-\d{2}-\d{2}", raw):
        return date.fromisoformat(raw[:10])
    return date.fromisoformat(raw)


def _is_set(value: Any) -> bool:
    if value is None:
        return False
    if isinstance(value, str):
        return bool(value.strip())
    return bool(value)


def _paperless_download_url(doc_id: Any, explicit_url: Any = None) -> str | None:
    if isinstance(explicit_url, str) and explicit_url.strip():
        return explicit_url.strip()
    if doc_id not in (None, ""):
        return f"/archiv/documents/{int(doc_id)}/download/"
    return None


def vyhodnot_eskalaci_meridla(row: dict[str, Any], dnes: date | None = None) -> dict[str, Any] | None:
    """Vyhodnotí eskalační stupeň kalibrace jednoho měřidla (idempotentně bez duplicitního spamu)."""
    if not isinstance(row, Mapping):
        return None

    stav = str(row.get("stav") or "").strip().lower()
    if stav != "aktivni":
        return None

    platna_do = _parse_date(row.get("kalibrace_platna_do"))
    if platna_do is None:
        return None

    ref_date = _parse_date(dnes) if dnes is not None else prague_today()
    assert ref_date is not None
    zbyva_dnu = (platna_do - ref_date).days

    evidencni_cislo = str(row.get("evidencni_cislo") or "").strip()
    nazev = str(row.get("nazev") or "").strip()
    vyrobni_cislo = str(row.get("vyrobni_cislo") or "").strip()
    kalibrace_cislo = str(row.get("kalibrace_cislo") or "").strip()
    paperless_doc_id = row.get("paperless_doc_id")
    paperless_url = _paperless_download_url(paperless_doc_id, row.get("paperless_url"))

    if zbyva_dnu < 0:
        if _is_set(row.get("upozorneni_exp_at")):
            return None
        uroven = "expirovano"
        sloupec = "upozorneni_exp_at"
        priorita = "P1_ZAMEK"
        predmet = (
            f"[P1_ZAMEK] EXPIROVÁNO: {evidencni_cislo} ({nazev}) — "
            f"tvrdý kalibrační zámek (HTTP 422) je aktivní ({zbyva_dnu} d)"
        )
    elif 0 <= zbyva_dnu <= 14:
        if _is_set(row.get("upozorneni_14_at")):
            return None
        uroven = "t14"
        sloupec = "upozorneni_14_at"
        priorita = "P2_URGENT"
        predmet = f"[P2_URGENT] Kalibrace do 14 dnů: {evidencni_cislo} ({nazev}) — zbývá {zbyva_dnu} d"
    elif 15 <= zbyva_dnu <= 30:
        if _is_set(row.get("upozorneni_30_at")):
            return None
        uroven = "t30"
        sloupec = "upozorneni_30_at"
        priorita = "P2"
        predmet = f"[P2] Kalibrace do 30 dnů: {evidencni_cislo} ({nazev}) — zbývá {zbyva_dnu} d"
    elif 31 <= zbyva_dnu <= 60:
        if _is_set(row.get("upozorneni_60_at")):
            return None
        uroven = "t60"
        sloupec = "upozorneni_60_at"
        priorita = "P3"
        predmet = f"[P3] Kalibrace do 60 dnů: {evidencni_cislo} ({nazev}) — zbývá {zbyva_dnu} d"
    else:
        return None

    alert: dict[str, Any] = {
        "evidencni_cislo": evidencni_cislo,
        "nazev": nazev,
        "vyrobni_cislo": vyrobni_cislo,
        "stav": stav,
        "kalibrace_cislo": kalibrace_cislo,
        "kalibrace_platna_do": platna_do.isoformat(),
        "zbyva_dnu": zbyva_dnu,
        "uroven": uroven,
        "sloupec": sloupec,
        "timestamp_col": sloupec,
        "priorita": priorita,
        "predmet": predmet,
        "zamek_aktivni": uroven == "expirovano",
        "paperless_doc_id": paperless_doc_id,
        "paperless_url": paperless_url,
    }
    if row.get("id") is not None:
        alert["id"] = row.get("id")
    if row.get("meridlo_id") is not None:
        alert["meridlo_id"] = row.get("meridlo_id")
    return alert


def sestav_zulip_zpravu(alert: dict[str, Any]) -> str:
    """Sestaví přehlednou českou zprávu do Zulip kanálu `#14-elektro-a-zakazky` (`topic: provoz`)."""
    uroven = str(alert.get("uroven") or "").strip()
    priorita = str(alert.get("priorita") or "").strip()
    ev_cislo = str(alert.get("evidencni_cislo") or "—")
    nazev = str(alert.get("nazev") or "Měřicí přístroj")
    vyrobni = str(alert.get("vyrobni_cislo") or "—")
    kal_cislo = str(alert.get("kalibrace_cislo") or "bez čísla listu")
    platna_do = str(alert.get("kalibrace_platna_do") or "—")
    zbyva_dnu = alert.get("zbyva_dnu")
    zbyva_txt = f"{zbyva_dnu} dnů" if zbyva_dnu is not None else "—"

    paperless_url = _paperless_download_url(alert.get("paperless_doc_id"), alert.get("paperless_url"))
    if paperless_url:
        paperless_radek = f"- **Kalibrační list (Paperless-ngx PDF):** [{paperless_url}]({paperless_url})"
    else:
        paperless_radek = "- **Kalibrační list (Paperless-ngx PDF):** zatím nepřipojen (zkontroluj archiv)"

    if uroven == "expirovano":
        hlavicka = f"**[{priorita}] KALIBRACE EXPIROVALA — TVRDÝ KALIBRAČNÍ ZÁMEK (`HTTP 422`) JE AKTIVNÍ**"
        stav_radek = (
            "- **Zámek provozu:** Tvrdý kalibrační zámek (`HTTP 422`) je aktivní — "
            "rezervace přístroje i vložení do návrhu revizní zprávy jsou zablokovány až do doložení nové kalibrace."
        )
    else:
        hlavicka = f"**[{priorita}] Hlídka kalibrace měřidla ({uroven.upper()})**"
        stav_radek = f"- **Eskalační stupeň:** `{uroven}` (zbývá `{zbyva_txt}`)"

    lines = [
        hlavicka,
        f"- **Měřidlo:** `{ev_cislo}` · {nazev} (výrobní číslo: `{vyrobni}`)",
        f"- **Kalibrační list:** `{kal_cislo}` · platnost do `{platna_do}` (zbývá `{zbyva_txt}`)",
        stav_radek,
        paperless_radek,
        "- **Přehled v Lhůtníku:** `/lhutnik/meridla`",
        "- **Vlastníci / akce:** `3403` (Lukáš Král) a `3405` (Lucie Krejčová)",
    ]
    return "\n".join(lines)


def resolve_creds_path(cli_creds_file: str | None = None) -> Path:
    if cli_creds_file:
        return Path(cli_creds_file)
    env_creds = os.environ.get("POLARITA_BRANA_CREDS") or os.environ.get("POLARITA_WATCHDOG_CREDS")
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


def call_brana(
    app: str,
    action: str,
    args: dict[str, Any] | None = None,
    *,
    agent_id: str = WATCHDOG_AGENT_PID,
    sock_path: Path | str = DEFAULT_BRANA_SOCK,
    timeout: float = 35.0,
) -> Any:
    payload = {
        "app": app,
        "action": action,
        "args": args or {},
        "agent_id": agent_id,
    }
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
        raise RuntimeError(f"Volání brana.sock {app}.{action} selhalo: {err}")
    return resp.get("data")


def select_zulip_bot(creds: Mapping[str, Any]) -> tuple[str, dict[str, str]]:
    bots = creds.get("zulip_bots")
    if not isinstance(bots, Mapping):
        raise RuntimeError("V brana-creds chybí sekce zulip_bots.")
    for pid in FALLBACK_BOT_PIDS:
        bot = bots.get(pid)
        if isinstance(bot, Mapping) and bot.get("email") and bot.get("api_key"):
            return pid, {"email": str(bot["email"]), "api_key": str(bot["api_key"])}
    raise RuntimeError("V zulip_bots chybí vhodný bot (3403, 3405, 3701, 3705, 3101).")


def send_zulip_direct(
    creds: Mapping[str, Any],
    content: str,
    *,
    stream: str = DEFAULT_STREAM,
    topic: str = DEFAULT_TOPIC,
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
        {"type": "stream", "to": stream, "topic": topic, "content": content[:4000]}
    ).encode("utf-8")
    req = urllib.request.Request(f"{ZULIP_BASE_URL}/messages", data=form_bytes, headers=headers, method="POST")
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        text = resp.read().decode("utf-8", errors="replace")
        parsed = json.loads(text) if text.strip() else {}
    return {"transport": "brana-creds", "bot_pid": bot_pid, "stream": stream, "topic": topic, "response": parsed}


def send_zulip_alert(
    content: str,
    *,
    brana_sock: Path | str = DEFAULT_BRANA_SOCK,
    creds_file: str | None = None,
    stream: str = DEFAULT_STREAM,
    topic: str = DEFAULT_TOPIC,
) -> dict[str, Any]:
    """Odešle zprávu do Zulipu přes `brana.sock` (`agent_id: 3403`) s fallbackem na `brana-creds`."""
    sock_p = Path(brana_sock)
    brana_error: str | None = None
    if sock_p.exists():
        try:
            res = call_brana(
                "zulip",
                "send_message",
                {"stream": stream, "topic": topic, "content": content[:4000]},
                agent_id=WATCHDOG_AGENT_PID,
                sock_path=sock_p,
            )
            return {
                "transport": "brana.sock",
                "bot_pid": WATCHDOG_AGENT_PID,
                "stream": stream,
                "topic": topic,
                "response": res,
            }
        except Exception as exc:  # noqa: BLE001
            brana_error = f"{type(exc).__name__}: {exc}"

    try:
        creds = load_credentials(resolve_creds_path(creds_file))
        return send_zulip_direct(creds, content, stream=stream, topic=topic)
    except Exception as exc:  # noqa: BLE001
        detail = f"brana={brana_error}; fallback={type(exc).__name__}: {exc}" if brana_error else f"{type(exc).__name__}: {exc}"
        raise RuntimeError(f"Odeslání do Zulipu selhalo ({detail}).") from exc


def run_psql_in_postgres(sql: str, *, db: str = "db_erp_lhutnik", vm: str = DEFAULT_POSTGRES_VM) -> str:
    cmd = [
        "incus",
        "exec",
        "-T",
        vm,
        "--",
        "su",
        "-",
        "postgres",
        "-c",
        f"psql -XqAt -v ON_ERROR_STOP=1 -d {db}",
    ]
    done = subprocess.run(cmd, input=sql, capture_output=True, text=True, timeout=60)
    if done.returncode != 0:
        detail = (done.stderr or done.stdout or "").strip()
        raise RuntimeError(f"Dotaz do PostgreSQL ({vm}/{db}) selhal: {detail}")
    return done.stdout.strip()


def fetch_meridla_overview(vm: str = DEFAULT_POSTGRES_VM) -> list[dict[str, Any]]:
    sql = (
        "SELECT coalesce(json_agg(row_to_json(t)), '[]'::json)::text FROM ("
        "  SELECT * FROM polarita_test_lhutnik.prehled_meridel"
        "  ORDER BY kalibrace_platna_do ASC NULLS LAST, evidencni_cislo ASC"
        ") t;"
    )
    raw = run_psql_in_postgres(sql, db="db_erp_lhutnik", vm=vm)
    if not raw:
        return []
    parsed = json.loads(raw)
    return parsed if isinstance(parsed, list) else []


def fetch_meridla_missing_paperless(vm: str = DEFAULT_POSTGRES_VM) -> list[dict[str, Any]]:
    sql = (
        "SELECT coalesce(json_agg(row_to_json(t)), '[]'::json)::text FROM ("
        "  SELECT evidencni_cislo, nazev, vyrobni_cislo, kalibrace_cislo, "
        "         kalibrace_platna_do, stav, paperless_doc_id, paperless_url "
        "  FROM polarita_test_lhutnik.meridla "
        "  WHERE paperless_doc_id IS NULL "
        "  ORDER BY evidencni_cislo ASC"
        ") t;"
    )
    raw = run_psql_in_postgres(sql, db="db_erp_lhutnik", vm=vm)
    if not raw:
        return []
    parsed = json.loads(raw)
    return parsed if isinstance(parsed, list) else []


def mark_alerts_sent_in_db(alerts: Sequence[Mapping[str, Any]], *, vm: str = DEFAULT_POSTGRES_VM) -> int:
    by_col: dict[str, list[str]] = {}
    for item in alerts:
        col = str(item.get("sloupec") or item.get("timestamp_col") or "").strip()
        if col not in ALLOWED_ALERT_COLUMNS:
            raise ValueError(f"Nepovolený sloupec upozornění: {col!r}")
        ev = str(item.get("evidencni_cislo") or "").strip()
        if ev:
            by_col.setdefault(col, []).append(ev)

    if not by_col:
        return 0

    statements: list[str] = ["BEGIN;"]
    for col, keys in by_col.items():
        encoded = base64.b64encode(json.dumps(keys, ensure_ascii=False).encode("utf-8")).decode("ascii")
        statements.append(
            f"UPDATE polarita_test_lhutnik.meridla "
            f"SET {col} = coalesce({col}, now()) "
            f"WHERE evidencni_cislo IN ("
            f"  SELECT jsonb_array_elements_text(convert_from(decode('{encoded}', 'base64'), 'UTF8')::jsonb)"
            f");"
        )
    statements.append("COMMIT;")
    run_psql_in_postgres("\n".join(statements) + "\n", db="db_erp_lhutnik", vm=vm)
    return sum(len(v) for v in by_col.values())


def _score_paperless_candidate(row: Mapping[str, Any], doc: Mapping[str, Any]) -> int:
    title = str(doc.get("title") or "").lower()
    asn = str(doc.get("archive_serial_number") or "").lower()
    haystack = f"{title} {asn}"

    score = 0
    ev = str(row.get("evidencni_cislo") or "").strip().lower()
    sn = str(row.get("vyrobni_cislo") or "").strip().lower()
    kal = str(row.get("kalibrace_cislo") or "").strip().lower()

    if ev and ev in haystack:
        score += 10
    if sn and sn in haystack:
        score += 8
    if kal and kal in haystack:
        score += 8
    if score == 0:
        return 0
    if "kalibr" in title:
        score += 3
    return score


def _update_paperless_links_in_db(matches: Sequence[Mapping[str, Any]], *, vm: str = DEFAULT_POSTGRES_VM) -> int:
    if not matches:
        return 0
    payload = [
        {
            "evidencni_cislo": str(m["evidencni_cislo"]),
            "paperless_doc_id": int(m["paperless_doc_id"]),
            "paperless_url": str(m["paperless_url"]),
        }
        for m in matches
    ]
    encoded = base64.b64encode(json.dumps(payload, ensure_ascii=False).encode("utf-8")).decode("ascii")
    sql = (
        "BEGIN;\n"
        "UPDATE polarita_test_lhutnik.meridla AS m\n"
        "SET paperless_doc_id = v.paperless_doc_id,\n"
        "    paperless_url = v.paperless_url\n"
        "FROM (\n"
        "  SELECT (elem->>'evidencni_cislo') AS evidencni_cislo,\n"
        "         (elem->>'paperless_doc_id')::integer AS paperless_doc_id,\n"
        "         (elem->>'paperless_url') AS paperless_url\n"
        "  FROM jsonb_array_elements(convert_from(decode('" + encoded + "', 'base64'), 'UTF8')::jsonb) AS elem\n"
        ") AS v\n"
        "WHERE m.evidencni_cislo = v.evidencni_cislo\n"
        "  AND m.paperless_doc_id IS NULL;\n"
        "COMMIT;\n"
    )
    run_psql_in_postgres(sql, db="db_erp_lhutnik", vm=vm)
    return len(payload)


def synchronizuj_paperless_kalibrace(
    *,
    dry_run: bool = False,
    postgres_vm: str = DEFAULT_POSTGRES_VM,
    brana_sock: Path | str = DEFAULT_BRANA_SOCK,
) -> dict[str, Any]:
    """Dohledá v `Paperless-ngx` PDF kalibrační listy přes `brana.sock` a doplní chybějící odkazy."""
    rows = fetch_meridla_missing_paperless(vm=postgres_vm)
    matched: list[dict[str, Any]] = []
    errors: list[dict[str, str]] = []

    for row in rows:
        ev = str(row.get("evidencni_cislo") or "").strip()
        sn = str(row.get("vyrobni_cislo") or "").strip()
        kal = str(row.get("kalibrace_cislo") or "").strip()
        queries = [q for q in (
            f"kalibracni list {ev}" if ev else "",
            f"kalibrace {ev}" if ev else "",
            f"kalibrace {sn}" if sn else "",
            kal,
        ) if q]

        best_doc: Mapping[str, Any] | None = None
        best_score = 0
        seen_doc_ids: set[int] = set()

        for q in queries:
            try:
                res = call_brana(
                    "paperless",
                    "search_documents",
                    {"query": q, "limit": 10},
                    agent_id=WATCHDOG_AGENT_PID,
                    sock_path=brana_sock,
                )
            except Exception as exc:  # noqa: BLE001
                errors.append({"evidencni_cislo": ev, "query": q, "error": f"{type(exc).__name__}: {exc}"})
                break

            docs = res.get("documents", []) if isinstance(res, Mapping) else []
            for doc in docs:
                if not isinstance(doc, Mapping) or doc.get("id") is None:
                    continue
                doc_id = int(doc["id"])
                if doc_id in seen_doc_ids:
                    continue
                seen_doc_ids.add(doc_id)
                score = _score_paperless_candidate(row, doc)
                if score > best_score:
                    best_score = score
                    best_doc = doc
            if best_score >= 13:
                break

        if best_doc is not None and best_score >= 8:
            doc_id = int(best_doc["id"])
            matched.append(
                {
                    "evidencni_cislo": ev,
                    "paperless_doc_id": doc_id,
                    "paperless_url": f"/archiv/documents/{doc_id}/download/",
                    "paperless_title": best_doc.get("title"),
                    "score": best_score,
                }
            )

    updated_count = 0
    if not dry_run and matched:
        updated_count = _update_paperless_links_in_db(matched, vm=postgres_vm)

    return {
        "command": "sync-paperless",
        "status": "ok" if not errors else "partial",
        "dry_run": bool(dry_run),
        "checked_count": len(rows),
        "matched_count": len(matched),
        "updated_count": updated_count,
        "matched": matched,
        "errors": errors,
    }


def spust_hlidku(
    *,
    dry_run: bool = False,
    stream: str = DEFAULT_STREAM,
    topic: str = DEFAULT_TOPIC,
    dnes: date | None = None,
    postgres_vm: str = DEFAULT_POSTGRES_VM,
    brana_sock: Path | str = DEFAULT_BRANA_SOCK,
    creds_file: str | None = None,
) -> dict[str, Any]:
    """Načte přehled měřidel z `db_erp_lhutnik`, vyhodnotí eskalace a odešle hlášení do Zulipu."""
    ref_date = _parse_date(dnes) if dnes is not None else prague_today()
    assert ref_date is not None
    rows = fetch_meridla_overview(vm=postgres_vm)

    counts: dict[str, int] = {"expirovano": 0, "t14": 0, "t30": 0, "t60": 0}
    alerts: list[dict[str, Any]] = []
    for row in rows:
        alert = vyhodnot_eskalaci_meridla(row, dnes=ref_date)
        if alert is not None:
            counts[alert["uroven"]] = counts.get(alert["uroven"], 0) + 1
            alerts.append(alert)

    alerts.sort(
        key=lambda a: (
            ESCALATION_LEVEL_ORDER.get(str(a.get("uroven") or ""), 9),
            int(a.get("zbyva_dnu", 0)),
            str(a.get("evidencni_cislo") or ""),
        )
    )

    deliveries: list[dict[str, Any]] = []
    sent_alerts: list[dict[str, Any]] = []
    errors: list[dict[str, str]] = []

    if not dry_run:
        for alert in alerts:
            msg = sestav_zulip_zpravu(alert)
            try:
                delivery = send_zulip_alert(
                    msg,
                    brana_sock=brana_sock,
                    creds_file=creds_file,
                    stream=stream,
                    topic=topic,
                )
                deliveries.append(
                    {
                        "evidencni_cislo": alert["evidencni_cislo"],
                        "uroven": alert["uroven"],
                        "transport": delivery.get("transport"),
                        "bot_pid": delivery.get("bot_pid"),
                    }
                )
                sent_alerts.append(alert)
            except Exception as exc:  # noqa: BLE001
                errors.append(
                    {
                        "evidencni_cislo": str(alert.get("evidencni_cislo") or ""),
                        "uroven": str(alert.get("uroven") or ""),
                        "error": f"{type(exc).__name__}: {exc}",
                    }
                )

    updated_db_count = 0
    if not dry_run and sent_alerts:
        updated_db_count = mark_alerts_sent_in_db(sent_alerts, vm=postgres_vm)

    return {
        "command": "kalibrace-hlidka",
        "status": "ok" if not errors else "partial",
        "dry_run": bool(dry_run),
        "today": ref_date.isoformat(),
        "stream": stream,
        "topic": topic,
        "checked_rows": len(rows),
        "alerts_count": len(alerts),
        "sent_count": len(sent_alerts),
        "updated_db_count": updated_db_count,
        "counts_by_level": counts,
        "alerts": alerts,
        "deliveries": deliveries,
        "errors": errors,
    }


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Denní eskalační hlídka kalibrací měřidel a majetku (krok M-08)."
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Vyhodnotí eskalace a Paperless sync bez odeslání do Zulipu a bez zápisu do DB.",
    )
    parser.add_argument(
        "--sync-paperless",
        action="store_true",
        help="Před vyhodnocením eskalací dosynchronizuje chybějící kalibrační listy z Paperless-ngx.",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Vypíše strukturovaný JSON výstup (výchozí výstup je rovněž JSON).",
    )
    parser.add_argument("--stream", default=DEFAULT_STREAM)
    parser.add_argument("--topic", default=DEFAULT_TOPIC)
    parser.add_argument("--today", default=None, help="Volitelné referenční datum YYYY-MM-DD.")
    parser.add_argument("--postgres-vm", default=DEFAULT_POSTGRES_VM)
    parser.add_argument("--brana-sock", default=str(DEFAULT_BRANA_SOCK))
    parser.add_argument("--creds-file", default=None)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    ref_date = _parse_date(args.today) if args.today else None

    paperless_res: dict[str, Any] | None = None
    if args.sync_paperless:
        paperless_res = synchronizuj_paperless_kalibrace(
            dry_run=bool(args.dry_run),
            postgres_vm=args.postgres_vm,
            brana_sock=args.brana_sock,
        )

    hlidka_res = spust_hlidku(
        dry_run=bool(args.dry_run),
        stream=args.stream,
        topic=args.topic,
        dnes=ref_date,
        postgres_vm=args.postgres_vm,
        brana_sock=args.brana_sock,
        creds_file=args.creds_file,
    )

    out: dict[str, Any] = dict(hlidka_res)
    if paperless_res is not None:
        out["paperless_sync"] = paperless_res
        if paperless_res.get("status") != "ok":
            out["status"] = "partial"

    if args.json or True:
        print(json.dumps(out, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as exc:  # noqa: BLE001
        print(
            json.dumps({"status": "error", "error": f"{type(exc).__name__}: {exc}"}, ensure_ascii=False),
            file=sys.stderr,
        )
        sys.exit(1)
