#!/usr/bin/env python3
"""Compliance Bridge pro Elektro Akademii Polarita (krok A-05).

Čistý Python 3 (pouze standardní knihovna), běží na hostiteli `polarita-hq`
mimo jazykové modely. Propojuje Moodle, Typst v `reditelstvi-test`,
Paperclip `Decisions` (`public.brana_submit_decision`), Lhůtník `/zkousky`
v `db_erp_lhutnik`, 360° Stream + `Cmd+K` index v `metadata-schema-kernel`
a hlídku expirací do Zulipu `#14-elektro-a-zakazky`.
"""

from __future__ import annotations

import argparse
import base64
from collections.abc import Mapping, Sequence
from datetime import date, datetime, timezone
import hashlib
import html as html_lib
import http.client
import json
import os
from pathlib import Path
import re
import socket
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request
import unicodedata
import uuid
from zoneinfo import ZoneInfo
from typing import Any

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import akademie_doklady  # noqa: E402
import polarita_pg_client  # noqa: E402
import polarita_terminy_sluzba  # noqa: E402

PRAGUE_TZ = ZoneInfo("Europe/Prague")
DEFAULT_CREDS_PATH = Path("/etc/polarita/agent-brana/brana-creds")
DEFAULT_BRANA_SOCK = Path(os.environ.get("POLARITA_BRANA_SOCK", "/run/pol-agent-brana/brana.sock"))
DEFAULT_METADATA_SOCK = Path(os.environ.get("POLARITA_METADATA_SOCK", "/srv/polarita/infra/metadata-test/api.sock"))
DEFAULT_COMPANY_ID = os.environ.get("POLARITA_COMPANY_ID", "13f88077-751a-43e1-9b84-3f49b02242a3")
DEFAULT_OUTPUT_ROOT = Path(os.environ.get("POLARITA_AKADEMIE_OUTPUT_DIR", "/var/lib/polarita-akademie/doklady"))
DEFAULT_POSTGRES_VM = os.environ.get("POLARITA_POSTGRES_VM", "postgres-test")
DEFAULT_ATTEMPTS_SCHEMA = os.environ.get("POLARITA_ATTEMPTS_SCHEMA", "polarita_vlna34")
DEFAULT_MOODLE_CONTAINER = os.environ.get("POLARITA_MOODLE_CONTAINER", "akademie-test")
DEFAULT_MOODLE_PROTOCOL_HELPER = os.environ.get(
    "POLARITA_MOODLE_PROTOCOL_HELPER",
    "/etc/polarita-akademie/polarita-zapis-protokol.php",
)
DEFAULT_TYPST_VM = os.environ.get("POLARITA_TYPST_VM", "reditelstvi-test")
DEFAULT_TYPST_BIN = os.environ.get("POLARITA_REMOTE_TYPST_BIN", "/usr/local/bin/polarita-typst")
ZULIP_BASE_URL = "http://127.0.0.1:18465/api/v1"
ZULIP_STREAM = "14-elektro-a-zakazky"
ZULIP_TOPIC = "akademie-lhutnik"
BRIDGE_AGENT_PID = "3404"
BRIDGE_OFFICE = "14"
PASSING_SCORE_PCT = 80.0

COURSE_CONFIG: dict[str, dict[str, Any]] = {
    "AKAD-POUCENA": {
        "druh": "pouceni",
        "kurz": "Školení osob poučených v elektrotechnice",
        "requires_in_person_exam": False,
    },
    "AKAD-E2A-ELEKTRO": {
        "druh": "elektrotechnik",
        "kurz": "Elektrotechnik (E2A) — online příprava + prezenční komisionální přezkoušení",
        "requires_in_person_exam": True,
    },
    "AKAD-E2A-VEDOUCI": {
        "druh": "vedouci",
        "kurz": "Vedoucí elektrotechnik (E2A) — online příprava + prezenční komisionální přezkoušení",
        "requires_in_person_exam": True,
    },
}

DEFAULT_PREDS = "Václav Šercl (1001)"
DEFAULT_CLEN_1 = "Martin Pokorný (3404)"
DEFAULT_CLEN_2 = "Lukáš Král (3403)"
DEFAULT_SKOLITEL = "Martin Pokorný (3404)"

DEFAULT_USTNI_OKRUHY: list[str] = [
    "Právní předpisy a organizace bezpečné práce na elektrických zařízeních",
    "Ochrana před úrazem elektrickým proudem a zajištění pracoviště",
    "Technická opatření, měření a poskytování první pomoci při úrazu elektřinou",
]

SPIS_RE = re.compile(r"^POL-[0-9]{4}-[0-9]{5}$")
CERT_NO_RE = re.compile(r"^[A-Z0-9][A-Z0-9._-]{2,63}$")
PARTICIPANT_CODE_RE = re.compile(r"^[A-Za-z0-9._:/-]{2,64}$")

REMINDER_HORIZONS: tuple[tuple[str, str, str], ...] = (
    ("T+1", "pripominka_exp_at", "expirovano"),
    ("T-7", "pripominka_7_at", "t7"),
    ("T-30", "pripominka_30_at", "t30"),
    ("T-90", "pripominka_90_at", "t90"),
)
ALLOWED_REMINDER_COLUMNS = frozenset(col for _, col, _ in REMINDER_HORIZONS)


def prague_today() -> date:
    return datetime.now(PRAGUE_TZ).date()


def _parse_date(value: date | datetime | str | None, field_name: str = "date") -> date:
    if value is None:
        return prague_today()
    return akademie_doklady.parse_iso_date(value, field_name)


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


def _sql_literal(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def pg_query_scalar(
    host: str,
    port: int,
    db: str,
    user: str,
    password: str,
    sql: str,
    timeout: float = 10.0,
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


class _UnixHTTPConnection(http.client.HTTPConnection):
    def __init__(self, sock_path: str, timeout: float = 15.0) -> None:
        super().__init__("localhost", timeout=timeout)
        self._sock_path = sock_path

    def connect(self) -> None:
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.settimeout(self.timeout)
        s.connect(self._sock_path)
        self.sock = s


def unix_http_json(
    sock_path: Path | str,
    path: str,
    method: str = "GET",
    body: dict[str, Any] | None = None,
    timeout: float = 15.0,
) -> tuple[int, Any]:
    conn = _UnixHTTPConnection(str(sock_path), timeout=timeout)
    hdrs = {"Accept": "application/json", "Host": "localhost"}
    raw_body = None
    if body is not None:
        raw_body = json.dumps(body, ensure_ascii=False).encode("utf-8")
        hdrs["Content-Type"] = "application/json"
    try:
        conn.request(method, path, body=raw_body, headers=hdrs)
        resp = conn.getresponse()
        text = resp.read().decode("utf-8", errors="replace")
        parsed = json.loads(text) if text.strip() else {}
        return resp.status, parsed
    finally:
        conn.close()


def call_brana(
    app: str,
    action: str,
    args: dict[str, Any] | None = None,
    *,
    agent_id: str = BRIDGE_AGENT_PID,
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
    for pid in (BRIDGE_AGENT_PID, "3701", "3705", "3101"):
        bot = bots.get(pid)
        if isinstance(bot, Mapping) and bot.get("email") and bot.get("api_key"):
            return pid, {"email": str(bot["email"]), "api_key": str(bot["api_key"])}
    raise RuntimeError("V zulip_bots chybí bot 3404, 3701, 3705 i 3101.")


def send_zulip_direct(
    creds: Mapping[str, Any],
    content: str,
    *,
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
        {"type": "stream", "to": stream, "topic": topic, "content": content[:4000]}
    ).encode("utf-8")
    req = urllib.request.Request(f"{ZULIP_BASE_URL}/messages", data=form_bytes, headers=headers, method="POST")
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        text = resp.read().decode("utf-8", errors="replace")
        parsed = json.loads(text) if text.strip() else {}
    return {"transport": "brana-creds", "bot_pid": bot_pid, "stream": stream, "topic": topic, "response": parsed}


def send_zulip_summary(
    content: str,
    *,
    brana_sock: Path | str = DEFAULT_BRANA_SOCK,
    creds_file: str | None = None,
    stream: str = ZULIP_STREAM,
    topic: str = ZULIP_TOPIC,
) -> dict[str, Any]:
    sock_p = Path(brana_sock)
    if sock_p.exists():
        try:
            res = call_brana(
                "zulip",
                "send_message",
                {"stream": stream, "topic": topic, "content": content[:4000]},
                agent_id=BRIDGE_AGENT_PID,
                sock_path=sock_p,
            )
            return {"transport": "brana.sock", "bot_pid": BRIDGE_AGENT_PID, "stream": stream, "topic": topic, "response": res}
        except Exception:
            creds = load_credentials(resolve_creds_path(creds_file))
            return send_zulip_direct(creds, content, stream=stream, topic=topic)
    creds = load_credentials(resolve_creds_path(creds_file))
    return send_zulip_direct(creds, content, stream=stream, topic=topic)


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


def fetch_lhutnik_overview(vm: str = DEFAULT_POSTGRES_VM) -> list[dict[str, Any]]:
    sql = (
        "SELECT coalesce(json_agg(row_to_json(t)), '[]'::json)::text FROM ("
        "  SELECT protokol, rozhodnuti, spis, druh, ucastnik_kod, cislo_osvedceni, "
        "         overeni_kod, kurz_kod, skore_pct, stav, provedeno, platnost_do, "
        "         zbyva_dnu, semafor, pripominka_90_at, pripominka_30_at, "
        "         pripominka_7_at, pripominka_exp_at "
        "  FROM polarita_test_lhutnik.prehled_zkousek "
        "  ORDER BY platnost_do ASC, spis ASC"
        ") t;"
    )
    raw = run_psql_in_postgres(sql, db="db_erp_lhutnik", vm=vm)
    if not raw:
        return []
    parsed = json.loads(raw)
    return parsed if isinstance(parsed, list) else []


def _horizon_for_days(days_left: int) -> tuple[str, str, str] | None:
    if days_left < 0:
        return ("T+1", "pripominka_exp_at", "expirovano")
    if days_left <= 7:
        return ("T-7", "pripominka_7_at", "t7")
    if days_left <= 30:
        return ("T-30", "pripominka_30_at", "t30")
    if days_left <= 90:
        return ("T-90", "pripominka_90_at", "t90")
    return None


def evaluate_reminders(
    rows: Sequence[Mapping[str, Any]],
    today: date | datetime | str | None = None,
) -> dict[str, Any]:
    """Deterministicky vyhodnotí připomínky expirace T-90, T-30, T-7 a T+1 bez PII."""
    ref_date = _parse_date(today, "today")
    reminders: list[dict[str, Any]] = []
    counts: dict[str, int] = {"T-90": 0, "T-30": 0, "T-7": 0, "T+1": 0}

    for row in rows:
        if not isinstance(row, Mapping):
            continue
        stav = str(row.get("stav") or "platne").strip().lower()
        if stav == "zneplatneno":
            continue

        platnost_raw = row.get("platnost_do")
        if platnost_raw not in (None, ""):
            expiry_date = akademie_doklady.parse_iso_date(platnost_raw, "platnost_do")
            days_left = (expiry_date - ref_date).days
            platnost_iso = expiry_date.isoformat()
        elif row.get("zbyva_dnu") is not None:
            days_left = int(row["zbyva_dnu"])
            platnost_iso = None
        else:
            continue

        horizon_info = _horizon_for_days(days_left)
        if horizon_info is None:
            continue
        horizont, col_name, semafor = horizon_info

        already_sent = row.get(col_name)
        if already_sent not in (None, ""):
            continue

        counts[horizont] += 1
        reminders.append(
            {
                "protokol": str(row.get("protokol") or ""),
                "spis": str(row.get("spis") or ""),
                "druh": str(row.get("druh") or ""),
                "ucastnik_kod": str(row.get("ucastnik_kod") or ""),
                "cislo_osvedceni": row.get("cislo_osvedceni"),
                "overeni_kod": row.get("overeni_kod"),
                "kurz_kod": str(row.get("kurz_kod") or ""),
                "stav": stav,
                "platnost_do": platnost_iso,
                "zbyva_dnu": days_left,
                "horizont": horizont,
                "semafor": semafor,
                "timestamp_col": col_name,
            }
        )

    horizon_order = {"T+1": 0, "T-7": 1, "T-30": 2, "T-90": 3}
    reminders.sort(key=lambda r: (horizon_order.get(r["horizont"], 9), r["zbyva_dnu"], r["spis"]))

    return {
        "today": ref_date.isoformat(),
        "checked_rows": len(rows),
        "reminders_count": len(reminders),
        "counts_by_horizon": counts,
        "reminders": reminders,
    }


def format_reminders_zulip(eval_result: Mapping[str, Any]) -> str:
    reminders = eval_result.get("reminders") or []
    counts = eval_result.get("counts_by_horizon") or {}
    lines = [
        f"**[AKADEMIE LHŮTNÍK]** Připomínky expirace k `{eval_result['today']}` "
        f"(celkem {len(reminders)}: T+1={counts.get('T+1', 0)}, T-7={counts.get('T-7', 0)}, "
        f"T-30={counts.get('T-30', 0)}, T-90={counts.get('T-90', 0)}):"
    ]
    for item in reminders[:30]:
        doc_no = item.get("cislo_osvedceni") or item.get("overeni_kod") or "bez čísla"
        code_part = f", kód `{item['overeni_kod']}`" if item.get("overeni_kod") else ""
        part_code = item.get("ucastnik_kod") or "-"
        lines.append(
            f"- **[{item['horizont']}]** spis `{item['spis']}` · `{doc_no}` ({item['druh']}, "
            f"účastník `{part_code}`{code_part}) — platnost do `{item['platnost_do']}` "
            f"(`{item['zbyva_dnu']} d`)"
        )
    if len(reminders) > 30:
        lines.append(f"- … a dalších {len(reminders) - 30} záznamů v `/zkousky`.")
    return "\n".join(lines)


def mark_reminders_sent_in_db(reminders: Sequence[Mapping[str, Any]], vm: str = DEFAULT_POSTGRES_VM) -> int:
    by_col: dict[str, list[str]] = {}
    for item in reminders:
        col = str(item.get("timestamp_col") or "")
        if col not in ALLOWED_REMINDER_COLUMNS:
            raise ValueError(f"Nepovolený sloupec připomínky: {col!r}")
        spis = str(item.get("spis") or "").strip()
        protokol = str(item.get("protokol") or "").strip()
        key = protokol or spis
        if key:
            by_col.setdefault(col, []).append(key)

    if not by_col:
        return 0

    statements: list[str] = ["BEGIN;"]
    for col, keys in by_col.items():
        # Bezpečné předání přes base64 JSON tabulku, názvy sloupců jsou ověřeny whitelistovou množinou.
        is_uuid_list = all(bool(re.fullmatch(r"[0-9a-fA-F-]{36}", k)) for k in keys)
        encoded = base64.b64encode(json.dumps(keys, ensure_ascii=False).encode("utf-8")).decode("ascii")
        if is_uuid_list:
            statements.append(
                f"UPDATE polarita_test_lhutnik.zkousky "
                f"SET {col} = coalesce({col}, now()) "
                f"WHERE protokol IN ("
                f"  SELECT jsonb_array_elements_text(convert_from(decode('{encoded}', 'base64'), 'UTF8')::jsonb)::uuid"
                f");"
            )
        else:
            statements.append(
                f"UPDATE polarita_test_lhutnik.zkousky "
                f"SET {col} = coalesce({col}, now()) "
                f"WHERE spis IN ("
                f"  SELECT jsonb_array_elements_text(convert_from(decode('{encoded}', 'base64'), 'UTF8')::jsonb)"
                f");"
            )
    statements.append("COMMIT;")
    run_psql_in_postgres("\n".join(statements) + "\n", db="db_erp_lhutnik", vm=vm)
    return sum(len(v) for v in by_col.values())


def handle_check_reminders(args: argparse.Namespace) -> dict[str, Any]:
    if args.input_json:
        raw = json.loads(Path(args.input_json).read_text(encoding="utf-8"))
        if isinstance(raw, dict) and isinstance(raw.get("rows"), list):
            rows = raw["rows"]
        elif isinstance(raw, list):
            rows = raw
        else:
            raise ValueError("Soubor --input-json musí obsahovat JSON pole řádků nebo objekt s klíčem 'rows'.")
        source = "input-json"
    else:
        rows = fetch_lhutnik_overview(vm=args.postgres_vm)
        source = "postgres"

    eval_res = evaluate_reminders(rows, today=args.today)
    reminders = eval_res["reminders"]
    message_preview = format_reminders_zulip(eval_res) if reminders else ""

    zulip_res: dict[str, Any] | None = None
    marked_in_db = 0
    if not args.dry_run and reminders:
        zulip_res = send_zulip_summary(
            message_preview,
            brana_sock=args.brana_sock,
            creds_file=args.creds_file,
        )
        if not args.input_json:
            marked_in_db = mark_reminders_sent_in_db(reminders, vm=args.postgres_vm)

    return {
        "command": "check-reminders",
        "status": "ok",
        "dry_run": bool(args.dry_run),
        "source": source,
        "today": eval_res["today"],
        "checked_rows": eval_res["checked_rows"],
        "reminders_count": eval_res["reminders_count"],
        "would_send_count": eval_res["reminders_count"],
        "counts_by_horizon": eval_res["counts_by_horizon"],
        "reminders": reminders,
        "zulip_sent": zulip_res is not None,
        "zulip_result": zulip_res,
        "zulip_message_preview": message_preview,
        "marked_in_db_count": marked_in_db,
    }


def render_typst_in_reditelstvi(
    template_name: str,
    context: Mapping[str, Any],
    output_pdf: Path,
    *,
    vm: str = DEFAULT_TYPST_VM,
    remote_typst_bin: str = DEFAULT_TYPST_BIN,
) -> tuple[Path, str]:
    template_path = akademie_doklady.resolve_template_path(template_name)
    template_bytes = template_path.read_bytes()
    json_payload = json.dumps(context, ensure_ascii=False, sort_keys=True)

    cmd = [
        "incus",
        "exec",
        "-T",
        "--user",
        "65534",
        "--group",
        "65534",
        vm,
        "--",
        remote_typst_bin,
        "compile",
        "--ignore-system-fonts",
        "--creation-timestamp",
        "0",
        "--input",
        f"data={json_payload}",
        "-",
        "-",
    ]
    done = subprocess.run(cmd, input=template_bytes, capture_output=True, timeout=120)
    if done.returncode != 0:
        detail = done.stderr.decode("utf-8", errors="replace").strip()
        raise RuntimeError(f"Sazba polarita-typst v {vm} selhala ({template_path.name}): {detail}")
    pdf_bytes = done.stdout
    if not pdf_bytes.startswith(b"%PDF-") or b"%%EOF" not in pdf_bytes[-2048:]:
        raise RuntimeError(f"Neplatný PDF výstup z {vm} pro {template_path.name}.")

    out_path = output_pdf.resolve()
    out_path.parent.mkdir(parents=True, exist_ok=True)
    atomic_tmp = out_path.parent / f".{out_path.name}.{os.getpid()}.tmp"
    try:
        atomic_tmp.write_bytes(pdf_bytes)
        os.replace(atomic_tmp, out_path)
    finally:
        atomic_tmp.unlink(missing_ok=True)

    digest = hashlib.sha256(pdf_bytes).hexdigest()
    return out_path, digest


def submit_certificate_decision(
    creds: Mapping[str, Any],
    *,
    course: str,
    druh: str,
    spis: str,
    cislo_osvedceni: str,
    overeni_kod: str,
    overeni_url: str,
    ucastnik_kod: str,
    provedeno: str,
    platnost_do: str,
    skore_pct: float | int,
    sha256_map: Mapping[str, str],
) -> str:
    host = creds.get("pg_ro_host")
    pw = creds.get("pg_ro_password")
    if not host or not pw:
        raise RuntimeError("Chybí konfigurace PG připojení (pg_ro_host / pg_ro_password) pro Decisions.")

    agents_by_uuid = creds.get("agents_by_uuid") or {}
    uuids_by_pid = {str(pid): str(uid) for uid, pid in agents_by_uuid.items()}
    agent_uuid = uuids_by_pid.get(BRIDGE_AGENT_PID)
    port = int(creds.get("pg_ro_port", 5432))
    db = str(creds.get("pg_ro_db", "db_paperclip"))
    user = str(creds.get("pg_ro_user", "brana_ro"))
    company_id = str(creds.get("company_id") or DEFAULT_COMPANY_ID)

    if not agent_uuid:
        agent_uuid = pg_query_scalar(
            host=str(host),
            port=port,
            db=db,
            user=user,
            password=str(pw),
            sql=f"SELECT id::text FROM agents WHERE metadata->>'polaritaId' = {_sql_literal(BRIDGE_AGENT_PID)} LIMIT 1;",
            timeout=10.0,
            ca_file=creds.get("pg_ro_ca_file"),
            server_hostname=creds.get("pg_ro_server_hostname"),
        )
    if not agent_uuid:
        raise RuntimeError(f"Chybí UUID agenta {BRIDGE_AGENT_PID} pro založení Decisions.")

    title = f"Akademie {spis} · Kvalifikace {cislo_osvedceni} ({ucastnik_kod}) — čeká QES podpis 1001"
    summary = (
        f"Úspěšné absolvování kurzu {course} ({druh}, skóre {skore_pct} %, platnost do {platnost_do}, "
        f"ověřovací kód {overeni_kod}) účastníkem {ucastnik_kod} pod spisem {spis}. "
        f"Vyžaduje QES podpis jednatele 1001 před finálním vydáním osvědčení."
    )
    proposal = {
        "action": "request_board_approval",
        "target": "akademie_osvedceni",
        "requires_qes": True,
        "qes_signer_pid": "1001",
        "course": course,
        "druh": druh,
        "spis": spis,
        "cislo_osvedceni": cislo_osvedceni,
        "overeni_kod": overeni_kod,
        "overeni_url": overeni_url,
        "ucastnik_kod": ucastnik_kod,
        "provedeno": provedeno,
        "platnost_do": platnost_do,
        "skore_pct": skore_pct,
        "pdf_sha256": dict(sha256_map),
    }
    payload = {
        "title": title[:220],
        "summary": summary[:2000],
        "source": "polarita-akademie-bridge",
        "requestedByPid": BRIDGE_AGENT_PID,
        "requestedByOffice": BRIDGE_OFFICE,
        "mutationConfirm": True,
        "proposal": proposal,
    }
    payload_json = json.dumps(payload, ensure_ascii=False)
    sql = (
        "SELECT public.brana_submit_decision("
        f"{_sql_literal(company_id)}::uuid, "
        f"{_sql_literal(agent_uuid.strip())}::uuid, "
        f"{_sql_literal(payload_json)}::jsonb"
        ")::text;"
    )
    approval_id = pg_query_scalar(
        host=str(host),
        port=port,
        db=db,
        user=user,
        password=str(pw),
        sql=sql,
        timeout=10.0,
        ca_file=creds.get("pg_ro_ca_file"),
        server_hostname=creds.get("pg_ro_server_hostname"),
    )
    if not approval_id or not approval_id.strip():
        raise RuntimeError("Funkce public.brana_submit_decision nevrátila ID žádosti.")
    return approval_id.strip()


def record_in_lhutnik_db(
    *,
    spis: str,
    druh: str,
    ucastnik_kod: str,
    cislo_osvedceni: str,
    overeni_kod: str,
    kurz_kod: str,
    skore_pct: float | int,
    stav: str,
    provedeno: str,
    platnost_do: str,
    approval_id: str | None = None,
    vm: str = DEFAULT_POSTGRES_VM,
) -> dict[str, Any]:
    protokol_uuid = str(uuid.uuid5(uuid.NAMESPACE_URL, f"polarita:akademie:protokol:{spis}:{cislo_osvedceni}:{provedeno}"))
    if approval_id:
        rozhodnuti_uuid = str(uuid.UUID(approval_id))
    else:
        rozhodnuti_uuid = str(uuid.uuid5(uuid.NAMESPACE_URL, f"polarita:akademie:rozhodnuti:{spis}:{cislo_osvedceni}:{provedeno}"))

    row_payload = {
        "protokol": protokol_uuid,
        "rozhodnuti": rozhodnuti_uuid,
        "spis": spis,
        "druh": druh,
        "ucastnik_kod": ucastnik_kod,
        "cislo_osvedceni": cislo_osvedceni,
        "overeni_kod": overeni_kod,
        "kurz_kod": kurz_kod,
        "skore_pct": float(skore_pct),
        "stav": stav,
        "provedeno": provedeno,
        "platnost_do": platnost_do,
    }
    encoded = base64.b64encode(json.dumps(row_payload, ensure_ascii=False).encode("utf-8")).decode("ascii")
    sql = (
        "BEGIN;\n"
        f"CREATE TEMP TABLE vstup ON COMMIT DROP AS "
        f"SELECT convert_from(decode('{encoded}', 'base64'), 'UTF8')::jsonb AS j;\n"
        "INSERT INTO polarita_test_lhutnik.zkousky ("
        "    protokol, rozhodnuti, spis, druh, ucastnik_kod, cislo_osvedceni, "
        "    overeni_kod, kurz_kod, skore_pct, stav, provedeno, platnost_do"
        ") SELECT "
        "    (j->>'protokol')::uuid, (j->>'rozhodnuti')::uuid, j->>'spis', j->>'druh', "
        "    j->>'ucastnik_kod', j->>'cislo_osvedceni', j->>'overeni_kod', j->>'kurz_kod', "
        "    (j->>'skore_pct')::numeric(5,2), j->>'stav', (j->>'provedeno')::date, (j->>'platnost_do')::date "
        "FROM vstup "
        "ON CONFLICT (spis) DO UPDATE SET "
        "    rozhodnuti = EXCLUDED.rozhodnuti, "
        "    druh = EXCLUDED.druh, "
        "    ucastnik_kod = EXCLUDED.ucastnik_kod, "
        "    cislo_osvedceni = EXCLUDED.cislo_osvedceni, "
        "    overeni_kod = EXCLUDED.overeni_kod, "
        "    kurz_kod = EXCLUDED.kurz_kod, "
        "    skore_pct = EXCLUDED.skore_pct, "
        "    stav = EXCLUDED.stav, "
        "    provedeno = EXCLUDED.provedeno, "
        "    platnost_do = EXCLUDED.platnost_do;\n"
        "SELECT json_build_object('protokol', z.protokol, 'spis', z.spis, 'stav', z.stav, "
        "'overeni_kod', z.overeni_kod, 'platnost_do', z.platnost_do)::text "
        "FROM polarita_test_lhutnik.zkousky z, vstup WHERE z.spis = j->>'spis';\n"
        "COMMIT;\n"
    )
    out = run_psql_in_postgres(sql, db="db_erp_lhutnik", vm=vm)
    return json.loads(out) if out else {}


def record_stream_and_refresh_index(
    *,
    metadata_sock: Path | str,
    spis: str,
    course: str,
    druh: str,
    cislo_osvedceni: str,
    overeni_kod: str,
    overeni_url: str,
    ucastnik_kod: str,
    provedeno: str,
    platnost_do: str,
    skore_pct: float | int,
    stav: str,
    approval_id: str | None,
    sha256_map: Mapping[str, str],
) -> tuple[Any, Any]:
    stream_body = {
        "zdroj": "lhutnik",
        "titulek": f"Akademie {cislo_osvedceni} ({druh}) · kód {overeni_kod}",
        "popis": (
            f"Účastník {ucastnik_kod}, kurz {course}, skóre {skore_pct} %, "
            f"platnost do {platnost_do}, stav: {stav}."
            + (f" Decisions ID: {approval_id}." if approval_id else "")
        ),
        "autor": "polarita-akademie-bridge",
        "odkaz_url": overeni_url,
        "externi_id": f"akademie:{spis}:{overeni_kod}",
        "meta": {
            "course": course,
            "druh": druh,
            "cislo_osvedceni": cislo_osvedceni,
            "overeni_kod": overeni_kod,
            "ucastnik_kod": ucastnik_kod,
            "provedeno": provedeno,
            "platnost_do": platnost_do,
            "skore_pct": skore_pct,
            "stav": stav,
            "approval_id": approval_id,
            "pdf_sha256": dict(sha256_map),
        },
    }
    st_code, st_resp = unix_http_json(
        metadata_sock,
        f"/api/spisy/{urllib.parse.quote(spis, safe='')}/stream",
        method="POST",
        body=stream_body,
        timeout=15.0,
    )
    if st_code >= 400:
        raise RuntimeError(f"Zápis do 360° Streamu ({spis}) selhal s HTTP {st_code}: {st_resp}")

    idx_code, idx_resp = unix_http_json(
        metadata_sock,
        "/api/hledat/obnovit",
        method="POST",
        body={},
        timeout=30.0,
    )
    if idx_code >= 400:
        raise RuntimeError(f"Obnova Cmd+K indexu selhala s HTTP {idx_code}: {idx_resp}")
    return st_resp, idx_resp


def _strip_diacritics_lower(text: str) -> str:
    decomposed = unicodedata.normalize("NFKD", text)
    return "".join(ch for ch in decomposed if not unicodedata.combining(ch)).casefold()


def _normalize_optional_text(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def _parse_optional_bool_flag(value: Any, field_name: str) -> bool | None:
    if value is None:
        return None
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        norm = value.strip().upper()
        if not norm:
            return None
        if norm in {"ANO", "YES", "TRUE", "1"}:
            return True
        if norm in {"NE", "NO", "FALSE", "0"}:
            return False
    raise ValueError(f"Neplatná hodnota předpokladu '{field_name}': {value!r} (očekáváno ANO/NE nebo bool).")


def _normalize_verdict(value: Any) -> str | None:
    raw = _normalize_optional_text(value)
    if raw is None:
        return None
    folded = _strip_diacritics_lower(raw)
    if folded == "prospel":
        return "PROSPĚL"
    if folded == "neprospel":
        return "NEPROSPĚL"
    raise ValueError(f"Neplatný celkový výrok '{raw}'. Povoleno: PROSPĚL, NEPROSPĚL.")


_ORAL_NEGATIVE_RE = re.compile(
    r"\b(?:neprospel\w*|nevyhovel\w*|nesplnil\w*|nezpusobil\w*|nedostatecn\w*|nedokonc\w*|fail\w*|ne)\b"
)
_ORAL_POSITIVE_RE = re.compile(r"\b(?:prospel\w*|vyhovel\w*|splnil\w*|pass\w*)\b")


def _classify_oral_result(ustni_vysledek: str | None, ustni_hodnoceni: str | None) -> str:
    vysledek = _normalize_optional_text(ustni_vysledek)
    hodnoceni = _normalize_optional_text(ustni_hodnoceni)
    if vysledek is None and hodnoceni is None:
        return "incomplete"
    for text in (vysledek, hodnoceni):
        if text is not None and _ORAL_NEGATIVE_RE.search(_strip_diacritics_lower(text)):
            return "failed"
    primary = vysledek if vysledek is not None else hodnoceni
    assert primary is not None
    if _ORAL_POSITIVE_RE.search(_strip_diacritics_lower(primary)):
        return "passed"
    return "incomplete"


def _is_authorized_examiner(examiner: str, authorized_people: Sequence[str]) -> bool:
    examiner_norm = akademie_doklady._normalize_person_identity(examiner)
    allowed = {
        akademie_doklady._normalize_person_identity(person)
        for person in authorized_people
        if person and person.strip()
    }
    return bool(examiner_norm) and examiner_norm in allowed


_ATTEMPTS_SCHEMA_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,62}$")


def _validate_attempts_schema(schema: str) -> str:
    clean = str(schema or "").strip() or DEFAULT_ATTEMPTS_SCHEMA
    if not _ATTEMPTS_SCHEMA_RE.fullmatch(clean):
        raise ValueError(f"Neplatný název schématu pro historii pokusů: {schema!r}")
    return clean


def load_authoritative_failed_attempts(
    *,
    course_code: str,
    ucastnik_kod: str = "",
    participant_email: str = "",
    vm: str = DEFAULT_POSTGRES_VM,
    schema: str = DEFAULT_ATTEMPTS_SCHEMA,
    terminy_backend: Any | None = None,
    attempts_store_path: str | Path | None = None,
) -> list[dict[str, Any]]:
    """Načte autoritativní historii neúspěšných pokusů studenta VÝHRADNĚ přes jednoznačné ID (fail-closed).

    Páruje výhradně přes `participant_email` a/nebo `ucastnik_kod` (a jejich 1:1 vazbu ve `skoleni_waitlist`);
    NIKDY nepáruje podle samotného jména, aby nebyl blokován cizí jmenovec.
    """
    norm_cc = str(course_code or "").strip().upper()
    norm_email = str(participant_email or "").strip().lower()
    clean_ucastnik = str(ucastnik_kod or "").strip()
    norm_ucastnik = clean_ucastnik.lower()
    if norm_email.startswith("ucastnik:"):
        if not norm_ucastnik:
            norm_ucastnik = norm_email.split(":", 1)[1].strip().lower()
            clean_ucastnik = norm_ucastnik
        norm_email = ""

    if terminy_backend is not None:
        try:
            rows = terminy_backend.list_failed_exam_attempts(
                participant_email=norm_email,
                ucastnik_kod=clean_ucastnik,
                course_code=norm_cc,
            )
        except Exception as exc:  # noqa: BLE001
            raise RuntimeError(
                f"Nedostupná autoritativní historie pokusů v termínové službě — vydání dokladu zablokováno (fail-closed): {exc}"
            ) from exc
        if not isinstance(rows, list):
            raise RuntimeError(
                "Autoritativní historie pokusů vrátila neplatný typ odpovědi — vydání dokladu zablokováno (fail-closed)."
            )
        return [dict(r) for r in rows if isinstance(r, Mapping)]

    if attempts_store_path is not None:
        store_path = Path(attempts_store_path)
        if store_path.exists() and store_path.is_dir():
            raise RuntimeError(
                f"Úložiště historie pokusů '{store_path}' je adresář místo JSON souboru (fail-closed)."
            )
        if not store_path.parent.exists():
            raise RuntimeError(
                f"Nadřazený adresář úložiště historie pokusů '{store_path.parent}' neexistuje (fail-closed)."
            )
        if not store_path.exists():
            return []
        try:
            raw = json.loads(store_path.read_text(encoding="utf-8"))
        except Exception as exc:  # noqa: BLE001
            raise RuntimeError(
                f"Nelze načíst registr neúspěšných pokusů '{store_path}' — vydání dokladu zablokováno (fail-closed): {exc}"
            ) from exc
        records = raw.get("attempts") if isinstance(raw, Mapping) else raw
        if not isinstance(records, list):
            raise RuntimeError(
                f"Neplatná struktura registru neúspěšných pokusů '{store_path}' (fail-closed)."
            )
        # Jednoznačné křížové doplnění ucastnik_kod <-> participant_email v lokálním registru (NIKDY podle jména).
        if not norm_email and norm_ucastnik:
            linked_emails = {
                str(e.get("participant_email") or "").strip().lower()
                for e in records
                if isinstance(e, Mapping)
                and str(e.get("ucastnik_kod") or "").strip().lower() == norm_ucastnik
                and str(e.get("participant_email") or "").strip()
                and not str(e.get("participant_email") or "").strip().lower().startswith("ucastnik:")
            }
            if len(linked_emails) == 1:
                norm_email = next(iter(linked_emails))
        if not norm_ucastnik and norm_email:
            linked_codes = {
                str(e.get("ucastnik_kod") or "").strip().lower()
                for e in records
                if isinstance(e, Mapping)
                and str(e.get("participant_email") or "").strip().lower() == norm_email
                and str(e.get("ucastnik_kod") or "").strip()
            }
            if len(linked_codes) == 1:
                norm_ucastnik = next(iter(linked_codes))
        candidate_emails: set[str] = set()
        if norm_email:
            candidate_emails.add(norm_email)
        if norm_ucastnik:
            candidate_emails.add(f"ucastnik:{norm_ucastnik}")
        matched: list[dict[str, Any]] = []
        for entry in records:
            if not isinstance(entry, Mapping):
                continue
            e_cc = str(entry.get("course_code") or "").strip().upper()
            if norm_cc and e_cc and e_cc != norm_cc:
                continue
            e_email = str(entry.get("participant_email") or "").strip().lower()
            e_uc = str(entry.get("ucastnik_kod") or "").strip().lower()
            if (
                (candidate_emails and e_email in candidate_emails)
                or (norm_ucastnik and e_uc == norm_ucastnik)
            ):
                matched.append(dict(entry))
        matched.sort(key=lambda r: str(r.get("failed_exam_date") or ""))
        return matched

    sch = _validate_attempts_schema(schema)
    if not norm_email and not norm_ucastnik:
        return []

    email_lit = _sql_literal(norm_email)
    uc_lit = _sql_literal(norm_ucastnik)
    cc_filter = f" AND upper(p.course_code) = {_sql_literal(norm_cc)}" if norm_cc else ""

    sql = (
        f"CREATE SCHEMA IF NOT EXISTS {sch};\n"
        f"CREATE TABLE IF NOT EXISTS {sch}.skoleni_neuspesne_pokusy (\n"
        "  id BIGSERIAL PRIMARY KEY,\n"
        "  participant_email TEXT NOT NULL,\n"
        "  ucastnik_kod TEXT NOT NULL DEFAULT '',\n"
        "  course_code TEXT NOT NULL,\n"
        "  failed_exam_date TEXT NOT NULL,\n"
        "  protocol_no TEXT NOT NULL DEFAULT '',\n"
        "  created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),\n"
        "  UNIQUE (participant_email, course_code, failed_exam_date)\n"
        ");\n"
        f"ALTER TABLE {sch}.skoleni_neuspesne_pokusy ADD COLUMN IF NOT EXISTS ucastnik_kod TEXT NOT NULL DEFAULT '';\n"
        "CREATE TEMP TABLE _polarita_id_emails (email TEXT);\n"
        "CREATE TEMP TABLE _polarita_id_codes (uc TEXT);\n"
        "DO $$\n"
        "DECLARE\n"
        f"  v_email TEXT := {email_lit};\n"
        f"  v_uc TEXT := {uc_lit};\n"
        "  v_cnt INT := 0;\n"
        "  v_found TEXT := '';\n"
        "  v_has_wl BOOLEAN := to_regclass('" + sch + ".skoleni_waitlist') IS NOT NULL;\n"
        "  v_has_wl_uc BOOLEAN := FALSE;\n"
        "BEGIN\n"
        "  IF v_has_wl THEN\n"
        "    SELECT EXISTS (\n"
        "      SELECT 1 FROM information_schema.columns\n"
        f"      WHERE table_schema = {_sql_literal(sch)} AND table_name = 'skoleni_waitlist' AND column_name = 'ucastnik_kod'\n"
        "    ) INTO v_has_wl_uc;\n"
        "  END IF;\n"
        "  IF v_email <> '' THEN\n"
        "    INSERT INTO _polarita_id_emails VALUES (v_email);\n"
        "  END IF;\n"
        "  IF v_uc <> '' THEN\n"
        "    INSERT INTO _polarita_id_codes VALUES (v_uc);\n"
        "    INSERT INTO _polarita_id_emails VALUES ('ucastnik:' || v_uc);\n"
        "  END IF;\n"
        "  IF v_email = '' AND v_uc <> '' THEN\n"
        "    IF v_has_wl_uc THEN\n"
        f"      EXECUTE 'SELECT count(DISTINCT lower(em)), min(lower(em)) FROM ("
        f"        SELECT participant_email AS em FROM {sch}.skoleni_waitlist WHERE lower(ucastnik_kod) = $1 AND participant_email <> '''' AND lower(participant_email) NOT LIKE ''ucastnik:%'' "
        f"        UNION SELECT participant_email AS em FROM {sch}.skoleni_neuspesne_pokusy WHERE lower(ucastnik_kod) = $1 AND participant_email <> '''' AND lower(participant_email) NOT LIKE ''ucastnik:%''"
        f"      ) u' INTO v_cnt, v_found USING v_uc;\n"
        "    ELSE\n"
        f"      SELECT count(DISTINCT lower(participant_email)), min(lower(participant_email)) INTO v_cnt, v_found\n"
        f"      FROM {sch}.skoleni_neuspesne_pokusy\n"
        "      WHERE lower(ucastnik_kod) = v_uc AND participant_email <> '' AND lower(participant_email) NOT LIKE 'ucastnik:%';\n"
        "    END IF;\n"
        "    IF v_cnt = 1 AND coalesce(v_found, '') <> '' THEN\n"
        "      INSERT INTO _polarita_id_emails VALUES (v_found);\n"
        "    END IF;\n"
        "  END IF;\n"
        "  IF v_uc = '' AND v_email <> '' THEN\n"
        "    IF v_has_wl_uc THEN\n"
        f"      EXECUTE 'SELECT count(DISTINCT lower(uc)), min(lower(uc)) FROM ("
        f"        SELECT ucastnik_kod AS uc FROM {sch}.skoleni_waitlist WHERE lower(participant_email) = $1 AND ucastnik_kod <> '''' "
        f"        UNION SELECT ucastnik_kod AS uc FROM {sch}.skoleni_neuspesne_pokusy WHERE lower(participant_email) = $1 AND ucastnik_kod <> ''''"
        f"      ) u' INTO v_cnt, v_found USING v_email;\n"
        "    ELSE\n"
        f"      SELECT count(DISTINCT lower(ucastnik_kod)), min(lower(ucastnik_kod)) INTO v_cnt, v_found\n"
        f"      FROM {sch}.skoleni_neuspesne_pokusy\n"
        "      WHERE lower(participant_email) = v_email AND ucastnik_kod <> '';\n"
        "    END IF;\n"
        "    IF v_cnt = 1 AND coalesce(v_found, '') <> '' THEN\n"
        "      INSERT INTO _polarita_id_codes VALUES (v_found);\n"
        "      INSERT INTO _polarita_id_emails VALUES ('ucastnik:' || v_found);\n"
        "    END IF;\n"
        "  END IF;\n"
        "END;\n"
        "$$;\n"
        "SELECT coalesce(json_agg(row_to_json(t) ORDER BY t.failed_exam_date ASC), '[]'::json)::text FROM (\n"
        "  SELECT p.participant_email, p.ucastnik_kod, p.course_code, p.failed_exam_date, p.protocol_no, p.created_at\n"
        f"  FROM {sch}.skoleni_neuspesne_pokusy p\n"
        "  WHERE (lower(p.participant_email) IN (SELECT email FROM _polarita_id_emails)\n"
        "         OR (p.ucastnik_kod <> '' AND lower(p.ucastnik_kod) IN (SELECT uc FROM _polarita_id_codes)))\n"
        f"  {cc_filter}\n"
        ") t;\n"
    )
    try:
        out = run_psql_in_postgres(sql, db="db_erp_lhutnik", vm=vm)
        json_line = next((ln.strip() for ln in reversed(out.splitlines()) if ln.strip().startswith("[")), "")
        if not json_line:
            raise RuntimeError("PostgreSQL nevrátil platný JSON výstup historie pokusů.")
        parsed = json.loads(json_line)
        if not isinstance(parsed, list):
            raise RuntimeError("Neplatný JSON formát historie pokusů z PostgreSQL.")
        return [dict(r) for r in parsed if isinstance(r, Mapping)]
    except Exception as exc:  # noqa: BLE001
        raise RuntimeError(
            f"Nelze ověřit autoritativní historii neúspěšných pokusů v PostgreSQL ({vm}/{sch}) — vydání dokladu zablokováno (fail-closed): {exc}"
        ) from exc


def record_authoritative_failed_attempt(
    *,
    course_code: str,
    failed_exam_date: str,
    ucastnik_kod: str = "",
    participant_email: str = "",
    protocol_no: str = "",
    failed_term_id: str = "",
    failed_term_code: str = "",
    vm: str = DEFAULT_POSTGRES_VM,
    schema: str = DEFAULT_ATTEMPTS_SCHEMA,
    terminy_backend: Any | None = None,
    attempts_store_path: str | Path | None = None,
) -> dict[str, Any]:
    """Automaticky zapíše neúspěšný pokus s jednoznačnou vazbou ucastnik_kod <-> e-mail a in-place deduplikací."""
    norm_cc = str(course_code or "").strip().upper()
    clean_date = akademie_doklady.parse_iso_date(failed_exam_date, "provedeno").isoformat()
    clean_ucastnik = str(ucastnik_kod or "").strip()
    norm_email = str(participant_email or "").strip().lower()
    if norm_email.startswith("ucastnik:"):
        if not clean_ucastnik:
            clean_ucastnik = norm_email.split(":", 1)[1].strip()
        norm_email = ""
    clean_proto = str(protocol_no or "").strip()
    clean_ftid = str(failed_term_id or "").strip()
    clean_ftcode = str(failed_term_code or "").strip()

    if terminy_backend is not None:
        try:
            kwargs_rec: dict[str, Any] = {
                "participant_email": norm_email,
                "ucastnik_kod": clean_ucastnik,
                "course_code": norm_cc,
                "failed_exam_date": clean_date,
                "protocol_no": clean_proto,
            }
            if clean_ftid:
                kwargs_rec["failed_term_id"] = clean_ftid
            if clean_ftcode:
                kwargs_rec["failed_term_code"] = clean_ftcode
            return dict(terminy_backend.record_failed_exam_attempt(**kwargs_rec))
        except ValueError:
            raise
        except Exception as exc:  # noqa: BLE001
            raise RuntimeError(
                f"Nepodařilo se zapsat neúspěšný pokus do termínové služby (fail-closed): {exc}"
            ) from exc

    if attempts_store_path is not None:
        store_path = Path(attempts_store_path)
        if store_path.exists() and store_path.is_dir():
            raise RuntimeError(f"Úložiště historie pokusů '{store_path}' je adresář (fail-closed).")
        if not store_path.parent.exists():
            raise RuntimeError(f"Nadřazený adresář úložiště '{store_path.parent}' neexistuje (fail-closed).")
        records: list[dict[str, Any]] = []
        if store_path.exists():
            try:
                raw = json.loads(store_path.read_text(encoding="utf-8"))
                loaded = raw.get("attempts") if isinstance(raw, Mapping) else raw
                if not isinstance(loaded, list):
                    raise ValueError("Neplatný JSON formát registru pokusů.")
                records = [dict(r) for r in loaded if isinstance(r, Mapping)]
            except Exception as exc:  # noqa: BLE001
                raise RuntimeError(f"Nelze načíst registr pokusů '{store_path}' před zápisem (fail-closed): {exc}") from exc
        norm_uc = clean_ucastnik.lower()
        emails_for_uc = (
            {
                str(e.get("participant_email") or "").strip().lower()
                for e in records
                if str(e.get("ucastnik_kod") or "").strip().lower() == norm_uc
                and str(e.get("participant_email") or "").strip()
                and not str(e.get("participant_email") or "").strip().lower().startswith("ucastnik:")
            }
            if norm_uc
            else set()
        )
        codes_for_email = (
            {
                str(e.get("ucastnik_kod") or "").strip()
                for e in records
                if str(e.get("participant_email") or "").strip().lower() == norm_email
                and str(e.get("ucastnik_kod") or "").strip()
            }
            if norm_email
            else set()
        )
        if norm_email and norm_uc:
            other_emails = sorted(em for em in emails_for_uc if em != norm_email)
            if other_emails:
                raise ValueError(
                    f"Konflikt identity účastníka: kód '{clean_ucastnik}' je již svázán s e-mailem "
                    f"'{other_emails[0]}', nelze jej přiřadit k jinému e-mailu '{norm_email}'."
                )
            other_codes = sorted(c for c in codes_for_email if c.lower() != norm_uc)
            if other_codes:
                raise ValueError(
                    f"Konflikt identity účastníka: e-mail '{norm_email}' je již svázán s kódem "
                    f"'{other_codes[0]}', nelze jej tiše přepsat na '{clean_ucastnik}'."
                )
        if not norm_email and len(emails_for_uc) == 1:
            norm_email = next(iter(emails_for_uc))
        if not clean_ucastnik and len({c.lower() for c in codes_for_email}) == 1:
            clean_ucastnik = next(iter(codes_for_email))
            norm_uc = clean_ucastnik.lower()
        eff_email = norm_email or (f"ucastnik:{norm_uc}" if norm_uc else "")
        if not eff_email:
            raise ValueError("E-mail účastníka nebo pseudokód účastníka je povinný.")
        rec = {
            "participant_email": eff_email,
            "ucastnik_kod": clean_ucastnik,
            "course_code": norm_cc,
            "failed_exam_date": clean_date,
            "protocol_no": clean_proto,
            "created_at": datetime.now(timezone.utc).isoformat(),
        }
        updated = False
        for existing in records:
            if (
                str(existing.get("course_code") or "").strip().upper() != norm_cc
                or str(existing.get("failed_exam_date") or "").strip() != clean_date
            ):
                continue
            ex_email = str(existing.get("participant_email") or "").strip().lower()
            ex_uc = str(existing.get("ucastnik_kod") or "").strip().lower()
            same_email = ex_email == eff_email or (norm_email and ex_email == norm_email)
            same_uc = bool(norm_uc) and (ex_uc == norm_uc or ex_email == f"ucastnik:{norm_uc}")
            if same_email or same_uc:
                if norm_email and (ex_email.startswith("ucastnik:") or not ex_email):
                    existing["participant_email"] = norm_email
                if clean_ucastnik:
                    existing["ucastnik_kod"] = clean_ucastnik
                if clean_proto:
                    existing["protocol_no"] = clean_proto
                rec = dict(existing)
                updated = True
                break
        if not updated:
            records.append(rec)
        tmp_path = store_path.parent / f".{store_path.name}.{os.getpid()}.tmp"
        try:
            tmp_path.write_text(json.dumps({"attempts": records}, ensure_ascii=False, indent=2), encoding="utf-8")
            os.replace(tmp_path, store_path)
        except Exception as exc:  # noqa: BLE001
            tmp_path.unlink(missing_ok=True)
            raise RuntimeError(f"Nelze zapsat neúspěšný pokus do '{store_path}' (fail-closed): {exc}") from exc
        return rec

    sch = _validate_attempts_schema(schema)
    if not norm_email and not clean_ucastnik:
        raise ValueError("E-mail účastníka nebo pseudokód účastníka je povinný.")
    sql = polarita_terminy_sluzba.build_record_failed_attempt_pg_sql(
        sch,
        participant_email=norm_email,
        ucastnik_kod=clean_ucastnik,
        course_code=norm_cc,
        failed_exam_date=clean_date,
        protocol_no=clean_proto,
        failed_term_id=clean_ftid,
        failed_term_code=clean_ftcode,
    )
    try:
        out = run_psql_in_postgres(sql, db="db_erp_lhutnik", vm=vm)
        jline = next((ln.strip() for ln in reversed(out.splitlines()) if ln.strip().startswith("{")), "{}")
        res_meta = json.loads(jline) if jline else {}
    except Exception as exc:  # noqa: BLE001
        if "POLARITA_IDENTITY_CONFLICT:" in str(exc):
            raise ValueError(str(exc).split("POLARITA_IDENTITY_CONFLICT:", 1)[1].strip()) from exc
        if "POLARITA_TERM_MISMATCH:" in str(exc):
            raise ValueError(str(exc).split("POLARITA_TERM_MISMATCH:", 1)[1].strip()) from exc
        raise RuntimeError(
            f"Nepodařilo se zapsat neúspěšný pokus do PostgreSQL ({vm}/{sch}) (fail-closed): {exc}"
        ) from exc
    return {
        "participant_email": str(res_meta.get("participant_email") or norm_email or f"ucastnik:{clean_ucastnik.lower()}"),
        "ucastnik_kod": str(res_meta.get("ucastnik_kod") or clean_ucastnik),
        "course_code": norm_cc,
        "failed_exam_date": clean_date,
        "protocol_no": clean_proto,
        "failed_term_id": clean_ftid,
        "failed_term_code": clean_ftcode,
        "cancelled_waitlist_ids": [int(x) for x in (res_meta.get("cancelled_waitlist_ids") or []) if x is not None],
        "promoted_emails": [str(x) for x in (res_meta.get("promoted_emails") or []) if x],
    }


def validate_pg_identity_binding(
    *,
    participant_email: str = "",
    ucastnik_kod: str = "",
    vm: str = DEFAULT_POSTGRES_VM,
    schema: str = DEFAULT_ATTEMPTS_SCHEMA,
    terminy_backend: Any | None = None,
    attempts_store_path: str | Path | None = None,
) -> dict[str, str]:
    """Read-only ověření 1:1 vazby participant_email <-> ucastnik_kod v PG / attempts-store PŘED zápisem i vysázením."""
    norm_email = str(participant_email or "").strip().lower()
    clean_uc = str(ucastnik_kod or "").strip()
    if norm_email.startswith("ucastnik:"):
        if not clean_uc:
            clean_uc = norm_email.split(":", 1)[1].strip()
        norm_email = ""
    if not norm_email and not clean_uc:
        return {"participant_email": "", "ucastnik_kod": ""}

    if terminy_backend is not None:
        if hasattr(terminy_backend, "_resolve_unique_identity_unlocked"):
            em, uc = terminy_backend._resolve_unique_identity_unlocked(
                participant_email=norm_email,
                ucastnik_kod=clean_uc,
                enforce_no_conflict=True,
            )
            return {"participant_email": em, "ucastnik_kod": uc}
        if hasattr(terminy_backend, "_resolve_unique_identity_pg"):
            em, uc = terminy_backend._resolve_unique_identity_pg(
                participant_email=norm_email,
                ucastnik_kod=clean_uc,
                enforce_no_conflict=True,
            )
            return {"participant_email": em, "ucastnik_kod": uc}
        return {"participant_email": norm_email, "ucastnik_kod": clean_uc}

    if attempts_store_path is not None:
        store_path = Path(attempts_store_path)
        if store_path.exists() and store_path.is_dir():
            raise RuntimeError(f"Úložiště historie pokusů '{store_path}' je adresář (fail-closed).")
        records: list[dict[str, Any]] = []
        if store_path.exists():
            try:
                loaded = json.loads(store_path.read_text(encoding="utf-8"))
            except Exception as exc:  # noqa: BLE001
                raise RuntimeError(f"Nelze načíst úložiště historie pokusů '{store_path}' (fail-closed): {exc}") from exc
            if isinstance(loaded, list):
                records = [r for r in loaded if isinstance(r, dict)]
            elif isinstance(loaded, dict) and isinstance(loaded.get("attempts"), list):
                records = [r for r in loaded["attempts"] if isinstance(r, dict)]
            else:
                raise RuntimeError(f"Neplatný formát úložiště historie pokusů '{store_path}' (fail-closed).")
        norm_uc = clean_uc.lower()
        emails_for_uc = (
            {
                str(r.get("participant_email") or "").strip().lower()
                for r in records
                if str(r.get("ucastnik_kod") or "").strip().lower() == norm_uc
                and str(r.get("participant_email") or "").strip()
                and not str(r.get("participant_email") or "").strip().lower().startswith("ucastnik:")
            }
            if norm_uc
            else set()
        )
        codes_for_email = (
            {
                str(r.get("ucastnik_kod") or "").strip()
                for r in records
                if str(r.get("participant_email") or "").strip().lower() == norm_email
                and str(r.get("ucastnik_kod") or "").strip()
            }
            if norm_email
            else set()
        )
        if norm_email and norm_uc:
            other_emails = sorted(em for em in emails_for_uc if em != norm_email)
            if other_emails:
                raise ValueError(
                    f"POLARITA_IDENTITY_CONFLICT: kód '{clean_uc}' je již svázán s e-mailem "
                    f"'{other_emails[0]}', nelze jej přiřadit k jinému e-mailu '{norm_email}'."
                )
            other_codes = sorted(c for c in codes_for_email if c.lower() != norm_uc)
            if other_codes:
                raise ValueError(
                    f"POLARITA_IDENTITY_CONFLICT: e-mail '{norm_email}' je již svázán s kódem "
                    f"'{other_codes[0]}', nelze jej tiše přepsat na '{clean_uc}'."
                )
        res_em = norm_email or (next(iter(emails_for_uc)) if len(emails_for_uc) == 1 else "")
        res_uc = clean_uc or (next(iter(codes_for_email)) if len({c.lower() for c in codes_for_email}) == 1 else "")
        return {"participant_email": res_em, "ucastnik_kod": res_uc}

    sch = _validate_attempts_schema(schema)
    sql = (
        "BEGIN;\n"
        "CREATE TEMP TABLE _polarita_id_chk (participant_email TEXT, ucastnik_kod TEXT) ON COMMIT DROP;\n"
        "DO $$\n"
        "DECLARE\n"
        f"  v_email TEXT := {_sql_literal(norm_email)};\n"
        f"  v_uc TEXT := {_sql_literal(clean_uc)};\n"
        "  v_has_pokusy BOOLEAN := FALSE;\n"
        "  v_has_wl_uc BOOLEAN := FALSE;\n"
        "  v_conflict TEXT := '';\n"
        "  v_cnt INT := 0;\n"
        "  v_found TEXT := '';\n"
        "BEGIN\n"
        f"  v_has_pokusy := to_regclass('{sch}.skoleni_neuspesne_pokusy') IS NOT NULL;\n"
        "  SELECT EXISTS (\n"
        "    SELECT 1 FROM information_schema.columns\n"
        f"    WHERE table_schema = {_sql_literal(sch)} AND table_name = 'skoleni_waitlist' AND column_name = 'ucastnik_kod'\n"
        "  ) INTO v_has_wl_uc;\n"
        "  IF v_email <> '' AND v_uc <> '' THEN\n"
        "    IF v_has_pokusy AND v_has_wl_uc THEN\n"
        f"      EXECUTE 'SELECT min(lower(em)) FROM ("
        f"        SELECT participant_email AS em FROM {sch}.skoleni_waitlist WHERE lower(ucastnik_kod) = lower($1) AND participant_email <> '''' AND lower(participant_email) NOT LIKE ''ucastnik:%'' AND lower(participant_email) <> lower($2) "
        f"        UNION SELECT participant_email AS em FROM {sch}.skoleni_neuspesne_pokusy WHERE lower(ucastnik_kod) = lower($1) AND participant_email <> '''' AND lower(participant_email) NOT LIKE ''ucastnik:%'' AND lower(participant_email) <> lower($2)"
        f"      ) u' INTO v_conflict USING v_uc, v_email;\n"
        "    ELSIF v_has_pokusy THEN\n"
        f"      EXECUTE 'SELECT min(lower(participant_email)) FROM {sch}.skoleni_neuspesne_pokusy WHERE lower(ucastnik_kod) = lower($1) AND participant_email <> '''' AND lower(participant_email) NOT LIKE ''ucastnik:%'' AND lower(participant_email) <> lower($2)' INTO v_conflict USING v_uc, v_email;\n"
        "    ELSIF v_has_wl_uc THEN\n"
        f"      EXECUTE 'SELECT min(lower(participant_email)) FROM {sch}.skoleni_waitlist WHERE lower(ucastnik_kod) = lower($1) AND participant_email <> '''' AND lower(participant_email) NOT LIKE ''ucastnik:%'' AND lower(participant_email) <> lower($2)' INTO v_conflict USING v_uc, v_email;\n"
        "    END IF;\n"
        "    IF coalesce(v_conflict, '') <> '' THEN\n"
        "      RAISE EXCEPTION 'POLARITA_IDENTITY_CONFLICT: kód % je již svázán s e-mailem %, nelze jej přiřadit k jinému e-mailu %.', v_uc, v_conflict, lower(v_email);\n"
        "    END IF;\n"
        "    IF v_has_pokusy AND v_has_wl_uc THEN\n"
        f"      EXECUTE 'SELECT min(uc) FROM ("
        f"        SELECT ucastnik_kod AS uc FROM {sch}.skoleni_waitlist WHERE lower(participant_email) = lower($1) AND ucastnik_kod <> '''' AND lower(ucastnik_kod) <> lower($2) "
        f"        UNION SELECT ucastnik_kod AS uc FROM {sch}.skoleni_neuspesne_pokusy WHERE lower(participant_email) = lower($1) AND ucastnik_kod <> '''' AND lower(ucastnik_kod) <> lower($2)"
        f"      ) u' INTO v_conflict USING v_email, v_uc;\n"
        "    ELSIF v_has_pokusy THEN\n"
        f"      EXECUTE 'SELECT min(ucastnik_kod) FROM {sch}.skoleni_neuspesne_pokusy WHERE lower(participant_email) = lower($1) AND ucastnik_kod <> '''' AND lower(ucastnik_kod) <> lower($2)' INTO v_conflict USING v_email, v_uc;\n"
        "    ELSIF v_has_wl_uc THEN\n"
        f"      EXECUTE 'SELECT min(ucastnik_kod) FROM {sch}.skoleni_waitlist WHERE lower(participant_email) = lower($1) AND ucastnik_kod <> '''' AND lower(ucastnik_kod) <> lower($2)' INTO v_conflict USING v_email, v_uc;\n"
        "    END IF;\n"
        "    IF coalesce(v_conflict, '') <> '' THEN\n"
        "      RAISE EXCEPTION 'POLARITA_IDENTITY_CONFLICT: e-mail % je již svázán s kódem %, nelze jej tiše přepsat na %.', lower(v_email), v_conflict, v_uc;\n"
        "    END IF;\n"
        "  END IF;\n"
        "  IF v_uc = '' AND v_email <> '' THEN\n"
        "    IF v_has_pokusy AND v_has_wl_uc THEN\n"
        f"      EXECUTE 'SELECT count(DISTINCT lower(uc)), min(uc) FROM ("
        f"        SELECT ucastnik_kod AS uc FROM {sch}.skoleni_waitlist WHERE lower(participant_email) = lower($1) AND ucastnik_kod <> '''' "
        f"        UNION SELECT ucastnik_kod AS uc FROM {sch}.skoleni_neuspesne_pokusy WHERE lower(participant_email) = lower($1) AND ucastnik_kod <> ''''"
        f"      ) u' INTO v_cnt, v_found USING v_email;\n"
        "    ELSIF v_has_pokusy THEN\n"
        f"      EXECUTE 'SELECT count(DISTINCT lower(ucastnik_kod)), min(ucastnik_kod) FROM {sch}.skoleni_neuspesne_pokusy WHERE lower(participant_email) = lower($1) AND ucastnik_kod <> ''''' INTO v_cnt, v_found USING v_email;\n"
        "    ELSIF v_has_wl_uc THEN\n"
        f"      EXECUTE 'SELECT count(DISTINCT lower(ucastnik_kod)), min(ucastnik_kod) FROM {sch}.skoleni_waitlist WHERE lower(participant_email) = lower($1) AND ucastnik_kod <> ''''' INTO v_cnt, v_found USING v_email;\n"
        "    END IF;\n"
        "    IF v_cnt = 1 AND coalesce(v_found, '') <> '' THEN\n"
        "      v_uc := v_found;\n"
        "    END IF;\n"
        "  END IF;\n"
        "  INSERT INTO _polarita_id_chk VALUES (lower(v_email), v_uc);\n"
        "END;\n"
        "$$;\n"
        "SELECT json_build_object('participant_email', participant_email, 'ucastnik_kod', ucastnik_kod)::text FROM _polarita_id_chk LIMIT 1;\n"
        "COMMIT;\n"
    )
    try:
        out = run_psql_in_postgres(sql, db="db_erp_lhutnik", vm=vm)
        jline = next((ln.strip() for ln in reversed(out.splitlines()) if ln.strip().startswith("{")), "{}")
        meta = json.loads(jline) if jline else {}
    except Exception as exc:  # noqa: BLE001
        if "POLARITA_IDENTITY_CONFLICT:" in str(exc):
            raise ValueError(str(exc).split("POLARITA_IDENTITY_CONFLICT:", 1)[1].strip()) from exc
        raise RuntimeError(
            f"Nepodařilo se ověřit vazbu identity v PostgreSQL ({vm}/{sch}) (fail-closed): {exc}"
        ) from exc
    return {
        "participant_email": str(meta.get("participant_email") or norm_email),
        "ucastnik_kod": str(meta.get("ucastnik_kod") or clean_uc),
    }


def validate_pg_failed_term_match(
    *,
    course_code: str,
    failed_exam_date: str,
    failed_term_id: str = "",
    failed_term_code: str = "",
    vm: str = DEFAULT_POSTGRES_VM,
    schema: str = DEFAULT_ATTEMPTS_SCHEMA,
    terminy_backend: Any | None = None,
) -> dict[str, str]:
    """Read-only ověření shody failed_term_id / failed_term_code s datem zkoušky a kurzem PŘED zápisem do Moodle i PG."""
    clean_ftid = str(failed_term_id or "").strip()
    clean_ftcode = str(failed_term_code or "").strip()
    if not clean_ftid and not clean_ftcode:
        return {"failed_term_id": "", "failed_term_code": "", "failed_start_time": ""}
    norm_cc = polarita_terminy_sluzba.normalize_exam_course_code(course_code)
    clean_date = akademie_doklady.parse_iso_date(failed_exam_date, "provedeno").isoformat()

    if terminy_backend is not None:
        all_terms = list(terminy_backend.list_exam_terms(active_only=False))
        by_id = [t for t in all_terms if str(t.get("term_id") or "").strip().upper() == clean_ftid.upper()] if clean_ftid else []
        by_code = [t for t in all_terms if str(t.get("term_code") or "").strip().upper() == clean_ftcode.upper()] if clean_ftcode else []
        if clean_ftid and len(by_id) != 1:
            raise ValueError(
                f"POLARITA_TERM_MISMATCH: Zadaný termín failed_term_id='{clean_ftid}' nebyl jednoznačně nalezen v rozpisu (nalezeno {len(by_id)})."
            )
        if clean_ftcode and len(by_code) != 1:
            raise ValueError(
                f"POLARITA_TERM_MISMATCH: Zadaný termín failed_term_code='{clean_ftcode}' nebyl jednoznačně nalezen v rozpisu (nalezeno {len(by_code)})."
            )
        if clean_ftid and clean_ftcode and str(by_id[0].get("term_id") or "").upper() != str(by_code[0].get("term_id") or "").upper():
            raise ValueError(
                f"POLARITA_TERM_MISMATCH: Rozpor mezi failed_term_id='{clean_ftid}' a failed_term_code='{clean_ftcode}'."
            )
        ft = by_id[0] if by_id else by_code[0]
        ft_date = str(ft.get("exam_date") or "").strip()
        if ft_date != clean_date:
            raise ValueError(
                f"POLARITA_TERM_MISMATCH: Datum termínu {ft.get('term_id')} ({ft_date}) neodpovídá datu zkoušky ({clean_date})."
            )
        ft_cc = polarita_terminy_sluzba.normalize_exam_course_code(str(ft.get("course_code") or ""))
        if norm_cc and ft_cc != norm_cc:
            raise ValueError(
                f"POLARITA_TERM_MISMATCH: Kurz termínu {ft.get('term_id')} ({ft_cc}) neodpovídá kurzu zkoušky ({norm_cc})."
            )
        return {
            "failed_term_id": str(ft.get("term_id") or clean_ftid),
            "failed_term_code": str(ft.get("term_code") or clean_ftcode),
            "failed_start_time": str(ft.get("start_time") or ""),
        }

    sch = _validate_attempts_schema(schema)
    sql = (
        "BEGIN;\n"
        "CREATE TEMP TABLE _polarita_term_chk (term_id TEXT, term_code TEXT, start_time TEXT) ON COMMIT DROP;\n"
        "DO $$\n"
        "DECLARE\n"
        f"  v_ftid TEXT := {_sql_literal(clean_ftid)};\n"
        f"  v_ftcode TEXT := {_sql_literal(clean_ftcode)};\n"
        f"  v_dt TEXT := {_sql_literal(clean_date)};\n"
        f"  v_cc TEXT := {_sql_literal(norm_cc)};\n"
        "  v_cnt INT := 0;\n"
        "  v_by_id RECORD;\n"
        "  v_by_code RECORD;\n"
        "  v_term RECORD;\n"
        "BEGIN\n"
        f"  IF to_regclass('{sch}.skoleni_terminy') IS NULL THEN\n"
        "    RAISE EXCEPTION 'POLARITA_TERM_MISMATCH: Registr termínů skoleni_terminy není k dispozici pro ověření termínu.';\n"
        "  END IF;\n"
        "  IF v_ftid <> '' THEN\n"
        f"    EXECUTE 'SELECT count(*)::int FROM {sch}.skoleni_terminy WHERE upper(term_id) = upper($1)' INTO v_cnt USING v_ftid;\n"
        "    IF v_cnt <> 1 THEN\n"
        "      RAISE EXCEPTION 'POLARITA_TERM_MISMATCH: Zadaný termín failed_term_id=% nebyl jednoznačně nalezen v rozpisu (nalezeno %).', v_ftid, v_cnt;\n"
        "    END IF;\n"
        f"    EXECUTE 'SELECT term_id, term_code, course_code, exam_date, start_time FROM {sch}.skoleni_terminy WHERE upper(term_id) = upper($1) LIMIT 1' INTO v_by_id USING v_ftid;\n"
        "  END IF;\n"
        "  IF v_ftcode <> '' THEN\n"
        f"    EXECUTE 'SELECT count(*)::int FROM {sch}.skoleni_terminy WHERE upper(term_code) = upper($1)' INTO v_cnt USING v_ftcode;\n"
        "    IF v_cnt <> 1 THEN\n"
        "      RAISE EXCEPTION 'POLARITA_TERM_MISMATCH: Zadaný termín failed_term_code=% nebyl jednoznačně nalezen v rozpisu (nalezeno %).', v_ftcode, v_cnt;\n"
        "    END IF;\n"
        f"    EXECUTE 'SELECT term_id, term_code, course_code, exam_date, start_time FROM {sch}.skoleni_terminy WHERE upper(term_code) = upper($1) LIMIT 1' INTO v_by_code USING v_ftcode;\n"
        "  END IF;\n"
        "  IF v_ftid <> '' AND v_ftcode <> '' THEN\n"
        "    IF upper(v_by_id.term_id) <> upper(v_by_code.term_id) THEN\n"
        "      RAISE EXCEPTION 'POLARITA_TERM_MISMATCH: Rozpor mezi failed_term_id (%) a failed_term_code (%).', v_ftid, v_ftcode;\n"
        "    END IF;\n"
        "    v_term := v_by_id;\n"
        "  ELSIF v_ftid <> '' THEN\n"
        "    v_term := v_by_id;\n"
        "  ELSE\n"
        "    v_term := v_by_code;\n"
        "  END IF;\n"
        "  IF coalesce(v_term.exam_date, '') <> v_dt THEN\n"
        "    RAISE EXCEPTION 'POLARITA_TERM_MISMATCH: Datum termínu % (%) neodpovídá datu zkoušky (%).', v_term.term_id, coalesce(v_term.exam_date, ''), v_dt;\n"
        "  END IF;\n"
        "  IF v_cc <> '' AND upper(coalesce(v_term.course_code, '')) <> upper(v_cc) THEN\n"
        "    RAISE EXCEPTION 'POLARITA_TERM_MISMATCH: Kurz termínu % (%) neodpovídá kurzu zkoušky (%).', v_term.term_id, coalesce(v_term.course_code, ''), v_cc;\n"
        "  END IF;\n"
        "  INSERT INTO _polarita_term_chk VALUES (v_term.term_id, v_term.term_code, coalesce(v_term.start_time, ''));\n"
        "END;\n"
        "$$;\n"
        "SELECT json_build_object('failed_term_id', term_id, 'failed_term_code', term_code, 'failed_start_time', start_time)::text FROM _polarita_term_chk LIMIT 1;\n"
        "COMMIT;\n"
    )
    try:
        out = run_psql_in_postgres(sql, db="db_erp_lhutnik", vm=vm)
        jline = next((ln.strip() for ln in reversed(out.splitlines()) if ln.strip().startswith("{")), "{}")
        return json.loads(jline) if jline else {}
    except Exception as exc:  # noqa: BLE001
        if "POLARITA_TERM_MISMATCH:" in str(exc):
            raise ValueError(str(exc).split("POLARITA_TERM_MISMATCH:", 1)[1].strip()) from exc
        raise RuntimeError(
            f"Nepodařilo se ověřit termín zkoušky v PostgreSQL ({vm}/{sch}) (fail-closed): {exc}"
        ) from exc


def build_commission_protocol_draft(
    *,
    course: str,
    spis: str,
    cislo_osvedceni: str,
    jmeno: str,
    prijmeni: str,
    ucastnik_kod: str,
    provedeno: str,
    skore_pct: float | None = None,
    pisemna_body_dosazene: float | int | None = None,
    pisemna_body_max: float | int | None = None,
    spravne_odpovedi: int | None = None,
    celkem_otazek: int | None = None,
    arch_vahy: Sequence[float] | Mapping[str, float] | None = None,
    arch_odpovedi: Sequence[Any] | None = None,
    arch_manifest: Mapping[str, Any] | None = None,
    arch_verze: str | None = None,
    arch_varianta: str | None = None,
    arch_manifest_sha256: str | None = None,
    predseda: str | None = None,
    clen_1: str | None = None,
    clen_2: str | None = None,
    platnost_do: str | None = None,
    misto_zkousky: str | None = None,
    datum_narozeni: str | None = None,
    predpoklad_vzdelani: bool | str | None = None,
    predpoklad_praxe: bool | str | None = None,
    predpoklad_zdravotni: bool | str | None = None,
    doklad_vzdelani: str | None = None,
    delka_praxe: str | None = None,
    lekar_posudek: str | None = None,
    ustni_okruhy: Sequence[Any] | None = None,
    ustni_odpovedi: Sequence[Any] | None = None,
    ustni_vyhovujici: int | None = None,
    ustni_celkem: int | None = None,
    ustni_skore_pct: float | None = None,
    ustni_vysledek: str | None = None,
    ustni_hodnoceni: str | None = None,
    celkovy_vyrok: str | None = None,
    overil_komisar: str | None = None,
    predchozi_neuspech_datum: str | None = None,
    predchozi_pokusy: Sequence[Any] | None = None,
    datum_vydani: str | None = None,
    datum_dotisku: str | None = None,
    participant_email: str | None = None,
    terminy_backend: Any | None = None,
    attempts_store_path: str | Path | None = None,
    require_attempt_history: bool = False,
    auto_record_failure: bool = True,
    postgres_vm: str = DEFAULT_POSTGRES_VM,
    attempts_schema: str = DEFAULT_ATTEMPTS_SCHEMA,
    failed_term_id: str | None = None,
    failed_term_code: str | None = None,
) -> dict[str, Any]:
    """Sestaví návrh komisionálního protokolu bez předvyplnění nedoložených předpokladů a kladného výroku."""
    course_code = course.strip().upper()
    if course_code not in COURSE_CONFIG:
        raise ValueError(f"Neznámý kurz: {course!r}.")
    cfg = COURSE_CONFIG[course_code]
    druh = cfg["druh"]
    if druh not in ("elektrotechnik", "vedouci"):
        raise ValueError(f"Komisionální protokol je určen pouze pro elektrotechnik/vedouci (zjištěno {druh!r}).")

    spis_val = spis.strip().upper()
    if not SPIS_RE.fullmatch(spis_val):
        raise ValueError(f"Neplatný formát spisu '{spis_val}' (očekáváno POL-RRRR-NNNNN).")

    cert_no = cislo_osvedceni.strip()
    if not CERT_NO_RE.fullmatch(cert_no):
        raise ValueError(f"Neplatné číslo osvědčení/zápisu '{cert_no}'.")

    participant = ucastnik_kod.strip()
    if not PARTICIPANT_CODE_RE.fullmatch(participant):
        raise ValueError(f"Neplatný pseudokód účastníka '{participant}'.")

    first_name = jmeno.strip()
    last_name = prijmeni.strip()
    if not first_name or not last_name:
        raise ValueError("Jméno a příjmení nesmí být prázdné.")

    exam_date = akademie_doklady.parse_iso_date(provedeno, "provedeno")
    provedeno_iso = exam_date.isoformat()
    retest_payload: dict[str, Any] = {}
    if _normalize_optional_text(predchozi_neuspech_datum):
        retest_payload["predchozi_neuspech_datum"] = _normalize_optional_text(predchozi_neuspech_datum)
    explicit_attempts: list[Any] = list(predchozi_pokusy) if predchozi_pokusy is not None else []
    if explicit_attempts:
        retest_payload["predchozi_pokusy"] = list(explicit_attempts)
    retest_info = akademie_doklady._validate_retest_cooldown(retest_payload, exam_date)
    issue_date, reprint_date, expected_expiry = akademie_doklady._resolve_issue_and_reprint_dates(
        {
            "datum_vydani": datum_vydani,
            "datum_dotisku": datum_dotisku,
        },
        exam_date,
    )

    score_payload: dict[str, Any] = {}
    if skore_pct is not None:
        score_payload["skore_pct"] = skore_pct
    if pisemna_body_dosazene is not None:
        score_payload["pisemna_body_dosazene"] = pisemna_body_dosazene
    if pisemna_body_max is not None:
        score_payload["pisemna_body_max"] = pisemna_body_max
    if spravne_odpovedi is not None:
        score_payload["spravne_odpovedi"] = spravne_odpovedi
    if celkem_otazek is not None:
        score_payload["celkem_otazek"] = celkem_otazek
    if arch_vahy is not None:
        score_payload["arch_vahy"] = arch_vahy
    if arch_odpovedi is not None:
        score_payload["arch_odpovedi"] = arch_odpovedi
    if arch_manifest is not None:
        score_payload["arch_manifest"] = arch_manifest
    if _normalize_optional_text(arch_verze):
        score_payload["arch_verze"] = _normalize_optional_text(arch_verze)
    if _normalize_optional_text(arch_varianta):
        score_payload["arch_varianta"] = _normalize_optional_text(arch_varianta)
    if _normalize_optional_text(arch_manifest_sha256):
        score_payload["arch_manifest_sha256"] = _normalize_optional_text(arch_manifest_sha256)

    has_arch_counts = any(
        score_payload.get(k) is not None
        for k in ("pisemna_body_dosazene", "pisemna_body_max", "spravne_odpovedi", "celkem_otazek", "arch_odpovedi")
    )
    if has_arch_counts:
        resolved_score = akademie_doklady._resolve_written_score(score_payload, template_kind="protokol")
        raw_score = float(resolved_score["skore_pct"])
    else:
        if skore_pct is None:
            raise ValueError("Chybí výsledek písemného testu (počty ze zkušebního archu nebo skore_pct).")
        try:
            raw_score = float(skore_pct)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"Neplatné skóre '{skore_pct}'.") from exc
        if raw_score < 0.0 or raw_score > 100.0:
            raise ValueError(f"Skóre musí být v rozsahu 0 až 100 % (zjištěno {raw_score}).")
        resolved_score = {"skore_pct": raw_score, "pisemna_skore_pct": raw_score}

    predseda_val = _normalize_optional_text(predseda) or DEFAULT_PREDS
    clen_1_val = _normalize_optional_text(clen_1) or DEFAULT_CLEN_1
    clen_2_val = _normalize_optional_text(clen_2) or DEFAULT_CLEN_2

    vzdelani_flag = _parse_optional_bool_flag(predpoklad_vzdelani, "predpoklad_vzdelani")
    praxe_flag = _parse_optional_bool_flag(predpoklad_praxe, "predpoklad_praxe")
    zdravotni_flag = _parse_optional_bool_flag(predpoklad_zdravotni, "predpoklad_zdravotni")

    doklad_vzdelani_val = _normalize_optional_text(doklad_vzdelani)
    delka_praxe_val = _normalize_optional_text(delka_praxe)
    lekar_posudek_val = _normalize_optional_text(lekar_posudek)
    ustni_vysledek_val = _normalize_optional_text(ustni_vysledek)
    ustni_hodnoceni_val = _normalize_optional_text(ustni_hodnoceni)
    verdict_val = _normalize_verdict(celkovy_vyrok)
    overil_val = _normalize_optional_text(overil_komisar)
    okruhy_val = [str(item).strip() if not isinstance(item, Mapping) else dict(item) for item in (ustni_okruhy or [])]
    okruhy_val = [item for item in okruhy_val if item]

    if overil_val is not None and not _is_authorized_examiner(overil_val, (predseda_val, clen_1_val, clen_2_val)):
        raise ValueError(f"Hodnotitel '{overil_val}' není pověřeným členem zkušební komise.")

    oral_payload: dict[str, Any] = {}
    if okruhy_val:
        oral_payload["ustni_okruhy"] = okruhy_val
    if ustni_odpovedi is not None:
        oral_payload["ustni_odpovedi"] = list(ustni_odpovedi)
    if ustni_vyhovujici is not None:
        oral_payload["ustni_vyhovujici"] = ustni_vyhovujici
    if ustni_celkem is not None:
        oral_payload["ustni_celkem"] = ustni_celkem
    if ustni_skore_pct is not None:
        oral_payload["ustni_skore_pct"] = ustni_skore_pct
    oral_section = akademie_doklady._validate_oral_section(oral_payload, require_okruhy=False)
    oral_pct = oral_section["ustni_skore_pct"]
    text_oral_scores = akademie_doklady._extract_oral_scores_from_text(ustni_vysledek_val, ustni_hodnoceni_val)

    oral_status = _classify_oral_result(ustni_vysledek_val, ustni_hodnoceni_val)
    written_count_pct = resolved_score.get("pisemna_spravne_pct")
    written_passed = (
        raw_score >= PASSING_SCORE_PCT
        and (written_count_pct is None or float(written_count_pct) >= PASSING_SCORE_PCT)
    )

    for label_txt, txt_pct in text_oral_scores:
        if oral_pct is not None and abs(txt_pct - float(oral_pct)) > akademie_doklady.SCORE_PCT_TOLERANCE:
            raise ValueError(
                f"Rozporný údaj '{label_txt}' v textovém hodnocení ústní části vůči doloženému skóre ({oral_pct} %)."
            )
        if txt_pct < PASSING_SCORE_PCT:
            if oral_status == "passed" or verdict_val == "PROSPĚL":
                raise ValueError(
                    f"Rozporný výsledek ústní části zkoušky: text obsahuje '{label_txt}' (< {PASSING_SCORE_PCT:.0f} %); "
                    "nelze vystavit kladný návrh ani přes 'Prospěl'."
                )
            oral_status = "failed"
    if oral_pct is not None and float(oral_pct) < PASSING_SCORE_PCT:
        if oral_status == "passed" or verdict_val == "PROSPĚL":
            raise ValueError(
                f"Rozporný výsledek ústní části zkoušky: {oral_pct} % < {PASSING_SCORE_PCT:.0f} %; "
                "nelze vystavit kladný návrh ani při 'Prospěl'."
            )
        oral_status = "failed"

    if not written_passed:
        has_performed_oral_score = (
            oral_pct is not None
            or oral_section["ustni_vyhovujici"] is not None
            or bool(text_oral_scores)
        )
        if has_performed_oral_score:
            raise ValueError(
                f"K ústní části zkoušky lze přistoupit až po úspěšné písemné části (>= {PASSING_SCORE_PCT:.0f} %); "
                f"při písemném výsledku {raw_score} % nesmí být zapsán provedený výsledek ústní části."
            )
        ustni_konana = False
        okruhy_val = []
        ustni_vysledek_val = "Nekonána (neúspěšná písemná část)"
        ustni_hodnoceni_val = "Ústní část se nekonala — neúspěšná písemná část (< 80 %)."
        oral_status = "not_held"
    else:
        ustni_konana = True

    chybejici_podklady: list[str] = []
    if vzdelani_flag is None:
        chybejici_podklady.append("predpoklad_vzdelani")
    if praxe_flag is None:
        chybejici_podklady.append("predpoklad_praxe")
    if zdravotni_flag is None:
        chybejici_podklady.append("predpoklad_zdravotni")
    if written_passed and oral_status == "incomplete":
        chybejici_podklady.append("ustni_hodnoceni")
    if verdict_val is None:
        chybejici_podklady.append("celkovy_vyrok")
    if overil_val is None:
        chybejici_podklady.append("overil_komisar")

    nesplnene_podminky: list[str] = []
    if not written_passed:
        nesplnene_podminky.append("pisemny_test")
    if vzdelani_flag is False:
        nesplnene_podminky.append("predpoklad_vzdelani")
    if praxe_flag is False:
        nesplnene_podminky.append("predpoklad_praxe")
    if zdravotni_flag is False:
        nesplnene_podminky.append("predpoklad_zdravotni")
    if oral_status == "failed":
        nesplnene_podminky.append("ustni_cast")
    if verdict_val == "NEPROSPĚL":
        nesplnene_podminky.append("celkovy_vyrok")

    if verdict_val == "PROSPĚL" and (nesplnene_podminky or chybejici_podklady):
        reasons: list[str] = []
        if nesplnene_podminky:
            reasons.append("nesplněné podmínky: " + ", ".join(nesplnene_podminky))
        if chybejici_podklady:
            reasons.append("chybějící podklady komise: " + ", ".join(chybejici_podklady))
        raise ValueError(
            "Nelze vystavit kladný návrh protokolu (PROSPĚL) pro neúspěšnou nebo nedokončenou zkoušku "
            f"({'; '.join(reasons)})."
        )

    if nesplnene_podminky:
        stav_navrhu = "neprospel"
        muze_vydat_osvedceni = False
        effective_platnost = None
    elif chybejici_podklady:
        stav_navrhu = "ceka_na_podklady_komise"
        muze_vydat_osvedceni = False
        effective_platnost = None
    else:
        stav_navrhu = "pripraven_k_podpisu"
        muze_vydat_osvedceni = True
        if platnost_do:
            effective_platnost = akademie_doklady.parse_iso_date(platnost_do, "platnost_do").isoformat()
        else:
            effective_platnost = expected_expiry.isoformat()

    authoritative_attempts_loaded: list[dict[str, Any]] = []
    attempt_history_checked = False
    recorded_failed_attempt: dict[str, Any] | None = None
    has_explicit_history_source = terminy_backend is not None or attempts_store_path is not None
    should_check_history = has_explicit_history_source or (require_attempt_history and muze_vydat_osvedceni)
    if should_check_history:
        authoritative_attempts_loaded = load_authoritative_failed_attempts(
            course_code=course_code,
            ucastnik_kod=participant,
            participant_email=_normalize_optional_text(participant_email) or "",
            vm=postgres_vm,
            schema=attempts_schema,
            terminy_backend=terminy_backend,
            attempts_store_path=attempts_store_path,
        )
        attempt_history_checked = True
        merged_attempts: list[Any] = list(explicit_attempts)
        for att in authoritative_attempts_loaded:
            fdt = str(att.get("failed_exam_date") or "").strip()
            if fdt:
                # Pokud právě zapisujeme dnešní neúspěšný záznam se stejným datem (idempotentní re-run), neblokovat zápis neúspěchu;
                # pro kladné vydání nebo jakýkoliv odlišný dřívější neúspěch vždy vynutit 15denní odstup!
                if stav_navrhu == "neprospel" and fdt == provedeno_iso:
                    continue
                merged_attempts.append({"datum": fdt, "celkovy_vyrok": "NEPROSPĚL"})
        merged_retest_payload = dict(retest_payload)
        if merged_attempts:
            merged_retest_payload["predchozi_pokusy"] = merged_attempts
        retest_info = akademie_doklady._validate_retest_cooldown(merged_retest_payload, exam_date)

    # Neúspěšný pokus zapisujeme VÝHRADNĚ pro řádně uzavřenou zkoušku s výsledkem NEPROSPĚL
    # (pověřený komisař + explicitní výrok NEPROSPĚL + kompletní podklady + skutečný písemný/ústní neúspěch).
    # Neúplný / neuzavřený návrh (chybí výrok, hodnotitel nebo podklady) NIKDY nezapisuje neúspěch do historie!
    is_closed_exam_failure = (
        stav_navrhu == "neprospel"
        and verdict_val == "NEPROSPĚL"
        and overil_val is not None
        and not chybejici_podklady
        and ("pisemny_test" in nesplnene_podminky or "ustni_cast" in nesplnene_podminky)
    )
    if is_closed_exam_failure and auto_record_failure and (has_explicit_history_source or require_attempt_history):
        recorded_failed_attempt = record_authoritative_failed_attempt(
            course_code=course_code,
            failed_exam_date=provedeno_iso,
            ucastnik_kod=participant,
            participant_email=_normalize_optional_text(participant_email) or "",
            protocol_no=f"PROT-{cert_no}",
            failed_term_id=_normalize_optional_text(failed_term_id) or "",
            failed_term_code=_normalize_optional_text(failed_term_code) or "",
            vm=postgres_vm,
            schema=attempts_schema,
            terminy_backend=terminy_backend,
            attempts_store_path=attempts_store_path,
        )

    draft: dict[str, Any] = {
        "druh": druh,
        "kurz": cfg["kurz"],
        "spis": spis_val,
        "cislo_protokolu": f"PROT-{cert_no}",
        "cislo_osvedceni": cert_no,
        "jmeno": first_name,
        "prijmeni": last_name,
        "ucastnik_kod": participant,
        "provedeno": provedeno_iso,
        "datum_vydani": issue_date.isoformat(),
        "datum_prvniho_vydani": issue_date.isoformat(),
        "skore_pct": raw_score,
        "predseda": predseda_val,
        "clen_1": clen_1_val,
        "clen_2": clen_2_val,
        "predpoklad_vzdelani": vzdelani_flag,
        "predpoklad_praxe": praxe_flag,
        "predpoklad_zdravotni": zdravotni_flag,
        "doklad_vzdelani": doklad_vzdelani_val,
        "delka_praxe": delka_praxe_val,
        "lekar_posudek": lekar_posudek_val,
        "ustni_konana": ustni_konana,
        "ustni_okruhy": okruhy_val,
        "ustni_vysledek": ustni_vysledek_val,
        "ustni_hodnoceni": ustni_hodnoceni_val,
        "celkovy_vyrok": verdict_val,
        "platnost_do": effective_platnost,
        "overil_komisar": overil_val,
        "stav_navrhu": stav_navrhu,
        "muze_vydat_osvedceni": muze_vydat_osvedceni,
        "chybejici_podklady": chybejici_podklady,
        "nesplnene_podminky": nesplnene_podminky,
    }
    if reprint_date is not None:
        draft["datum_dotisku"] = reprint_date.isoformat()
        draft["je_dotisk"] = True
    for rk, rv in retest_info.items():
        draft[rk] = rv
    draft["historie_pokusu_overena"] = attempt_history_checked
    if recorded_failed_attempt is not None:
        draft["zaznamenany_neuspesny_pokus"] = recorded_failed_attempt
    if oral_section["ustni_vyhovujici"] is not None and oral_section["ustni_celkem"] is not None:
        draft["ustni_vyhovujici"] = oral_section["ustni_vyhovujici"]
        draft["ustni_celkem"] = oral_section["ustni_celkem"]
    if oral_pct is not None:
        draft["ustni_skore_pct"] = oral_pct
    for s_key in (
        "pisemna_body_dosazene",
        "pisemna_body_max",
        "spravne_odpovedi",
        "celkem_otazek",
        "arch_rezim",
        "arch_vahy",
        "arch_verze",
        "arch_varianta",
        "arch_manifest_sha256",
    ):
        if s_key in resolved_score:
            draft[s_key] = resolved_score[s_key]
    if _normalize_optional_text(misto_zkousky):
        draft["misto_zkousky"] = _normalize_optional_text(misto_zkousky)
    if _normalize_optional_text(datum_narozeni):
        draft["datum_narozeni"] = akademie_doklady.parse_iso_date(datum_narozeni, "datum_narozeni").isoformat()
    return draft


def verify_frozen_arch_manifest(
    frozen_manifest: Mapping[str, Any],
    actual_variant_a: Sequence[Mapping[str, Any]],
    actual_variant_b: Sequence[Mapping[str, Any]],
) -> dict[str, Any]:
    """Ověří 1:1 shodu každé pozice neměnného manifestu archu A/B proti zafixovaným položkám zkoušky."""
    mismatches: list[str] = []
    checked = 0
    for variant_key, actual_rows in (("variant_a", actual_variant_a), ("variant_b", actual_variant_b)):
        manifest_rows = frozen_manifest.get(variant_key)
        if not isinstance(manifest_rows, Sequence) or isinstance(manifest_rows, (str, bytes)):
            mismatches.append(f"{variant_key}: chybí seznam položek v manifestu")
            continue
        if len(manifest_rows) != len(actual_rows):
            mismatches.append(f"{variant_key}: počet položek {len(manifest_rows)} != {len(actual_rows)}")
            continue
        for idx, (m_item, a_item) in enumerate(zip(manifest_rows, actual_rows), start=1):
            checked += 1
            if not isinstance(m_item, Mapping) or not isinstance(a_item, Mapping):
                mismatches.append(f"{variant_key} slot {idx}: neplatný formát položky")
                continue
            m_entry = int(m_item.get("questionbankentryid", m_item.get("entryid", 0)) or 0)
            a_entry = int(a_item.get("questionbankentryid", a_item.get("entryid", 0)) or 0)
            m_ver = int(m_item.get("version", m_item.get("moodle_version", 0)) or 0)
            a_ver = int(a_item.get("version", a_item.get("moodle_version", 0)) or 0)
            m_weight = round(float(m_item.get("weight", 1.0)), 4)
            a_weight = round(float(a_item.get("weight", 1.0)), 4)
            if (
                int(m_item.get("slot", idx)) != int(a_item.get("slot", idx))
                or int(m_item.get("questionid", 0)) != int(a_item.get("questionid", 0))
                or m_entry != a_entry
                or m_ver != a_ver
                or abs(m_weight - a_weight) > 1e-6
                or str(m_item.get("answer_key_hash") or "") != str(a_item.get("answer_key_hash") or "")
            ):
                mismatches.append(
                    f"{variant_key} slot {idx}: manifest(qid={m_item.get('questionid')},entry={m_entry},v={m_ver}) "
                    f"!= actual(qid={a_item.get('questionid')},entry={a_entry},v={a_ver})"
                )
    return {
        "ok": len(mismatches) == 0,
        "checked_positions": checked,
        "mismatch_count": len(mismatches),
        "mismatches": mismatches,
    }


def compute_offline_manifest_hashes(manifest: Mapping[str, Any]) -> dict[str, str]:
    """Jednotný kanonický výpočet otisku variant A/B i celého manifestu (shodný pro import i čtení)."""
    raw_a = manifest.get("variant_a") if isinstance(manifest.get("variant_a"), Sequence) else []
    raw_b = manifest.get("variant_b") if isinstance(manifest.get("variant_b"), Sequence) else []
    default_verze = str(manifest.get("catalog_version") or "2027-01-r2")
    default_ucinnost = str(manifest.get("ucinnost_od") or "2027-01-01")

    def _norm_rows(rows: Sequence[Any]) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for idx, item in enumerate(rows, start=1):
            if not isinstance(item, Mapping):
                continue
            entry_id = int(item.get("questionbankentryid", item.get("entryid", 0)) or 0)
            version = int(item.get("version", item.get("moodle_version", 1)) or 1)
            weight_f = round(float(item.get("weight", 1.0) or 1.0), 4)
            if weight_f <= 0.0:
                weight_f = 1.0
            weight_val: int | float = int(weight_f) if weight_f.is_integer() else weight_f
            out.append(
                {
                    "slot": idx,
                    "code": str(item.get("code") or ""),
                    "questionid": int(item.get("questionid", 0) or 0),
                    "questionbankentryid": entry_id,
                    "entryid": entry_id,
                    "version": version,
                    "moodle_version": version,
                    "weight": weight_val,
                    "verze": str(item.get("verze") or default_verze),
                    "ucinnost_od": str(item.get("ucinnost_od") or default_ucinnost),
                    "answer_key_hash": str(item.get("answer_key_hash") or ""),
                }
            )
        return out

    rows_a = _norm_rows(raw_a)
    rows_b = _norm_rows(raw_b)
    hash_a = hashlib.sha256(
        json.dumps(rows_a, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    ).hexdigest()
    hash_b = hashlib.sha256(
        json.dumps(rows_b, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    ).hexdigest()
    core = {
        "schema": str(manifest.get("schema") or "polarita.offlinequiz-manifest.v2"),
        "immutable": True,
        "course_code": str(manifest.get("course_code") or ""),
        "offlinequiz_id": int(manifest.get("offlinequiz_id", 0) or 0),
        "group_a_id": int(manifest.get("group_a_id", 0) or 0),
        "group_b_id": int(manifest.get("group_b_id", 0) or 0),
        "term_codes": list(manifest.get("term_codes") or []),
        "catalog_version": default_verze,
        "ucinnost_od": default_ucinnost,
        "schvalil_garant": str(manifest.get("schvalil_garant") or ""),
        "posledni_kontrola_ticr": str(manifest.get("posledni_kontrola_ticr") or ""),
        "overlap_count": int(manifest.get("overlap_count", 0) or 0),
        "weights_a": [r["weight"] for r in rows_a],
        "weights_b": [r["weight"] for r in rows_b],
        "variant_a_hash": hash_a,
        "variant_b_hash": hash_b,
        "variant_a": rows_a,
        "variant_b": rows_b,
    }
    manifest_sha = hashlib.sha256(
        json.dumps(core, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    ).hexdigest()
    return {
        "variant_a_hash": hash_a,
        "variant_b_hash": hash_b,
        "manifest_sha256": manifest_sha,
    }


class FrozenArchManifestRegistry:
    """Neměnný registr manifestů zkušebních archů A/B pro historické zkoušky a termíny.

    - Pro nevyužité termíny bez výsledků (`locked_by_results=False`) umožňuje synchronizaci na aktuální verze otázek.
    - Po zahájení zkoušky (`locked_by_results=True`, výchozí write-once režim) zmrazený manifest ani vazby termínu nikdy nepřepíše.
    """

    def __init__(self) -> None:
        self._by_arch_key: dict[str, dict[str, Any]] = {}
        self._by_term: dict[str, str] = {}
        self._locked_keys: set[str] = set()
        self._locked_terms: set[str] = set()

    @staticmethod
    def _canonical_sha(manifest: Mapping[str, Any]) -> str:
        return compute_offline_manifest_hashes(manifest)["manifest_sha256"]

    def freeze_manifest(
        self,
        arch_key: str,
        manifest: Mapping[str, Any],
        *,
        term_codes: Sequence[str] = (),
        locked_by_results: bool = True,
    ) -> dict[str, Any]:
        """Uloží manifest pod `arch_key`; uzamčený (použitý) manifest nikdy nepřepíše."""
        clean_key = str(arch_key).strip()
        if not clean_key:
            raise ValueError("Klíč archu pro zmrazení manifestu nesmí být prázdný.")
        if clean_key in self._by_arch_key and (clean_key in self._locked_keys or locked_by_results):
            existing = self._by_arch_key[clean_key]
            # Write-once záruka: existující zmrazený manifest se nikdy nemění novější verzí banky.
            if locked_by_results:
                self._locked_keys.add(clean_key)
                for tc in term_codes:
                    t_clean = str(tc).strip()
                    if t_clean:
                        self._locked_terms.add(t_clean)
            return json.loads(json.dumps(existing, ensure_ascii=False))
        snapshot = json.loads(json.dumps(dict(manifest), ensure_ascii=False))
        hashes = compute_offline_manifest_hashes(snapshot)
        snapshot.setdefault("variant_a_hash", hashes["variant_a_hash"])
        snapshot.setdefault("variant_b_hash", hashes["variant_b_hash"])
        sha = str(snapshot.get("manifest_sha256") or "") or hashes["manifest_sha256"]
        snapshot["manifest_sha256"] = sha
        snapshot["immutable"] = True
        snapshot["frozen"] = True
        snapshot["locked_by_results"] = bool(locked_by_results)
        self._by_arch_key[clean_key] = snapshot
        if locked_by_results:
            self._locked_keys.add(clean_key)
        for tc in term_codes:
            t_clean = str(tc).strip()
            if not t_clean:
                continue
            if t_clean in self._locked_terms:
                continue
            if not locked_by_results or t_clean not in self._by_term:
                self._by_term[t_clean] = clean_key
            if locked_by_results:
                self._locked_terms.add(t_clean)
        return json.loads(json.dumps(snapshot, ensure_ascii=False))

    def get_by_arch_key(self, arch_key: str) -> dict[str, Any] | None:
        item = self._by_arch_key.get(str(arch_key).strip())
        return json.loads(json.dumps(item, ensure_ascii=False)) if item is not None else None

    def get_by_term(self, term_code: str) -> dict[str, Any] | None:
        arch_key = self._by_term.get(str(term_code).strip())
        if not arch_key:
            return None
        return self.get_by_arch_key(arch_key)


def evaluate_certificate_qr_status(
    *,
    code: str,
    issued: bool,
    datum_zkousky: str | date | None,
    datum_vydani: str | date | None = None,
    datum_prvniho_vydani: str | date | None = None,
    datum_dotisku: str | date | None = None,
    live_online_pct: float | None = None,
    live_offline_pct: float | None = None,
    requires_in_person: bool = True,
    has_offline_exam_record: bool | None = None,
    has_commission_protocol: bool | None = None,
    oral_passed: bool | None = None,
    oral_pct: float | None = None,
    protocol_verdict: str | None = None,
    revoked: bool = False,
    revoked_reason: str = "",
    passing_pct: float = 80.0,
    today: date | None = None,
    course_code: str = "",
    informative_only: bool = True,
) -> dict[str, Any]:
    """Vyhodnotí veřejné QR ověření s jasným oddělením pravosti vydání od aktuální platnosti (bez citlivých PII).

    - Kontroluje aktuální živou známku v Moodle (>= 80 %), doložený uzavřený komisionální protokol
      (písemná >= 80 %, ústní >= 80 % a oral_passed=True, výrok PROSPĚL), dolní mez data zkoušky (<= dnes),
      stav odvolání i 3letou platnost (dotisk platnost nikdy neposouvá).
    """
    ref_day = today or datetime.now(PRAGUE_TZ).date()
    clean_code = str(code or "").strip()

    if not issued:
        return {
            "overeni_kod": clean_code,
            "vydano": False,
            "pravost_vydani": "nenalezeno",
            "platne": False,
            "aktualni_platnost": "nenalezeno",
            "stitek": "DOKLAD NENALEZEN",
            "duvod": "Zadaný ověřovací kód neodpovídá žádnému vydanému potvrzení.",
            "kurz_kod": course_code,
            "typ_vystupu": "informativni_nahled" if informative_only else "original_komise",
            "upozorneni": "Stažené PDF z portálu Moodle je pouze informativní náhled a nenahrazuje podepsaný originál od zkušební komise.",
        }

    exam_day = akademie_doklady.parse_iso_date(datum_zkousky, "datum_zkousky") if datum_zkousky is not None else None
    issue_day = akademie_doklady.parse_iso_date(datum_vydani, "datum_vydani") if datum_vydani is not None else None
    first_issue_day = (
        akademie_doklady.parse_iso_date(datum_prvniho_vydani, "datum_prvniho_vydani")
        if datum_prvniho_vydani is not None
        else None
    )
    reprint_day = akademie_doklady.parse_iso_date(datum_dotisku, "datum_dotisku") if datum_dotisku is not None else None
    validity_anchor = first_issue_day or exam_day or issue_day
    platnost_do = akademie_doklady.add_three_years(validity_anchor) if validity_anchor is not None else None

    revocation_reasons: list[str] = []
    missing_protocol_only = False
    negative_protocol = False
    future_date_error = False

    if revoked:
        revocation_reasons.append(revoked_reason.strip() or "Doklad byl odvolán / zneplatněn.")
    if requires_in_person and (
        has_commission_protocol is False
        or (has_offline_exam_record is False and not has_commission_protocol)
    ):
        had_prev = bool(revocation_reasons)
        revocation_reasons.append(
            "Chybí záznam o uzavřeném komisionálním protokolu (písemná i ústní část) — samotná známka ani samotný písemný arch nestačí."
        )
        if not had_prev:
            missing_protocol_only = True

    verdict_norm = _strip_diacritics_lower(protocol_verdict.strip()) if isinstance(protocol_verdict, str) and protocol_verdict.strip() else ""
    if verdict_norm and verdict_norm not in {"prospel", "pass", "passed"}:
        revocation_reasons.append(f"Komisionální protokol eviduje záporný výrok ({protocol_verdict}).")
        negative_protocol = True
        missing_protocol_only = False
    if oral_passed is False:
        revocation_reasons.append("Ústní část v komisionálním protokolu nebyla splněna (oral_passed=False).")
        negative_protocol = True
        missing_protocol_only = False
    if oral_pct is not None and float(oral_pct) < float(passing_pct):
        revocation_reasons.append(
            f"Ústní část v komisionálním protokolu ({float(oral_pct):.2f} %) je pod povinnou hranicí {passing_pct:.0f} %."
        )
        negative_protocol = True
        missing_protocol_only = False
    if live_online_pct is not None and float(live_online_pct) < float(passing_pct):
        revocation_reasons.append(
            f"Aktuální známka z online testu v Moodle ({live_online_pct:.2f} %) je pod povinnou hranicí {passing_pct:.0f} %."
        )
        missing_protocol_only = False
    if requires_in_person and live_offline_pct is not None and float(live_offline_pct) < float(passing_pct):
        revocation_reasons.append(
            f"Aktuální známka z prezenční komisionální zkoušky v Moodle ({live_offline_pct:.2f} %) je pod povinnou hranicí {passing_pct:.0f} %."
        )
        missing_protocol_only = False

    if exam_day is not None and exam_day > ref_day:
        had_prev = bool(revocation_reasons)
        revocation_reasons.append(
            f"Datum zkoušky ({exam_day.isoformat()}) leží v budoucnosti vůči dnešnímu dni ({ref_day.isoformat()}) — doklad dosud není platný."
        )
        if not had_prev:
            future_date_error = True
    if first_issue_day is not None and first_issue_day > ref_day:
        had_prev = bool(revocation_reasons)
        revocation_reasons.append(
            f"Datum prvního vydání ({first_issue_day.isoformat()}) leží v budoucnosti vůči dnešnímu dni ({ref_day.isoformat()})."
        )
        if not had_prev:
            future_date_error = True

    is_expired = platnost_do is not None and ref_day > platnost_do
    if revocation_reasons:
        if negative_protocol:
            status_code = "neprospel" if verdict_norm in {"neprospel", "fail", "failed"} else "zneplatneno_odvolano"
            label = "NEPLATNÉ — NEPROSPĚL U KOMISE" if status_code == "neprospel" else "ZNEPLATNĚNO / ODVOLÁNO"
        elif future_date_error:
            status_code = "budouci_datum_zkousky"
            label = "NEPLATNÉ — BUDOUCÍ DATUM ZKOUŠKY"
        elif missing_protocol_only:
            status_code = "chybi_protokol"
            label = "NEPLATNÉ — CHYBÍ PROTOKOL"
        else:
            status_code = "zneplatneno_odvolano"
            label = "ZNEPLATNĚNO / ODVOLÁNO"
        is_valid = False
        reason = " ".join(revocation_reasons)
    elif is_expired:
        status_code = "platnost_vyprsela"
        label = "PLATNOST VYPRŠELA"
        is_valid = False
        reason = (
            f"Tříletá platnost počítaná od data zkoušky ({validity_anchor.isoformat()}) "
            f"uplynula dne {platnost_do.isoformat()}."
        )
    else:
        status_code = "platne"
        label = "PLATNÉ INFORMATIVNÍ POTVRZENÍ" if informative_only else "PLATNÉ OSVĚDČENÍ"
        is_valid = True
        reason = "Vydání potvrzeno a živé podmínky úspěšnosti i 3letá lhůta jsou splněny."

    return {
        "overeni_kod": clean_code,
        "vydano": True,
        "pravost_vydani": "overeno_vydano",
        "platne": is_valid,
        "aktualni_platnost": status_code,
        "stitek": label,
        "duvod": reason,
        "kurz_kod": course_code,
        "datum_zkousky": exam_day.isoformat() if exam_day else None,
        "datum_vydani": (first_issue_day or issue_day).isoformat() if (first_issue_day or issue_day) else None,
        "datum_prvniho_vydani": (first_issue_day or issue_day).isoformat() if (first_issue_day or issue_day) else None,
        "datum_dotisku": reprint_day.isoformat() if reprint_day else None,
        "platnost_do": platnost_do.isoformat() if platnost_do else None,
        "typ_vystupu": "informativni_nahled" if informative_only else "original_komise",
        "upozorneni": (
            "Toto PDF z Moodle je pouze informativní náhled a nenahrazuje podepsaný originál dokladu "
            "vystavený zkušební komisí Polarita s.r.o. Veřejné QR ověření neuvádí citlivé osobní údaje."
        ),
    }


def handle_propose_certificate(args: argparse.Namespace) -> dict[str, Any]:
    course = args.course.strip().upper()
    if course not in COURSE_CONFIG:
        raise ValueError(f"Neznámý kurz: {course!r}.")
    cfg = COURSE_CONFIG[course]
    druh = cfg["druh"]
    draft_only = bool(getattr(args, "draft_only", False))

    spis = args.spis.strip().upper()
    if not SPIS_RE.fullmatch(spis):
        raise ValueError(f"Neplatný formát spisu '{spis}' (očekáváno POL-RRRR-NNNNN).")

    cislo_osvedceni = args.cislo_osvedceni.strip()
    if not CERT_NO_RE.fullmatch(cislo_osvedceni):
        raise ValueError(f"Neplatné číslo osvědčení/zápisu '{cislo_osvedceni}'.")

    ucastnik_kod = args.ucastnik_kod.strip()
    if not PARTICIPANT_CODE_RE.fullmatch(ucastnik_kod):
        raise ValueError(f"Neplatný pseudokód účastníka '{ucastnik_kod}'.")

    jmeno = args.jmeno.strip()
    prijmeni = args.prijmeni.strip()
    if not jmeno or not prijmeni:
        raise ValueError("Jméno a příjmení nesmí být prázdné.")

    exam_date = akademie_doklady.parse_iso_date(args.provedeno, "provedeno")
    provedeno_iso = exam_date.isoformat()

    try:
        raw_score = float(args.skore_pct)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"Neplatné skóre '{args.skore_pct}'.") from exc
    if raw_score < 0.0 or raw_score > 100.0:
        raise ValueError(f"Skóre musí být v rozsahu 0 až 100 % (zjištěno {raw_score}).")
    if not draft_only and druh == "pouceni" and raw_score < PASSING_SCORE_PCT:
        raise ValueError(f"Účastník nedosáhl minimální hranice {PASSING_SCORE_PCT:.0f} % (zjištěno {raw_score} %).")

    out_dir = Path(args.output_dir) if args.output_dir else (DEFAULT_OUTPUT_ROOT / spis / cislo_osvedceni)
    qr_svg_path = out_dir / "qr_code.svg" if not args.dry_run else None

    base_payload: dict[str, Any] = {
        "druh": druh,
        "spis": spis,
        "cislo_osvedceni": cislo_osvedceni,
        "jmeno": jmeno,
        "prijmeni": prijmeni,
        "ucastnik_kod": ucastnik_kod,
        "provedeno": provedeno_iso,
        "skore_pct": raw_score,
        "kurz": cfg["kurz"],
    }
    if args.platnost_do:
        base_payload["platnost_do"] = args.platnost_do
    if args.misto_zkousky:
        base_payload["misto_zkousky"] = args.misto_zkousky
    if args.datum_narozeni:
        base_payload["datum_narozeni"] = args.datum_narozeni

    draft_protocol: dict[str, Any] | None = None
    contexts_to_render: list[tuple[str, str, str, dict[str, Any]]] = []
    if druh in ("elektrotechnik", "vedouci"):
        draft_protocol = build_commission_protocol_draft(
            course=course,
            spis=spis,
            cislo_osvedceni=cislo_osvedceni,
            jmeno=jmeno,
            prijmeni=prijmeni,
            ucastnik_kod=ucastnik_kod,
            provedeno=provedeno_iso,
            skore_pct=raw_score,
            pisemna_body_dosazene=getattr(args, "body_dosazene", None),
            pisemna_body_max=getattr(args, "body_max", None),
            spravne_odpovedi=getattr(args, "spravne_odpovedi", None),
            celkem_otazek=getattr(args, "celkem_otazek", None),
            arch_verze=getattr(args, "arch_verze", None),
            arch_varianta=getattr(args, "arch_varianta", None),
            arch_manifest_sha256=getattr(args, "arch_manifest_sha256", None),
            predseda=getattr(args, "predseda", None),
            clen_1=getattr(args, "clen_1", None),
            clen_2=getattr(args, "clen_2", None),
            platnost_do=getattr(args, "platnost_do", None),
            misto_zkousky=getattr(args, "misto_zkousky", None),
            datum_narozeni=getattr(args, "datum_narozeni", None),
            predpoklad_vzdelani=getattr(args, "predpoklad_vzdelani", None),
            predpoklad_praxe=getattr(args, "predpoklad_praxe", None),
            predpoklad_zdravotni=getattr(args, "predpoklad_zdravotni", None),
            doklad_vzdelani=getattr(args, "doklad_vzdelani", None),
            delka_praxe=getattr(args, "delka_praxe", None),
            lekar_posudek=getattr(args, "lekar_posudek", None),
            ustni_okruhy=getattr(args, "ustni_okruhy", None),
            ustni_vyhovujici=getattr(args, "ustni_vyhovujici", None),
            ustni_celkem=getattr(args, "ustni_celkem", None),
            ustni_skore_pct=getattr(args, "ustni_skore_pct", None),
            ustni_vysledek=getattr(args, "ustni_vysledek", None),
            ustni_hodnoceni=getattr(args, "ustni_hodnoceni", None),
            celkovy_vyrok=getattr(args, "celkovy_vyrok", None),
            overil_komisar=getattr(args, "overil_komisar", None),
            predchozi_neuspech_datum=getattr(args, "predchozi_neuspech_datum", None),
            datum_vydani=getattr(args, "datum_vydani", None),
            datum_dotisku=getattr(args, "datum_dotisku", None),
            participant_email=getattr(args, "participant_email", None),
            terminy_backend=getattr(args, "terminy_backend", None),
            attempts_store_path=getattr(args, "attempts_store", None),
            require_attempt_history=(not draft_only),
            auto_record_failure=(
                not args.dry_run
                or getattr(args, "attempts_store", None) is not None
                or getattr(args, "terminy_backend", None) is not None
            ),
            postgres_vm=getattr(args, "postgres_vm", DEFAULT_POSTGRES_VM),
            attempts_schema=getattr(args, "attempts_schema", DEFAULT_ATTEMPTS_SCHEMA),
            failed_term_id=getattr(args, "failed_term_id", None),
            failed_term_code=getattr(args, "failed_term_code", None),
        )
        if draft_only:
            return {
                "command": "propose-certificate",
                "status": "draft",
                "dry_run": True,
                "draft_only": True,
                "course": course,
                "druh": druh,
                "spis": spis,
                "cislo_osvedceni": cislo_osvedceni,
                "ucastnik_kod": ucastnik_kod,
                "provedeno": provedeno_iso,
                "platnost_do": draft_protocol["platnost_do"],
                "skore_pct": raw_score,
                "stav": draft_protocol["stav_navrhu"],
                "muze_vydat_osvedceni": draft_protocol["muze_vydat_osvedceni"],
                "chybejici_podklady": draft_protocol["chybejici_podklady"],
                "nesplnene_podminky": draft_protocol["nesplnene_podminky"],
                "draft_protocol": draft_protocol,
                "planned_pdfs": {},
                "pdf_paths": {},
                "sha256": {},
                "approval_id": None,
                "lhutnik_recorded": False,
                "lhutnik_row": None,
                "stream_recorded": False,
                "search_index_refreshed": False,
            }
        if not draft_protocol["muze_vydat_osvedceni"]:
            details: list[str] = []
            if draft_protocol["nesplnene_podminky"]:
                details.append("nesplněné podmínky: " + ", ".join(draft_protocol["nesplnene_podminky"]))
            if draft_protocol["chybejici_podklady"]:
                details.append("chybějící podklady od pověřeného člena komise: " + ", ".join(draft_protocol["chybejici_podklady"]))
            raise ValueError(
                "Nelze vydat návrh osvědčení a kladný protokol bez úplných ověřených podkladů komise "
                f"({'; '.join(details)})."
            )

        verified_oral_summary = draft_protocol["ustni_vysledek"] or draft_protocol["ustni_hodnoceni"]
        verified_oral_detail = draft_protocol["ustni_hodnoceni"] or draft_protocol["ustni_vysledek"]
        shared_commission_evidence: dict[str, Any] = {}
        for evidence_key in (
            "doklad_vzdelani",
            "delka_praxe",
            "lekar_posudek",
            "pisemna_body_dosazene",
            "pisemna_body_max",
            "spravne_odpovedi",
            "celkem_otazek",
            "arch_vahy",
            "arch_verze",
            "arch_varianta",
            "arch_manifest_sha256",
            "ustni_vyhovujici",
            "ustni_celkem",
            "ustni_skore_pct",
            "predchozi_neuspech_datum",
            "datum_vydani",
            "datum_dotisku",
        ):
            if draft_protocol.get(evidence_key) is not None:
                shared_commission_evidence[evidence_key] = draft_protocol[evidence_key]

        osv_payload = {
            **base_payload,
            "predseda": draft_protocol["predseda"],
            "clen_1": draft_protocol["clen_1"],
            "clen_2": draft_protocol["clen_2"],
            "predpoklad_vzdelani": draft_protocol["predpoklad_vzdelani"],
            "predpoklad_praxe": draft_protocol["predpoklad_praxe"],
            "predpoklad_zdravotni": draft_protocol["predpoklad_zdravotni"],
            "ustni_okruhy": draft_protocol["ustni_okruhy"] or list(DEFAULT_USTNI_OKRUHY),
            "ustni_vysledek": verified_oral_summary,
            "ustni_hodnoceni": verified_oral_detail,
            "celkovy_vyrok": draft_protocol["celkovy_vyrok"],
            "overil_komisar": draft_protocol["overil_komisar"],
            **shared_commission_evidence,
        }
        osv_ctx = akademie_doklady.build_document_context(
            osv_payload,
            template_kind="osvedceni",
            qr_svg_path=qr_svg_path,
        )

        prot_payload: dict[str, Any] = {
            **base_payload,
            "cislo_protokolu": draft_protocol["cislo_protokolu"],
            "predseda": draft_protocol["predseda"],
            "clen_1": draft_protocol["clen_1"],
            "clen_2": draft_protocol["clen_2"],
            "predpoklad_vzdelani": draft_protocol["predpoklad_vzdelani"],
            "predpoklad_praxe": draft_protocol["predpoklad_praxe"],
            "predpoklad_zdravotni": draft_protocol["predpoklad_zdravotni"],
            "ustni_okruhy": draft_protocol["ustni_okruhy"] or list(DEFAULT_USTNI_OKRUHY),
            "ustni_vysledek": verified_oral_summary,
            "ustni_hodnoceni": verified_oral_detail,
            "celkovy_vyrok": draft_protocol["celkovy_vyrok"],
            "overil_komisar": draft_protocol["overil_komisar"],
            **shared_commission_evidence,
        }
        prot_ctx = akademie_doklady.build_document_context(
            prot_payload,
            template_kind="protokol",
        )
        primary_ctx = osv_ctx
        contexts_to_render.append(("osvedceni", "osvedceni_zpusobilost.typ", "osvedceni.pdf", osv_ctx))
        contexts_to_render.append(("protokol_komise", "protokol_komise.typ", "protokol_komise.pdf", prot_ctx))
    else:
        skolitel = (_normalize_optional_text(getattr(args, "skolitel", None)) or DEFAULT_SKOLITEL).strip()
        verdict_val = _normalize_verdict(getattr(args, "celkovy_vyrok", None))
        overil_val = _normalize_optional_text(getattr(args, "overil_komisar", None))
        if overil_val is not None and not _is_authorized_examiner(overil_val, (skolitel,)):
            raise ValueError(f"Hodnotitel '{overil_val}' neodpovídá pověřenému školiteli '{skolitel}'.")
        if verdict_val == "PROSPĚL" and raw_score < PASSING_SCORE_PCT:
            raise ValueError(
                f"Nelze vystavit kladný zápis poučení (PROSPĚL) při skóre {raw_score} % pod hranicí {PASSING_SCORE_PCT:.0f} %."
            )
        if draft_only:
            pouceni_missing: list[str] = []
            if verdict_val is None:
                pouceni_missing.append("celkovy_vyrok")
            pouceni_failed: list[str] = []
            if raw_score < PASSING_SCORE_PCT:
                pouceni_failed.append("pisemny_test")
            if verdict_val == "NEPROSPĚL":
                pouceni_failed.append("celkovy_vyrok")
            can_issue = (not pouceni_failed) and (not pouceni_missing) and verdict_val == "PROSPĚL"
            pouceni_draft = {
                **base_payload,
                "cislo_zapisu": cislo_osvedceni,
                "skolitel": skolitel,
                "celkovy_vyrok": verdict_val,
                "overil_komisar": overil_val,
                "platnost_do": (
                    akademie_doklady.parse_iso_date(args.platnost_do, "platnost_do").isoformat()
                    if (can_issue and args.platnost_do)
                    else (akademie_doklady.add_three_years(exam_date).isoformat() if can_issue else None)
                ),
                "stav_navrhu": "neprospel" if pouceni_failed else ("pripraven_k_podpisu" if can_issue else "ceka_na_podklady_komise"),
                "muze_vydat_osvedceni": can_issue,
                "chybejici_podklady": pouceni_missing,
                "nesplnene_podminky": pouceni_failed,
            }
            return {
                "command": "propose-certificate",
                "status": "draft",
                "dry_run": True,
                "draft_only": True,
                "course": course,
                "druh": druh,
                "spis": spis,
                "cislo_osvedceni": cislo_osvedceni,
                "ucastnik_kod": ucastnik_kod,
                "provedeno": provedeno_iso,
                "platnost_do": pouceni_draft["platnost_do"],
                "skore_pct": raw_score,
                "stav": pouceni_draft["stav_navrhu"],
                "muze_vydat_osvedceni": can_issue,
                "chybejici_podklady": pouceni_missing,
                "nesplnene_podminky": pouceni_failed,
                "draft_protocol": pouceni_draft,
                "planned_pdfs": {},
                "pdf_paths": {},
                "sha256": {},
                "approval_id": None,
                "lhutnik_recorded": False,
                "lhutnik_row": None,
                "stream_recorded": False,
                "search_index_refreshed": False,
            }
        if verdict_val != "PROSPĚL":
            raise ValueError(
                "Pro vydání zápisu o poučení je vyžadován explicitní kladný výrok školitele (--celkovy-vyrok PROSPĚL)."
            )
        zapis_payload = {
            **base_payload,
            "cislo_zapisu": cislo_osvedceni,
            "skolitel": skolitel,
            "celkovy_vyrok": verdict_val,
        }
        zapis_ctx = akademie_doklady.build_document_context(
            zapis_payload,
            template_kind="zapis",
            qr_svg_path=qr_svg_path,
        )
        primary_ctx = zapis_ctx
        contexts_to_render.append(("zapis_pouceni", "zapis_pouceni.typ", "zapis_pouceni.pdf", zapis_ctx))

    pdf_paths: dict[str, str] = {}
    sha256_map: dict[str, str] = {}
    planned_pdfs = {key: str((out_dir / filename).resolve()) for key, _, filename, _ in contexts_to_render}

    # Pre-flight ověření Moodle identity a mdl_customcert_issues.code PŘED vysázením PDF i vedlejšími zápisy!
    # Nikdy nepředávat firemní evidenční kód (POL-AK-...) jako Moodle customcert_issues.code!
    prepared_moodle_payload: dict[str, Any] | None = None
    if getattr(args, "publish_moodle", False) and druh in ("elektrotechnik", "vedouci") and draft_protocol is not None:
        explicit_issue_code = _normalize_optional_text(getattr(args, "moodle_issue_code", None))
        eff_moodle_userid = getattr(args, "moodle_userid", None)
        eff_moodle_email = _normalize_optional_text(getattr(args, "participant_email", None))
        eff_moodle_username = _normalize_optional_text(getattr(args, "moodle_username", None))
        resolved_issue_code = explicit_issue_code

        if not args.dry_run:
            resolved_id = resolve_moodle_protocol_identity(
                {
                    "course_code": course,
                    "moodle_userid": eff_moodle_userid,
                    "moodle_username": eff_moodle_username,
                    "participant_email": eff_moodle_email,
                    "ucastnik_kod": ucastnik_kod,
                    "overeni_kod": explicit_issue_code,
                },
                moodle_container=getattr(args, "moodle_container", DEFAULT_MOODLE_CONTAINER),
                helper_path=getattr(args, "helper_path", DEFAULT_MOODLE_PROTOCOL_HELPER),
            )
            eff_moodle_userid = int(resolved_id["userid"])
            resolved_email_val = _normalize_optional_text(resolved_id.get("user_email"))
            if resolved_email_val:
                if eff_moodle_email and eff_moodle_email.lower() != resolved_email_val.lower():
                    raise ValueError(
                        f"Rozpor mezi zadaným e-mailem '{eff_moodle_email}' a Moodle účtem '{resolved_email_val}'."
                    )
                eff_moodle_email = resolved_email_val.lower()
            if not resolved_issue_code:
                cert_codes = [str(c).strip() for c in (resolved_id.get("cert_codes") or []) if str(c).strip()]
                if len(cert_codes) == 1:
                    resolved_issue_code = cert_codes[0]
                elif len(cert_codes) == 0:
                    raise ValueError(
                        f"Student (Moodle userid={eff_moodle_userid}) nemá v kurzu {course} vydaný záznam "
                        "v mdl_customcert_issues — publikace do Moodle odmítnuta před vysázením "
                        "(zadejte --moodle-issue-code nebo nejprve vygenerujte záznam v Moodle)."
                    )
                else:
                    raise ValueError(
                        f"Student (Moodle userid={eff_moodle_userid}) má v kurzu {course} více záznamů "
                        f"v mdl_customcert_issues ({', '.join(cert_codes)}) — zadejte jednoznačný --moodle-issue-code."
                    )
            # Ověřit 1:1 vazbu mdl_user.email <-> ucastnik_kod v PG / attempts-store PŘED vysázením PDF a před zápisem!
            pg_bind_prop = validate_pg_identity_binding(
                participant_email=eff_moodle_email or "",
                ucastnik_kod=ucastnik_kod,
                vm=args.postgres_vm,
                schema=getattr(args, "attempts_schema", DEFAULT_ATTEMPTS_SCHEMA),
                attempts_store_path=getattr(args, "attempts_store", None),
            )
            # Ověření 15denního odstupu i přes vyřešený Moodle e-mail + známé ucastnik_kod PŘED vysázením!
            lookup_emails = {e.lower() for e in (eff_moodle_email, pg_bind_prop.get("participant_email")) if e}
            lookup_ucs = {
                str(u).strip()
                for u in [
                    ucastnik_kod,
                    pg_bind_prop.get("ucastnik_kod"),
                    resolved_id.get("ucastnik_kod"),
                    *(resolved_id.get("known_ucastnik_kody") or []),
                ]
                if str(u or "").strip()
            }
            prior_moodle_fails: list[dict[str, Any]] = []
            for em_q in sorted(lookup_emails):
                prior_moodle_fails.extend(
                    load_authoritative_failed_attempts(
                        course_code=course,
                        participant_email=em_q,
                        vm=args.postgres_vm,
                        schema=getattr(args, "attempts_schema", DEFAULT_ATTEMPTS_SCHEMA),
                        attempts_store_path=getattr(args, "attempts_store", None),
                    )
                )
            for uc_q in sorted(lookup_ucs):
                prior_moodle_fails.extend(
                    load_authoritative_failed_attempts(
                        course_code=course,
                        ucastnik_kod=uc_q,
                        vm=args.postgres_vm,
                        schema=getattr(args, "attempts_schema", DEFAULT_ATTEMPTS_SCHEMA),
                        attempts_store_path=getattr(args, "attempts_store", None),
                    )
                )
            if prior_moodle_fails:
                exam_dt_chk = akademie_doklady.parse_iso_date(str(draft_protocol["provedeno"]), "provedeno")
                akademie_doklady._validate_retest_cooldown(
                    {
                        "predchozi_pokusy": [
                            {"datum": str(r.get("failed_exam_date")), "celkovy_vyrok": "NEPROSPĚL"}
                            for r in prior_moodle_fails
                            if r.get("failed_exam_date")
                        ]
                    },
                    exam_dt_chk,
                )

        prepared_moodle_payload = build_moodle_commission_protocol_payload(
            course_code=course,
            cislo_protokolu=str(draft_protocol["cislo_protokolu"]),
            provedeno=str(draft_protocol["provedeno"]),
            celkovy_vyrok=str(draft_protocol["celkovy_vyrok"]),
            skore_pct=float(draft_protocol["skore_pct"]),
            spravne_odpovedi=draft_protocol.get("spravne_odpovedi"),
            celkem_otazek=draft_protocol.get("celkem_otazek"),
            pisemna_body_dosazene=draft_protocol.get("pisemna_body_dosazene"),
            pisemna_body_max=draft_protocol.get("pisemna_body_max"),
            ustni_vyhovujici=draft_protocol.get("ustni_vyhovujici"),
            ustni_celkem=draft_protocol.get("ustni_celkem"),
            ustni_skore_pct=draft_protocol.get("ustni_skore_pct"),
            oral_passed=True,
            overil_komisar=draft_protocol.get("overil_komisar"),
            datum_prvniho_vydani=draft_protocol.get("datum_prvniho_vydani"),
            datum_dotisku=draft_protocol.get("datum_dotisku"),
            overeni_kod=resolved_issue_code,
            moodle_userid=eff_moodle_userid,
            participant_email=eff_moodle_email,
            moodle_username=eff_moodle_username,
            ucastnik_kod=ucastnik_kod,
            spis=spis,
        )

    if not args.dry_run:
        for key, tpl_name, filename, ctx in contexts_to_render:
            rendered_path, digest = render_typst_in_reditelstvi(
                tpl_name,
                ctx,
                out_dir / filename,
                vm=args.typst_vm,
                remote_typst_bin=args.remote_typst_bin,
            )
            pdf_paths[key] = str(rendered_path)
            sha256_map[key] = digest

    stav = "ceka_decisions" if args.submit_decisions else "platne"
    approval_id: str | None = None
    if args.submit_decisions and not args.dry_run:
        creds = load_credentials(resolve_creds_path(args.creds_file))
        approval_id = submit_certificate_decision(
            creds,
            course=course,
            druh=druh,
            spis=spis,
            cislo_osvedceni=cislo_osvedceni,
            overeni_kod=primary_ctx["overeni_kod"],
            overeni_url=primary_ctx["overeni_url"],
            ucastnik_kod=ucastnik_kod,
            provedeno=primary_ctx["provedeno"],
            platnost_do=primary_ctx["platnost_do"],
            skore_pct=primary_ctx["skore_pct"],
            sha256_map=sha256_map,
        )

    lhutnik_recorded = False
    stream_recorded = False
    search_index_refreshed = False
    lhutnik_row: dict[str, Any] | None = None

    if args.record_lhutnik and not args.dry_run:
        lhutnik_row = record_in_lhutnik_db(
            spis=spis,
            druh=druh,
            ucastnik_kod=ucastnik_kod,
            cislo_osvedceni=cislo_osvedceni,
            overeni_kod=primary_ctx["overeni_kod"],
            kurz_kod=course,
            skore_pct=primary_ctx["skore_pct"],
            stav=stav,
            provedeno=primary_ctx["provedeno"],
            platnost_do=primary_ctx["platnost_do"],
            approval_id=approval_id,
            vm=args.postgres_vm,
        )
        lhutnik_recorded = True
        record_stream_and_refresh_index(
            metadata_sock=args.metadata_sock,
            spis=spis,
            course=course,
            druh=druh,
            cislo_osvedceni=cislo_osvedceni,
            overeni_kod=primary_ctx["overeni_kod"],
            overeni_url=primary_ctx["overeni_url"],
            ucastnik_kod=ucastnik_kod,
            provedeno=primary_ctx["provedeno"],
            platnost_do=primary_ctx["platnost_do"],
            skore_pct=primary_ctx["skore_pct"],
            stav=stav,
            approval_id=approval_id,
            sha256_map=sha256_map,
        )
        stream_recorded = True
        search_index_refreshed = True

    moodle_published = False
    moodle_publish_result: dict[str, Any] | None = None
    if prepared_moodle_payload is not None:
        moodle_publish_result = publish_commission_protocol_to_moodle(
            prepared_moodle_payload,
            moodle_container=getattr(args, "moodle_container", DEFAULT_MOODLE_CONTAINER),
            helper_path=getattr(args, "helper_path", DEFAULT_MOODLE_PROTOCOL_HELPER),
            dry_run=bool(args.dry_run),
        )
        moodle_published = not bool(args.dry_run)

    return {
        "command": "propose-certificate",
        "status": "ok",
        "dry_run": bool(args.dry_run),
        "course": course,
        "druh": druh,
        "spis": spis,
        "cislo_osvedceni": cislo_osvedceni,
        "ucastnik_kod": ucastnik_kod,
        "provedeno": primary_ctx["provedeno"],
        "platnost_do": primary_ctx["platnost_do"],
        "skore_pct": primary_ctx["skore_pct"],
        "stav": stav,
        "overeni_kod": primary_ctx["overeni_kod"],
        "overeni_url": primary_ctx["overeni_url"],
        "qr_svg_path": str(qr_svg_path.resolve()) if qr_svg_path else None,
        "planned_pdfs": planned_pdfs,
        "pdf_paths": pdf_paths,
        "sha256": sha256_map,
        "draft_protocol": draft_protocol,
        "approval_id": approval_id,
        "lhutnik_recorded": lhutnik_recorded,
        "lhutnik_row": lhutnik_row,
        "stream_recorded": stream_recorded,
        "search_index_refreshed": search_index_refreshed,
        "moodle_published": moodle_published,
        "moodle_publish_result": moodle_publish_result,
    }


def build_moodle_commission_protocol_payload(
    *,
    course_code: str,
    cislo_protokolu: str,
    provedeno: str,
    celkovy_vyrok: str,
    skore_pct: float | int,
    spravne_odpovedi: int | None = None,
    celkem_otazek: int | None = None,
    pisemna_body_dosazene: float | int | None = None,
    pisemna_body_max: float | int | None = None,
    ustni_vyhovujici: int | None = None,
    ustni_celkem: int | None = None,
    ustni_skore_pct: float | int | None = None,
    oral_passed: bool | None = None,
    overil_komisar: str | None = None,
    datum_prvniho_vydani: str | None = None,
    datum_dotisku: str | None = None,
    overeni_kod: str | None = None,
    moodle_userid: int | None = None,
    participant_email: str | None = None,
    moodle_username: str | None = None,
    ucastnik_kod: str | None = None,
    spis: str | None = None,
    allow_supersede: bool = False,
    supersede_reason: str | None = None,
) -> dict[str, Any]:
    """Sestaví a deterministicky validuje uzavřený komisionální protokol k zápisu do Moodle."""
    cc = str(course_code or "").strip().upper()
    if cc not in COURSE_CONFIG or not COURSE_CONFIG[cc].get("requires_in_person_exam"):
        raise ValueError(f"Protokol komise lze publikovat jen pro komisionální kurz (E2A/VED), nikoli {course_code!r}.")
    proto_no = str(cislo_protokolu or "").strip()
    if not proto_no:
        raise ValueError("Chybí číslo komisionálního protokolu (cislo_protokolu).")
    exam_date = akademie_doklady.parse_iso_date(provedeno, "provedeno")
    verdict = _normalize_verdict(celkovy_vyrok)
    if verdict not in ("PROSPĚL", "NEPROSPĚL"):
        raise ValueError(f"Neplatný celkový výrok komise: {celkovy_vyrok!r}.")
    examiner_val = _normalize_optional_text(overil_komisar)
    if examiner_val is None:
        raise ValueError(
            "Uzavřený komisionální protokol k publikaci do Moodle vyžaduje explicitního hodnotitele ('overil_komisar')."
        )

    issue_date, reprint_date, _ = akademie_doklady._resolve_issue_and_reprint_dates(
        {
            "datum_prvniho_vydani": datum_prvniho_vydani,
            "datum_dotisku": datum_dotisku,
        },
        exam_date,
    )

    score_payload: dict[str, Any] = {"skore_pct": skore_pct}
    if spravne_odpovedi is not None:
        score_payload["spravne_odpovedi"] = spravne_odpovedi
    if celkem_otazek is not None:
        score_payload["celkem_otazek"] = celkem_otazek
    if pisemna_body_dosazene is not None:
        score_payload["pisemna_body_dosazene"] = pisemna_body_dosazene
    if pisemna_body_max is not None:
        score_payload["pisemna_body_max"] = pisemna_body_max
    if any(k in score_payload for k in ("spravne_odpovedi", "celkem_otazek", "pisemna_body_dosazene", "pisemna_body_max")):
        resolved_written = akademie_doklady._resolve_written_score(score_payload, template_kind="protokol")
    else:
        pct_val = float(skore_pct)
        if pct_val < 0.0 or pct_val > 100.0:
            raise ValueError(f"Neplatné písemné skóre: {pct_val}")
        resolved_written = {"skore_pct": pct_val}

    oral_payload: dict[str, Any] = {}
    if ustni_vyhovujici is not None:
        oral_payload["ustni_vyhovujici"] = ustni_vyhovujici
    if ustni_celkem is not None:
        oral_payload["ustni_celkem"] = ustni_celkem
    if ustni_skore_pct is not None:
        oral_payload["ustni_skore_pct"] = ustni_skore_pct
    oral_section = akademie_doklady._validate_oral_section(oral_payload, require_okruhy=False)
    eff_oral_pct = oral_section["ustni_skore_pct"]

    written_count_pct = resolved_written.get("pisemna_spravne_pct")
    written_ok = (
        float(resolved_written["skore_pct"]) >= PASSING_SCORE_PCT
        and (written_count_pct is None or float(written_count_pct) >= PASSING_SCORE_PCT)
    )
    if verdict == "PROSPĚL":
        if not written_ok:
            raise ValueError("Nelze publikovat kladný protokol PROSPĚL při písemné části pod 80 %.")
        if eff_oral_pct is None or float(eff_oral_pct) < PASSING_SCORE_PCT:
            raise ValueError("Nelze publikovat kladný protokol PROSPĚL bez doloženého ústního skóre >= 80 %.")
        if oral_passed is not True:
            raise ValueError(
                "Nelze publikovat kladný protokol PROSPĚL bez výslovného potvrzení úspěšnosti ústní části (oral_passed=True)."
            )
        eff_oral_passed = True
    else:
        eff_oral_passed = bool(oral_passed) if oral_passed is not None else False
        if not written_ok or (eff_oral_pct is not None and float(eff_oral_pct) < PASSING_SCORE_PCT):
            eff_oral_passed = False

    if allow_supersede and not _normalize_optional_text(supersede_reason):
        raise ValueError("Řízený opravný/storno přepis (--allow-supersede) vyžaduje neprázdný důvod (--supersede-reason).")

    if not any([
        _normalize_optional_text(overeni_kod),
        moodle_userid is not None,
        _normalize_optional_text(participant_email),
        _normalize_optional_text(moodle_username),
    ]):
        raise ValueError(
            "Pro publikaci protokolu do Moodle musí být zadán alespoň jeden cílový identifikátor "
            "(overeni_kod, moodle_userid, participant_email nebo moodle_username)."
        )

    out: dict[str, Any] = {
        "course_code": cc,
        "cislo_protokolu": proto_no,
        "provedeno": exam_date.isoformat(),
        "celkovy_vyrok": verdict,
        "skore_pct": resolved_written["skore_pct"],
        "oral_passed": eff_oral_passed,
        "overil_komisar": examiner_val,
    }
    if allow_supersede:
        out["allow_supersede"] = True
        out["supersede_reason"] = _normalize_optional_text(supersede_reason)
    if datum_prvniho_vydani is not None and str(datum_prvniho_vydani).strip():
        out["datum_prvniho_vydani"] = issue_date.isoformat()
    if reprint_date is not None:
        out["datum_dotisku"] = reprint_date.isoformat()
        out["je_dotisk"] = True
    for key in ("spravne_odpovedi", "celkem_otazek", "pisemna_body_dosazene", "pisemna_body_max"):
        if key in resolved_written and resolved_written[key] is not None:
            out[key] = resolved_written[key]
    if oral_section["ustni_vyhovujici"] is not None and oral_section["ustni_celkem"] is not None:
        out["ustni_vyhovujici"] = oral_section["ustni_vyhovujici"]
        out["ustni_celkem"] = oral_section["ustni_celkem"]
    if eff_oral_pct is not None:
        out["ustni_skore_pct"] = eff_oral_pct
    if _normalize_optional_text(overil_komisar):
        out["overil_komisar"] = _normalize_optional_text(overil_komisar)
    if _normalize_optional_text(overeni_kod):
        out["overeni_kod"] = _normalize_optional_text(overeni_kod)
    if moodle_userid is not None:
        out["moodle_userid"] = int(moodle_userid)
    if _normalize_optional_text(participant_email):
        out["participant_email"] = _normalize_optional_text(participant_email).lower()
    if _normalize_optional_text(moodle_username):
        out["moodle_username"] = _normalize_optional_text(moodle_username)
    if _normalize_optional_text(ucastnik_kod):
        out["ucastnik_kod"] = _normalize_optional_text(ucastnik_kod)
    if _normalize_optional_text(spis):
        out["spis"] = _normalize_optional_text(spis)
    return out


def resolve_moodle_protocol_identity(
    identity_payload: Mapping[str, Any],
    *,
    moodle_container: str = DEFAULT_MOODLE_CONTAINER,
    helper_path: str = DEFAULT_MOODLE_PROTOCOL_HELPER,
) -> dict[str, Any]:
    """Read-only vyřešení kanonické identity studenta v Moodle (--resolve-identity, 0 zápisů, fail-closed)."""
    req: dict[str, Any] = {
        "course_code": str(identity_payload.get("course_code") or "").strip().upper(),
        "resolve_identity_only": True,
    }
    for k in ("moodle_userid", "moodle_username", "participant_email", "overeni_kod", "ucastnik_kod"):
        val = identity_payload.get(k)
        if val is not None and str(val).strip() != "":
            req[k] = int(val) if k == "moodle_userid" else str(val).strip()
    cmd = ["incus", "exec", "-T", moodle_container, "--", "php", helper_path, "--resolve-identity"]
    done = subprocess.run(
        cmd,
        input=json.dumps(req, ensure_ascii=False) + "\n",
        capture_output=True,
        text=True,
        timeout=60,
    )
    if done.returncode != 0:
        raise RuntimeError(
            f"Ověření identity studenta v Moodle selhalo (rc={done.returncode}): "
            f"{(done.stderr or done.stdout).strip()}"
        )
    out_line = next((ln.strip() for ln in reversed(done.stdout.splitlines()) if ln.strip().startswith("{")), "")
    if not out_line:
        raise RuntimeError(f"Pomocný skript Moodle (--resolve-identity) nevrátil platný JSON: {done.stdout.strip()}")
    parsed = json.loads(out_line)
    if not isinstance(parsed, dict) or parsed.get("status") != "ok" or not parsed.get("userid"):
        raise RuntimeError(f"Neplatná odpověď Moodle (--resolve-identity): {out_line}")
    return parsed


def restore_moodle_protocol_snapshot(
    snapshot: Mapping[str, Any] | None,
    *,
    moodle_container: str = DEFAULT_MOODLE_CONTAINER,
    helper_path: str = DEFAULT_MOODLE_PROTOCOL_HELPER,
) -> dict[str, Any]:
    """Kompenzační obnova předchozího stavu klíčů Moodle při selhání navazujícího zápisu v PG."""
    if not isinstance(snapshot, Mapping) or not snapshot:
        return {"status": "skipped"}
    cmd = ["incus", "exec", "-T", moodle_container, "--", "php", helper_path, "--restore-snapshot"]
    done = subprocess.run(
        cmd,
        input=json.dumps({"restore_snapshot_only": True, "snapshot": dict(snapshot)}, ensure_ascii=False) + "\n",
        capture_output=True,
        text=True,
        timeout=60,
    )
    if done.returncode != 0:
        raise RuntimeError(
            f"Kompenzační obnova Moodle snapshotu selhala (rc={done.returncode}): {(done.stderr or done.stdout).strip()}"
        )
    out_line = next((ln.strip() for ln in reversed(done.stdout.splitlines()) if ln.strip().startswith("{")), "{}")
    return json.loads(out_line) if out_line else {"status": "restored"}


def publish_commission_protocol_to_moodle(
    protocol_payload: Mapping[str, Any],
    *,
    moodle_container: str = DEFAULT_MOODLE_CONTAINER,
    helper_path: str = DEFAULT_MOODLE_PROTOCOL_HELPER,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Bezpečně zapíše validovaný uzavřený komisionální protokol do Moodle (STDIN JSON -> polarita-zapis-protokol.php)."""
    validated = build_moodle_commission_protocol_payload(
        course_code=str(protocol_payload.get("course_code") or ""),
        cislo_protokolu=str(protocol_payload.get("cislo_protokolu") or ""),
        provedeno=str(protocol_payload.get("provedeno") or ""),
        celkovy_vyrok=str(protocol_payload.get("celkovy_vyrok") or ""),
        skore_pct=protocol_payload.get("skore_pct"),  # type: ignore[arg-type]
        spravne_odpovedi=protocol_payload.get("spravne_odpovedi"),
        celkem_otazek=protocol_payload.get("celkem_otazek"),
        pisemna_body_dosazene=protocol_payload.get("pisemna_body_dosazene"),
        pisemna_body_max=protocol_payload.get("pisemna_body_max"),
        ustni_vyhovujici=protocol_payload.get("ustni_vyhovujici"),
        ustni_celkem=protocol_payload.get("ustni_celkem"),
        ustni_skore_pct=protocol_payload.get("ustni_skore_pct"),
        oral_passed=protocol_payload.get("oral_passed"),
        overil_komisar=protocol_payload.get("overil_komisar"),
        datum_prvniho_vydani=protocol_payload.get("datum_prvniho_vydani"),
        datum_dotisku=protocol_payload.get("datum_dotisku"),
        overeni_kod=protocol_payload.get("overeni_kod"),
        moodle_userid=protocol_payload.get("moodle_userid"),
        participant_email=protocol_payload.get("participant_email"),
        moodle_username=protocol_payload.get("moodle_username"),
        ucastnik_kod=protocol_payload.get("ucastnik_kod"),
        spis=protocol_payload.get("spis"),
        allow_supersede=bool(protocol_payload.get("allow_supersede", False)),
        supersede_reason=protocol_payload.get("supersede_reason"),
    )
    if dry_run:
        return {
            "status": "dry_run",
            "moodle_container": moodle_container,
            "helper_path": helper_path,
            "payload": validated,
        }
    cmd = ["incus", "exec", "-T", moodle_container, "--", "php", helper_path]
    done = subprocess.run(
        cmd,
        input=json.dumps(validated, ensure_ascii=False) + "\n",
        capture_output=True,
        text=True,
        timeout=60,
    )
    if done.returncode != 0:
        raise RuntimeError(
            f"Zápis komisionálního protokolu do Moodle selhal (rc={done.returncode}): "
            f"{(done.stderr or done.stdout).strip()}"
        )
    out_line = next((ln.strip() for ln in reversed(done.stdout.splitlines()) if ln.strip().startswith("{")), "")
    if not out_line:
        raise RuntimeError(f"Pomocný skript Moodle nevrátil platný JSON výstup: {done.stdout.strip()}")
    return json.loads(out_line)


def handle_publish_protocol(args: argparse.Namespace) -> dict[str, Any]:
    oral_passed_arg: bool | None = None
    if getattr(args, "oral_passed", None) is not None:
        oral_passed_arg = _parse_optional_bool_flag(args.oral_passed, "oral_passed")
    payload = build_moodle_commission_protocol_payload(
        course_code=args.course,
        cislo_protokolu=args.cislo_protokolu,
        provedeno=args.provedeno,
        celkovy_vyrok=args.celkovy_vyrok,
        skore_pct=args.skore_pct,
        spravne_odpovedi=args.spravne_odpovedi,
        celkem_otazek=args.celkem_otazek,
        pisemna_body_dosazene=args.body_dosazene,
        pisemna_body_max=args.body_max,
        ustni_vyhovujici=args.ustni_vyhovujici,
        ustni_celkem=args.ustni_celkem,
        ustni_skore_pct=args.ustni_skore_pct,
        oral_passed=oral_passed_arg,
        overil_komisar=args.overil_komisar,
        datum_prvniho_vydani=args.datum_prvniho_vydani,
        datum_dotisku=args.datum_dotisku,
        overeni_kod=args.overeni_kod,
        moodle_userid=args.moodle_userid,
        participant_email=args.participant_email,
        moodle_username=args.moodle_username,
        ucastnik_kod=args.ucastnik_kod,
        spis=args.spis,
        allow_supersede=bool(getattr(args, "allow_supersede", False)),
        supersede_reason=getattr(args, "supersede_reason", None),
    )

    # Read-only vyřešení skutečné identity studenta z Moodle PŘED kontrolou 15denního odstupu i před zápisem!
    resolved_identity: dict[str, Any] | None = None
    if not args.dry_run:
        resolved_identity = resolve_moodle_protocol_identity(
            payload,
            moodle_container=args.moodle_container,
            helper_path=args.helper_path,
        )
        res_email = str(resolved_identity.get("user_email") or "").strip().lower()
        res_uc = str(resolved_identity.get("ucastnik_kod") or "").strip()
        res_known_ucs = [str(x).strip() for x in (resolved_identity.get("known_ucastnik_kody") or []) if str(x).strip()]
        req_email = str(payload.get("participant_email") or "").strip().lower()
        req_uc = str(payload.get("ucastnik_kod") or "").strip()
        if req_email and res_email and req_email != res_email:
            raise ValueError(
                f"Rozpor mezi zadaným e-mailem '{req_email}' a skutečným Moodle e-mailem '{res_email}'."
            )
        if req_uc:
            for kuc in res_known_ucs:
                if kuc.lower() != req_uc.lower():
                    raise ValueError(
                        f"Rozpor mezi zadaným ucastnik_kod '{req_uc}' a dříve evidovaným kódem '{kuc}' v Moodle."
                    )
        payload["moodle_userid"] = int(resolved_identity["userid"])
        if res_email:
            payload["participant_email"] = res_email
        if not req_uc and res_uc:
            payload["ucastnik_kod"] = res_uc

    # Závazná 1:1 validace vazby participant_email <-> ucastnik_kod v PG / attempts-store PŘED zápisem do Moodle
    # pro PROSPĚL i NEPROSPĚL (překlep v ucastnik_kod -> 0 změn v Moodle i PG)!
    pg_binding: dict[str, str] = {"participant_email": "", "ucastnik_kod": ""}
    should_validate_pg_binding = (not args.dry_run) or (
        getattr(args, "attempts_store", None) is not None or getattr(args, "terminy_backend", None) is not None
    )
    if should_validate_pg_binding and (payload.get("participant_email") or payload.get("ucastnik_kod")):
        pg_binding = validate_pg_identity_binding(
            participant_email=str(payload.get("participant_email") or ""),
            ucastnik_kod=str(payload.get("ucastnik_kod") or ""),
            vm=args.postgres_vm,
            schema=args.attempts_schema,
            terminy_backend=getattr(args, "terminy_backend", None),
            attempts_store_path=getattr(args, "attempts_store", None),
        )
        if not payload.get("ucastnik_kod") and pg_binding.get("ucastnik_kod"):
            payload["ucastnik_kod"] = pg_binding["ucastnik_kod"]

    # Předzápisové ověření shody failed_term_id / failed_term_code s datem zkoušky a kurzem PŘED zápisem do Moodle i PG!
    req_ftid = str(getattr(args, "failed_term_id", None) or "").strip()
    req_ftcode = str(getattr(args, "failed_term_code", None) or "").strip()
    if (req_ftid or req_ftcode) and (
        (not args.dry_run and getattr(args, "attempts_store", None) is None)
        or getattr(args, "terminy_backend", None) is not None
    ):
        validate_pg_failed_term_match(
            course_code=payload["course_code"],
            failed_exam_date=payload["provedeno"],
            failed_term_id=req_ftid,
            failed_term_code=req_ftcode,
            vm=args.postgres_vm,
            schema=args.attempts_schema,
            terminy_backend=getattr(args, "terminy_backend", None),
        )

    # Povinná kontrola 15denního odstupu proti autoritativní historii (PG / attempts-store) PŘED publikací PROSPĚL (fail-closed!).
    # Nikdy neoznačovat history_checked=True bez skutečné vyřešené identity studenta!
    history_checked = False
    if payload["celkovy_vyrok"] == "PROSPĚL":
        lookup_emails: list[str] = []
        lookup_ucs: list[str] = []
        for em_cand in (
            payload.get("participant_email"),
            resolved_identity.get("user_email") if resolved_identity else None,
            pg_binding.get("participant_email"),
        ):
            em_norm = str(em_cand or "").strip().lower()
            if em_norm and em_norm not in lookup_emails:
                lookup_emails.append(em_norm)
        raw_ucs = [
            payload.get("ucastnik_kod"),
            pg_binding.get("ucastnik_kod"),
            resolved_identity.get("ucastnik_kod") if resolved_identity else None,
            *((resolved_identity.get("known_ucastnik_kody") or []) if resolved_identity else []),
        ]
        seen_uc_lower: set[str] = set()
        for uc_cand in raw_ucs:
            uc_norm = str(uc_cand or "").strip()
            if uc_norm and uc_norm.lower() not in seen_uc_lower:
                seen_uc_lower.add(uc_norm.lower())
                lookup_ucs.append(uc_norm)

        if not lookup_emails and not lookup_ucs:
            if not args.dry_run:
                raise ValueError(
                    "Nelze ověřit 15denní odstup: pro cílového studenta nebyl zjištěn žádný e-mail ani ucastnik_kod (fail-closed)."
                )
        else:
            prior_fails: list[dict[str, Any]] = []
            seen_fail_keys: set[tuple[str, str]] = set()
            for em_q in lookup_emails:
                for row in load_authoritative_failed_attempts(
                    course_code=payload["course_code"],
                    participant_email=em_q,
                    vm=args.postgres_vm,
                    schema=args.attempts_schema,
                    terminy_backend=getattr(args, "terminy_backend", None),
                    attempts_store_path=getattr(args, "attempts_store", None),
                ):
                    fdt = str(row.get("failed_exam_date") or "").strip()
                    key = (fdt, str(row.get("course_code") or ""))
                    if fdt and key not in seen_fail_keys:
                        seen_fail_keys.add(key)
                        prior_fails.append(row)
            for uc_q in lookup_ucs:
                for row in load_authoritative_failed_attempts(
                    course_code=payload["course_code"],
                    ucastnik_kod=uc_q,
                    vm=args.postgres_vm,
                    schema=args.attempts_schema,
                    terminy_backend=getattr(args, "terminy_backend", None),
                    attempts_store_path=getattr(args, "attempts_store", None),
                ):
                    fdt = str(row.get("failed_exam_date") or "").strip()
                    key = (fdt, str(row.get("course_code") or ""))
                    if fdt and key not in seen_fail_keys:
                        seen_fail_keys.add(key)
                        prior_fails.append(row)
            history_checked = True
            if prior_fails:
                exam_dt = akademie_doklady.parse_iso_date(payload["provedeno"], "provedeno")
                akademie_doklady._validate_retest_cooldown(
                    {
                        "predchozi_pokusy": [
                            {"datum": str(r.get("failed_exam_date")), "celkovy_vyrok": "NEPROSPĚL"}
                            for r in prior_fails
                            if r.get("failed_exam_date")
                        ]
                    },
                    exam_dt,
                )

    # Nejdříve zapiš do Moodle (při odmítnutí neexistujícího uživatele/kódu nebo zastaralého replaye se nic nezapíše do PG!)
    moodle_res = publish_commission_protocol_to_moodle(
        payload,
        moodle_container=args.moodle_container,
        helper_path=args.helper_path,
        dry_run=bool(args.dry_run),
    )

    recorded_failure: dict[str, Any] | None = None
    if payload["celkovy_vyrok"] == "NEPROSPĚL" and not args.dry_run and (
        payload.get("participant_email") or payload.get("ucastnik_kod") or moodle_res.get("user_email")
    ):
        try:
            recorded_failure = record_authoritative_failed_attempt(
                course_code=payload["course_code"],
                failed_exam_date=payload["provedeno"],
                ucastnik_kod=str(payload.get("ucastnik_kod") or ""),
                participant_email=str(payload.get("participant_email") or moodle_res.get("user_email") or ""),
                protocol_no=payload["cislo_protokolu"],
                failed_term_id=str(getattr(args, "failed_term_id", None) or ""),
                failed_term_code=str(getattr(args, "failed_term_code", None) or ""),
                vm=args.postgres_vm,
                schema=args.attempts_schema,
                terminy_backend=getattr(args, "terminy_backend", None),
                attempts_store_path=args.attempts_store,
            )
        except Exception:
            prev_snap = moodle_res.get("previous_snapshot") if isinstance(moodle_res, Mapping) else None
            if isinstance(prev_snap, Mapping) and prev_snap:
                try:
                    restore_moodle_protocol_snapshot(
                        prev_snap,
                        moodle_container=args.moodle_container,
                        helper_path=args.helper_path,
                    )
                except Exception:
                    pass
            raise

    return {
        "command": "publish-protocol",
        "status": "ok" if not args.dry_run else "dry_run",
        "dry_run": bool(args.dry_run),
        "history_checked": history_checked,
        "payload": payload,
        "recorded_failure": recorded_failure,
        "moodle": moodle_res,
    }


def _extract_item_pct(item: Mapping[str, Any]) -> float | None:
    raw = item.get("graderaw")
    gmin = item.get("grademin", 0.0)
    gmax = item.get("grademax", 100.0)
    if raw is not None and gmax is not None and gmin is not None:
        try:
            span = float(gmax) - float(gmin)
            if span > 0:
                return round(((float(raw) - float(gmin)) / span) * 100.0, 2)
        except (TypeError, ValueError):
            pass
    formatted = str(item.get("percentageformatted") or "").strip()
    m = re.search(r"([0-9]+(?:[.,][0-9]+)?)\s*%", formatted)
    if m:
        return round(float(m.group(1).replace(",", ".")), 2)
    return None


def _extract_user_score_pct(usergrade: Mapping[str, Any]) -> float | None:
    items = usergrade.get("gradeitems") or []
    if not isinstance(items, list):
        return None

    for item in items:
        if isinstance(item, Mapping) and item.get("itemtype") == "course":
            pct = _extract_item_pct(item)
            if pct is not None:
                return pct

    quiz_scores = [
        pct
        for item in items
        if isinstance(item, Mapping)
        and (pct := _extract_item_pct(item)) is not None
    ]
    return max(quiz_scores) if quiz_scores else None


def _extract_module_score_pct(usergrade: Mapping[str, Any], itemmodule: str) -> float | None:
    items = usergrade.get("gradeitems") or []
    if not isinstance(items, list):
        return None
    scores = [
        pct
        for item in items
        if isinstance(item, Mapping)
        and str(item.get("itemmodule") or "").strip().lower() == itemmodule
        and (pct := _extract_item_pct(item)) is not None
    ]
    return max(scores) if scores else None


def filter_passing_moodle_users(
    enrolled_users: Sequence[Mapping[str, Any]],
    grades_payload: Mapping[str, Any],
    *,
    min_score_pct: float = PASSING_SCORE_PCT,
    require_in_person: bool = False,
) -> list[dict[str, Any]]:
    users_by_id: dict[int, Mapping[str, Any]] = {}
    for u in enrolled_users:
        if isinstance(u, Mapping) and u.get("id") is not None:
            users_by_id[int(u["id"])] = u

    usergrades = grades_payload.get("usergrades") if isinstance(grades_payload, Mapping) else []
    if not isinstance(usergrades, list):
        usergrades = []

    passing: list[dict[str, Any]] = []
    for ug in usergrades:
        if not isinstance(ug, Mapping) or ug.get("userid") is None:
            continue
        uid = int(ug["userid"])
        online_score = _extract_module_score_pct(ug, "quiz")
        offline_score = _extract_module_score_pct(ug, "offlinequiz")
        if require_in_person:
            if online_score is None or online_score < min_score_pct:
                continue
            if offline_score is None or offline_score < min_score_pct:
                continue
            score = offline_score
        else:
            score = _extract_user_score_pct(ug)
            if score is None or score < min_score_pct:
                continue
        user_meta = users_by_id.get(uid, {})
        roles = [str(r) for r in (user_meta.get("roles") or [])]
        if roles and "student" not in roles and any(r in {"editingteacher", "teacher", "manager"} for r in roles):
            continue
        entry: dict[str, Any] = {
            "user_id": uid,
            "fullname": user_meta.get("fullname") or ug.get("userfullname") or "",
            "email": user_meta.get("email") or "",
            "score_pct": score,
            "roles": roles,
            "lastaccess": user_meta.get("lastaccess"),
        }
        if require_in_person:
            entry["online_score_pct"] = online_score
            entry["offline_score_pct"] = offline_score
        passing.append(entry)
    passing.sort(key=lambda r: (-float(r["score_pct"]), str(r["fullname"]), int(r["user_id"])))
    return passing


def handle_list_passing_moodle(args: argparse.Namespace) -> dict[str, Any]:
    target_shortname = args.course.strip()
    courses = call_brana(
        "moodle",
        "list_courses",
        {},
        agent_id=BRIDGE_AGENT_PID,
        sock_path=args.brana_sock,
    )
    if not isinstance(courses, list):
        raise RuntimeError(f"Neočekávaná odpověď moodle.list_courses: {courses!r}")

    matched = next(
        (c for c in courses if isinstance(c, Mapping) and str(c.get("shortname") or "").strip() == target_shortname),
        None,
    )
    if matched is None:
        raise ValueError(f"Kurz '{target_shortname}' nebyl v Moodle nalezen.")

    course_id = int(matched["id"])
    requires_in_person = bool((COURSE_CONFIG.get(target_shortname.upper()) or {}).get("requires_in_person_exam", False))
    enrolled = call_brana(
        "moodle",
        "list_enrolled_users",
        {"course_id": course_id},
        agent_id=BRIDGE_AGENT_PID,
        sock_path=args.brana_sock,
    )
    grades = call_brana(
        "moodle",
        "get_grades",
        {"course_id": course_id},
        agent_id=BRIDGE_AGENT_PID,
        sock_path=args.brana_sock,
    )
    passing = filter_passing_moodle_users(
        enrolled if isinstance(enrolled, list) else [],
        grades if isinstance(grades, Mapping) else {},
        min_score_pct=float(args.min_score),
        require_in_person=requires_in_person,
    )
    return {
        "command": "list-passing-moodle",
        "status": "ok",
        "course": {
            "id": course_id,
            "shortname": matched.get("shortname"),
            "fullname": matched.get("fullname"),
            "course_url": f"https://akademie.polarita.cz/course/view.php?id={course_id}",
            "requires_in_person_exam": requires_in_person,
        },
        "min_score_pct": float(args.min_score),
        "enrolled_count": len(enrolled) if isinstance(enrolled, list) else 0,
        "passing_count": len(passing),
        "passing_users": passing,
    }


DEFAULT_MOODLE_CONTAINER = os.environ.get("POLARITA_MOODLE_CONTAINER", "akademie-test")
_TIME_FLEX_BRIDGE_RE = re.compile(r"^(\d{1,2})[:.](\d{2})(?::\d{2})?$")
_TERM_UID_MARKER_RE = re.compile(r'data-polarita-external-uid="([^"]+)"')
_TERM_ID_MARKER_RE = re.compile(r'data-polarita-term-id="([^"]+)"')


def format_dynamic_exam_time(
    start_iso: str = "",
    start_time: str = "",
    exam_date: str = "",
) -> tuple[str, str, str, int]:
    """Dynamicky odvodí (HH:MM, H.MM, TZ zkratka, unix timestart) ze záznamu termínu.

    Nikdy nehardcoduje '09:00' ani '9.00'.
    """
    iso_raw = str(start_iso or "").strip()
    dt: datetime | None = None
    if iso_raw:
        dt = datetime.fromisoformat(iso_raw)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=PRAGUE_TZ)
        else:
            dt = dt.astimezone(PRAGUE_TZ)
    else:
        clean_date = str(exam_date or "").strip()
        if not clean_date:
            raise ValueError("Chybí start_iso i exam_date pro výpočet času zkoušky.")
        parsed_d = date.fromisoformat(clean_date)
        raw_t = str(start_time or "").strip()
        m = _TIME_FLEX_BRIDGE_RE.match(raw_t)
        if not m:
            raise ValueError(f"Neplatný čas začátku zkoušky: {raw_t!r}")
        dt = datetime(parsed_d.year, parsed_d.month, parsed_d.day, int(m.group(1)), int(m.group(2)), 0, tzinfo=PRAGUE_TZ)

    hhmm = f"{dt.hour:02d}:{dt.minute:02d}"
    cz_time = f"{dt.hour}.{dt.minute:02d}"
    tz_abbr = dt.tzname() or "CET"
    return hhmm, cz_time, tz_abbr, int(dt.timestamp())


def build_calendar_event_payload(term: Mapping[str, Any]) -> dict[str, Any]:
    """Sestaví autoritativní kalendářovou událost párovanou podle stabilního term_id / external_uid."""
    term_id = str(term.get("term_id") or "").strip()
    if not term_id:
        raise ValueError("Termín musí obsahovat stabilní autoritativní term_id.")
    ext_uid = str(term.get("external_uid") or f"polarita-exam:{term_id}").strip()
    course_code = str(term.get("course_code") or "").strip().upper()
    if not course_code:
        raise ValueError(f"Termín {term_id} musí obsahovat course_code.")
    course_name = str(term.get("course_name") or (COURSE_CONFIG.get(course_code) or {}).get("kurz") or course_code).strip()
    exam_date = str(term.get("exam_date") or term.get("date") or "").strip()
    term_code = str(term.get("term_code") or term.get("code") or "").strip()
    if not term_code:
        raise ValueError(f"Termín {term_id} musí obsahovat kurzově rozlišený term_code.")

    hhmm, cz_time, tz_abbr, timestart = format_dynamic_exam_time(
        start_iso=str(term.get("start_iso") or ""),
        start_time=str(term.get("start_time") or ""),
        exam_date=exam_date,
    )
    if not exam_date:
        exam_date = datetime.fromtimestamp(timestart, tz=PRAGUE_TZ).strftime("%Y-%m-%d")
    duration_minutes = max(60, int(term.get("duration_minutes") or 180))
    capacity = max(1, int(term.get("capacity") or 12))
    location = str(term.get("room") or term.get("location") or "Školicí středisko Polarita s.r.o. (pobočka CZ-101)").strip()

    esc = html_lib.escape
    event_name = f"Prezenční komisionální zkouška — {course_code} ({exam_date}, {hhmm} {tz_abbr})"
    desc_html = (
        f'<div class="polarita-kalendar-termin" '
        f'data-polarita-term-id="{esc(term_id)}" '
        f'data-polarita-external-uid="{esc(ext_uid)}" '
        f'data-polarita-course-code="{esc(course_code)}">'
        f"<p><strong>Program:</strong> {esc(course_name)} (<code>{esc(course_code)}</code>)</p>"
        f"<p><strong>Termín a čas:</strong> {esc(exam_date)}, {esc(hhmm)} {esc(tz_abbr)} "
        f"(začátek v {esc(cz_time)}, trvání {duration_minutes} minut — písemný test arch A/B + "
        f"ústní přezkoušení před 3člennou komisí Polarita s.r.o., kód termínu <code>{esc(term_code)}</code>, "
        f"autorita <code>{esc(term_id)}</code>).</p>"
        f"<p><strong>Místo konání:</strong> {esc(location)}</p>"
        f"<p><strong>Kapacita:</strong> {capacity} účastníků (+ pořadník náhradníků / waitlist pro kurz <code>{esc(course_code)}</code>).</p>"
        f'<p><strong>Rezervace:</strong> Uveďte kód kurzu <code>{esc(course_code)}</code>, '
        f'kód termínu <code>{esc(term_code)}</code> a číslo objednávky na '
        f'<a href="mailto:info@polarita.cz">info@polarita.cz</a> nebo <a href="tel:+420217217314">+420 217 217 314</a>.</p>'
        f"</div>"
    )
    return {
        "term_id": term_id,
        "external_uid": ext_uid,
        "uuid": ext_uid,
        "term_code": term_code,
        "course_code": course_code,
        "course_name": course_name,
        "exam_date": exam_date,
        "start_time": hhmm,
        "start_time_cz": cz_time,
        "tz_abbr": tz_abbr,
        "timestart": timestart,
        "timeduration": duration_minutes * 60,
        "capacity": capacity,
        "location": location,
        "name": event_name,
        "description": desc_html,
        "visible": 1,
    }


def render_student_exam_schedule_html(
    terms: Sequence[Mapping[str, Any]],
    *,
    course_code: str,
    course_name: str = "",
) -> str:
    """Vyrenderuje studentský přehled termínů výhradně z aktivních autoritativních záznamů s dynamickým časem."""
    norm_cc = str(course_code or "").strip().upper()
    active = [
        t for t in terms
        if str(t.get("course_code") or "").strip().upper() == norm_cc
        and str(t.get("status") or "ACTIVE").strip().upper() == "ACTIVE"
    ]
    active.sort(key=lambda t: (str(t.get("exam_date") or ""), str(t.get("start_time") or ""), str(t.get("term_id") or "")))
    esc = html_lib.escape
    c_title = str(course_name or (COURSE_CONFIG.get(norm_cc) or {}).get("kurz") or norm_cc)
    rows_html: list[str] = []
    for t in active:
        hhmm, cz_time, tz_abbr, _ts = format_dynamic_exam_time(
            start_iso=str(t.get("start_iso") or ""),
            start_time=str(t.get("start_time") or ""),
            exam_date=str(t.get("exam_date") or ""),
        )
        t_id = str(t.get("term_id") or "")
        t_code = str(t.get("term_code") or "")
        exam_date = str(t.get("exam_date") or "")
        cap = int(t.get("capacity") or 12)
        loc = str(t.get("room") or t.get("location") or "Školicí středisko Polarita s.r.o. (pobočka CZ-101)")
        rows_html.append(
            f'      <tr data-polarita-term-id="{esc(t_id)}">'
            f"<td><code>{esc(t_code)}</code></td>"
            f"<td>{esc(exam_date)}, {esc(hhmm)} {esc(tz_abbr)} ({esc(cz_time)})</td>"
            f"<td>{cap} míst (+ náhradníci / waitlist)</td>"
            f"<td>{esc(loc)}</td>"
            f"</tr>"
        )
    rows_block = "\n".join(rows_html) if rows_html else '      <tr><td colspan="4">Aktuálně nejsou vypsány žádné aktivní termíny.</td></tr>'
    return (
        f'<div class="polarita-online-priprava-terminy" data-polarita-course-code="{esc(norm_cc)}">\n'
        f"  <h4>Vypsané termíny prezenčních komisionálních zkoušek — {esc(c_title)}</h4>\n"
        f"  <table>\n"
        f"    <thead><tr><th>Kód termínu</th><th>Datum a čas</th><th>Kapacita</th><th>Místo konání</th></tr></thead>\n"
        f"    <tbody>\n{rows_block}\n    </tbody>\n"
        f"  </table>\n"
        f"</div>"
    )


_LEGACY_MOODLE_UID_RE = re.compile(
    r"^polarita-exam:(?:AKAD-E2A-ELEKTRO|AKAD-E2A-VEDOUCI):(?:TERM-(E2A-EL|E2A-VED)-(\d{4}-\d{2}-\d{2})|(EXAM-(?:E2A|VED)-\d{4}-\d{2}-\d{2}))$",
    re.IGNORECASE,
)


def _canonicalize_event_external_uid(raw_uid: str) -> str:
    clean = str(raw_uid or "").strip()
    if not clean:
        return ""
    m_leg = _LEGACY_MOODLE_UID_RE.match(clean)
    if m_leg:
        if m_leg.group(3):
            return f"polarita-exam:{m_leg.group(3).upper()}"
        prefix = "VED" if m_leg.group(1).upper() == "E2A-VED" else "E2A"
        return f"polarita-exam:EXAM-{prefix}-{m_leg.group(2)}"
    return clean


def _extract_event_external_uid(event: Mapping[str, Any]) -> str:
    """Vytáhne stabilní kanonické external_uid z kalendářové události (nikdy nepáruje podle timestart!)."""
    direct = str(event.get("external_uid") or event.get("uuid") or "").strip()
    if direct:
        return _canonicalize_event_external_uid(direct)
    desc = str(event.get("description") or "")
    m_uid = _TERM_UID_MARKER_RE.search(desc)
    if m_uid:
        return _canonicalize_event_external_uid(m_uid.group(1).strip())
    m_tid = _TERM_ID_MARKER_RE.search(desc)
    if m_tid:
        return f"polarita-exam:{m_tid.group(1).strip()}"
    tid = str(event.get("term_id") or "").strip()
    if tid:
        return f"polarita-exam:{tid}"
    return ""


class InMemoryExamCalendarStore:
    """Injektovatelný stavový kalendář Moodle + studentský přehled pro deterministické testy syncu."""

    def __init__(self) -> None:
        self._next_id = 1
        self.events: dict[int, dict[str, Any]] = {}
        self.student_pages: dict[str, str] = {}

    def list_course_events(self, course_code: str) -> list[dict[str, Any]]:
        norm_cc = str(course_code or "").strip().upper()
        out = [
            dict(ev)
            for ev in self.events.values()
            if str(ev.get("course_code") or "").strip().upper() == norm_cc
        ]
        out.sort(key=lambda e: (int(e.get("timestart") or 0), int(e.get("id") or 0)))
        return out

    def create_event(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        ev_id = self._next_id
        self._next_id += 1
        rec = dict(payload)
        rec["id"] = ev_id
        self.events[ev_id] = rec
        return dict(rec)

    def update_event(self, event_id: int, payload: Mapping[str, Any]) -> dict[str, Any]:
        if event_id not in self.events:
            raise KeyError(f"Kalendářová událost {event_id} neexistuje.")
        rec = dict(payload)
        rec["id"] = int(event_id)
        self.events[int(event_id)] = rec
        return dict(rec)

    def delete_event(self, event_id: int) -> bool:
        return self.events.pop(int(event_id), None) is not None

    def set_student_schedule_html(self, course_code: str, html_content: str) -> None:
        self.student_pages[str(course_code or "").strip().upper()] = html_content

    def get_student_schedule_html(self, course_code: str) -> str:
        return self.student_pages.get(str(course_code or "").strip().upper(), "")


def sync_exam_calendar_events(
    authoritative_terms: Sequence[Mapping[str, Any]],
    calendar_store: Any,
    *,
    course_code: str | None = None,
) -> dict[str, Any]:
    """Jediný autoritativní sync termínů zkoušek do kalendáře a studentského přehledu.

    - Páruje události výhradně podle stabilního ``external_uid`` / ``term_id`` (NIKDY podle ``timestart``).
    - Přesunutý termín aktualizuje IN PLACE se skutečným dynamickým časem (např. 13:00 / 13.00).
    - Zrušený nebo odstraněný termín i sirotčí duplicitní záznamy z kalendáře SMAŽE.
    - Synchronně aktualizuje studentský přehled termínů ze stejného zdroje.
    """
    filter_cc = str(course_code or "").strip().upper() or None
    courses_in_scope: set[str] = set()
    if filter_cc:
        courses_in_scope.add(filter_cc)
    for t in authoritative_terms:
        cc = str(t.get("course_code") or "").strip().upper()
        if cc and (filter_cc is None or cc == filter_cc):
            courses_in_scope.add(cc)

    created = 0
    updated = 0
    deleted = 0
    per_course: dict[str, dict[str, Any]] = {}

    for cc in sorted(courses_in_scope):
        course_terms = [
            t for t in authoritative_terms
            if str(t.get("course_code") or "").strip().upper() == cc
        ]
        active_terms = [
            t for t in course_terms
            if str(t.get("status") or "ACTIVE").strip().upper() == "ACTIVE"
        ]
        desired_by_uid: dict[str, dict[str, Any]] = {}
        for t in active_terms:
            ev_payload = build_calendar_event_payload(t)
            desired_by_uid[ev_payload["external_uid"]] = ev_payload

        existing_events = list(calendar_store.list_course_events(cc))
        existing_by_uid: dict[str, list[dict[str, Any]]] = {}
        orphan_ids: list[int] = []
        for ev in existing_events:
            ev_id = int(ev["id"])
            uid = _extract_event_external_uid(ev)
            if uid and uid in desired_by_uid:
                existing_by_uid.setdefault(uid, []).append(ev)
            else:
                # Zrušený termín, odstraněný termín nebo starší netagovaná událost -> smazat.
                orphan_ids.append(ev_id)

        c_created = 0
        c_updated = 0
        c_deleted = 0

        for uid, payload in desired_by_uid.items():
            matches = existing_by_uid.get(uid) or []
            if matches:
                # Aktualizovat první shodu IN PLACE (stejné event_id i external_uid).
                primary_id = int(matches[0]["id"])
                calendar_store.update_event(primary_id, payload)
                c_updated += 1
                # Případné duplicitní záznamy se stejným UID odstranit.
                for dup in matches[1:]:
                    if calendar_store.delete_event(int(dup["id"])):
                        c_deleted += 1
            else:
                calendar_store.create_event(payload)
                c_created += 1

        for oid in orphan_ids:
            if calendar_store.delete_event(oid):
                c_deleted += 1

        course_name = next((str(t.get("course_name") or "") for t in course_terms if t.get("course_name")), "")
        student_html = render_student_exam_schedule_html(course_terms, course_code=cc, course_name=course_name)
        if hasattr(calendar_store, "set_student_schedule_html"):
            calendar_store.set_student_schedule_html(cc, student_html)

        after_events = list(calendar_store.list_course_events(cc))
        created += c_created
        updated += c_updated
        deleted += c_deleted
        per_course[cc] = {
            "active_terms": len(desired_by_uid),
            "calendar_events_after": len(after_events),
            "created": c_created,
            "updated": c_updated,
            "deleted": c_deleted,
            "events": [
                {
                    "id": int(e["id"]),
                    "term_id": e.get("term_id"),
                    "external_uid": _extract_event_external_uid(e),
                    "term_code": e.get("term_code"),
                    "exam_date": e.get("exam_date"),
                    "start_time": e.get("start_time"),
                    "start_time_cz": e.get("start_time_cz"),
                    "timestart": e.get("timestart"),
                    "name": e.get("name"),
                }
                for e in after_events
            ],
        }

    return {
        "status": "ok",
        "created": created,
        "updated": updated,
        "deleted": deleted,
        "courses": per_course,
    }


MOODLE_SYNC_CALENDAR_PHP = r"""<?php
define('CLI_SCRIPT', true);
$cfgPath = file_exists('/opt/polarita-akademie/current/config.php')
    ? '/opt/polarita-akademie/current/config.php'
    : '/var/www/moodle/config.php';
require_once($cfgPath);
require_once($CFG->dirroot . '/calendar/lib.php');
global $DB, $USER;

function polarita_sync_canonical_uid(string $raw): string {
    $clean = trim($raw);
    if ($clean === '') {
        return '';
    }
    if (preg_match('/^polarita-exam:(?:AKAD-E2A-ELEKTRO|AKAD-E2A-VEDOUCI):TERM-(E2A-EL|E2A-VED)-(\d{4}-\d{2}-\d{2})$/i', $clean, $m)) {
        $pref = strtoupper($m[1]) === 'E2A-VED' ? 'VED' : 'E2A';
        return "polarita-exam:EXAM-{$pref}-{$m[2]}";
    }
    if (preg_match('/^polarita-exam:(?:AKAD-E2A-ELEKTRO|AKAD-E2A-VEDOUCI):(EXAM-(?:E2A|VED)-\d{4}-\d{2}-\d{2})$/i', $clean, $m)) {
        return 'polarita-exam:' . strtoupper($m[1]);
    }
    return $clean;
}

$raw = stream_get_contents(STDIN);
$req = json_decode($raw, true);
if (!is_array($req) || !isset($req['courses']) || !is_array($req['courses'])) {
    fwrite(STDERR, "Neplatny vstupni JSON pro sync kalendare.\n");
    exit(2);
}

$summary = ['status' => 'ok', 'created' => 0, 'updated' => 0, 'deleted' => 0, 'courses' => []];
$adminId = (int)($DB->get_field('user', 'id', ['username' => 'admin']) ?: 2);

foreach ($req['courses'] as $shortname => $courseSpec) {
    $course = $DB->get_record('course', ['shortname' => $shortname]);
    if (!$course) {
        $summary['courses'][$shortname] = ['status' => 'course_not_found'];
        continue;
    }
    $desiredEvents = $courseSpec['events'] ?? [];
    $desiredByUid = [];
    foreach ($desiredEvents as $ev) {
        $uid = (string)($ev['external_uid'] ?? '');
        if ($uid !== '') {
            $desiredByUid[$uid] = $ev;
        }
    }

    $existing = $DB->get_records('event', [
        'courseid' => (int)$course->id,
        'eventtype' => 'course',
        'modulename' => '',
    ]);

    $matchedByUid = [];
    $toDelete = [];
    foreach ($existing as $ex) {
        $uid = polarita_sync_canonical_uid((string)($ex->uuid ?? ''));
        if ($uid === '' && preg_match('/data-polarita-external-uid="([^"]+)"/', (string)$ex->description, $m)) {
            $uid = polarita_sync_canonical_uid($m[1]);
        }
        $isManaged = ($uid !== '' && str_starts_with($uid, 'polarita-exam:'))
            || str_contains((string)$ex->description, 'polarita-kalendar-termin')
            || str_contains((string)$ex->name, 'Prezenční komisionální zkouška');
        if (!$isManaged) {
            continue;
        }
        if ($uid !== '' && isset($desiredByUid[$uid])) {
            $matchedByUid[$uid][] = $ex;
        } else {
            $toDelete[] = (int)$ex->id;
        }
    }

    $cCreated = 0; $cUpdated = 0; $cDeleted = 0;
    foreach ($desiredByUid as $uid => $ev) {
        $payload = (object)[
            'name' => (string)$ev['name'],
            'description' => (string)$ev['description'],
            'format' => FORMAT_HTML,
            'courseid' => (int)$course->id,
            'groupid' => 0,
            'userid' => $adminId,
            'modulename' => '',
            'instance' => 0,
            'eventtype' => 'course',
            'type' => defined('CALENDAR_EVENT_TYPE_STANDARD') ? CALENDAR_EVENT_TYPE_STANDARD : 0,
            'timestart' => (int)$ev['timestart'],
            'timeduration' => (int)$ev['timeduration'],
            'visible' => 1,
            'location' => (string)$ev['location'],
            'uuid' => $uid,
        ];
        if (!empty($matchedByUid[$uid])) {
            $primary = array_shift($matchedByUid[$uid]);
            $calEv = calendar_event::load((int)$primary->id);
            $calEv->update($payload, false);
            $DB->set_field('event', 'uuid', $uid, ['id' => (int)$primary->id]);
            $cUpdated++;
            foreach ($matchedByUid[$uid] as $dup) {
                $toDelete[] = (int)$dup->id;
            }
        } else {
            $createdEv = calendar_event::create($payload, false);
            $DB->set_field('event', 'uuid', $uid, ['id' => (int)$createdEv->id]);
            $cCreated++;
        }
    }

    foreach (array_unique($toDelete) as $delId) {
        $calEv = calendar_event::load((int)$delId);
        $calEv->delete(false);
        $cDeleted++;
    }

    if (!empty($courseSpec['student_schedule_html'])) {
        $cm = $DB->get_record('course_modules', ['course' => (int)$course->id, 'idnumber' => $shortname . '-ONLINE-PREP']);
        if ($cm) {
            $page = $DB->get_record('page', ['id' => (int)$cm->instance]);
            if ($page) {
                $newBlock = (string)$courseSpec['student_schedule_html'];
                $cur = (string)$page->content;
                $updatedHtml = preg_replace(
                    '/<h4>Vypsané termíny prezenčních komisionálních zkoušek.*?<\/table>/s',
                    $newBlock,
                    $cur,
                    1,
                    $replaced
                );
                if ($replaced > 0 && is_string($updatedHtml)) {
                    $DB->set_field('page', 'content', $updatedHtml, ['id' => (int)$page->id]);
                }
            }
        }
    }

    $afterCount = (int)$DB->count_records('event', [
        'courseid' => (int)$course->id,
        'eventtype' => 'course',
        'modulename' => '',
        'visible' => 1,
    ]);
    $summary['created'] += $cCreated;
    $summary['updated'] += $cUpdated;
    $summary['deleted'] += $cDeleted;
    $summary['courses'][$shortname] = [
        'active_terms' => count($desiredByUid),
        'calendar_events_after' => $afterCount,
        'created' => $cCreated,
        'updated' => $cUpdated,
        'deleted' => $cDeleted,
    ];
}
echo json_encode($summary, JSON_UNESCAPED_UNICODE | JSON_PRETTY_PRINT) . "\n";
"""


def build_moodle_calendar_sync_request(
    authoritative_terms: Sequence[Mapping[str, Any]],
    *,
    course_code: str | None = None,
) -> dict[str, Any]:
    """Sestaví vstupní JSON payload pro idempotentní synchronizaci kalendáře v Moodle."""
    filter_cc = str(course_code or "").strip().upper() or None
    courses: dict[str, dict[str, Any]] = {}
    grouped: dict[str, list[Mapping[str, Any]]] = {}
    for t in authoritative_terms:
        cc = str(t.get("course_code") or "").strip().upper()
        if not cc or (filter_cc and cc != filter_cc):
            continue
        grouped.setdefault(cc, []).append(t)
    if filter_cc and filter_cc not in grouped:
        grouped[filter_cc] = []

    for cc, terms in sorted(grouped.items()):
        active = [t for t in terms if str(t.get("status") or "ACTIVE").strip().upper() == "ACTIVE"]
        events = [build_calendar_event_payload(t) for t in active]
        c_name = next((str(t.get("course_name") or "") for t in terms if t.get("course_name")), "")
        courses[cc] = {
            "events": events,
            "student_schedule_html": render_student_exam_schedule_html(terms, course_code=cc, course_name=c_name),
        }
    return {"courses": courses}


def sync_exam_calendar_to_moodle(
    authoritative_terms: Sequence[Mapping[str, Any]],
    *,
    course_code: str | None = None,
    moodle_container: str = DEFAULT_MOODLE_CONTAINER,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Synchronizuje autoritativní termíny do živého Moodle kalendáře (podle external_uid, bez duplicit)."""
    req_payload = build_moodle_calendar_sync_request(authoritative_terms, course_code=course_code)
    if dry_run:
        return {"status": "dry_run", "moodle_container": moodle_container, "request": req_payload}
    php_code = MOODLE_SYNC_CALENDAR_PHP.removeprefix("<?php\n").removeprefix("<?php")
    cmd = ["incus", "exec", "-T", moodle_container, "--", "php", "-r", php_code]
    done = subprocess.run(
        cmd,
        input=json.dumps(req_payload, ensure_ascii=False),
        capture_output=True,
        text=True,
        timeout=60,
    )
    if done.returncode != 0:
        raise RuntimeError(f"Moodle sync kalendáře selhal (rc={done.returncode}): {(done.stderr or done.stdout).strip()}")
    return json.loads(done.stdout)


def handle_sync_exam_calendar(args: argparse.Namespace) -> dict[str, Any]:
    if args.input_json:
        raw = json.loads(Path(args.input_json).read_text(encoding="utf-8"))
        terms = raw.get("terms") if isinstance(raw, Mapping) else raw
    else:
        sql = (
            "SELECT coalesce(json_agg(t ORDER BY t.exam_date ASC, t.start_time ASC, t.course_code ASC), '[]'::json)::text "
            "FROM polarita_vlna34.skoleni_terminy t;"
        )
        raw_out = run_psql_in_postgres(sql, vm=args.postgres_vm)
        terms = json.loads(raw_out) if raw_out else []
    if not isinstance(terms, list):
        raise ValueError("Neplatný seznam autoritativních termínů pro synchronizaci kalendáře.")
    return sync_exam_calendar_to_moodle(
        terms,
        course_code=args.course,
        moodle_container=args.moodle_container,
        dry_run=bool(args.dry_run),
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Compliance Bridge pro Elektro Akademii Polarita (krok A-05)."
    )
    sub = parser.add_subparsers(dest="subcommand", required=True)

    p_rem = sub.add_parser("check-reminders", help="Vyhodnotí připomínky expirace 90/30/7/T+1 a odešle do Zulipu.")
    p_rem.add_argument("--dry-run", action="store_true", help="Jen vytiskne JSON report bez Zulipu a zápisu do DB.")
    p_rem.add_argument("--input-json", help="Volitelný JSON soubor místo čtení z PostgreSQL (pro testy).")
    p_rem.add_argument("--today", help="Volitelné referenční datum YYYY-MM-DD (pro deterministické testy).")
    p_rem.add_argument("--postgres-vm", default=DEFAULT_POSTGRES_VM)
    p_rem.add_argument("--brana-sock", default=str(DEFAULT_BRANA_SOCK))
    p_rem.add_argument("--creds-file", default=None)

    p_prop = sub.add_parser("propose-certificate", help="Sestaví doklady PDF, založí Decisions a propíše Lhůtník/Stream.")
    p_prop.add_argument("--course", required=True, choices=sorted(COURSE_CONFIG.keys()))
    p_prop.add_argument("--spis", required=True, help="Kanonické číslo spisu POL-RRRR-NNNNN.")
    p_prop.add_argument("--cislo-osvedceni", required=True, help="Evidenční číslo osvědčení/zápisu (např. AKAD-2026-00001).")
    p_prop.add_argument("--jmeno", required=True)
    p_prop.add_argument("--prijmeni", required=True)
    p_prop.add_argument("--ucastnik-kod", required=True, help="Pseudonymní kód účastníka (GDPR-safe).")
    p_prop.add_argument("--provedeno", required=True, help="Datum zkoušky/poučení YYYY-MM-DD.")
    p_prop.add_argument("--skore-pct", required=True, type=float, help="Procentuální výsledek testu (0-100, min. 80).")
    p_prop.add_argument("--body-dosazene", type=float, default=None, help="Dosažené body z písemného archu.")
    p_prop.add_argument("--body-max", type=float, default=None, help="Maximum bodů z písemného archu.")
    p_prop.add_argument("--spravne-odpovedi", type=int, default=None, help="Počet správných odpovědí ze zkušebního archu.")
    p_prop.add_argument("--celkem-otazek", type=int, default=None, help="Celkový počet otázek zkušebního archu.")
    p_prop.add_argument("--arch-verze", default=None, help="Verze použitého zkušebního archu.")
    p_prop.add_argument("--arch-varianta", default=None, help="Varianta zkušebního archu (A / B).")
    p_prop.add_argument("--arch-manifest-sha256", default=None, help="SHA-256 otisk neměnného manifestu archu.")
    p_prop.add_argument("--predseda", default=None)
    p_prop.add_argument("--clen-1", default=None)
    p_prop.add_argument("--clen-2", default=None)
    p_prop.add_argument("--skolitel", default=None)
    p_prop.add_argument("--platnost-do", default=None, help="Volitelné datum platnosti YYYY-MM-DD.")
    p_prop.add_argument("--misto-zkousky", default=None)
    p_prop.add_argument("--datum-narozeni", default=None)
    p_prop.add_argument("--predpoklad-vzdelani", default=None, help="Explicitní ověření vzdělání komisí (ANO/NE).")
    p_prop.add_argument("--predpoklad-praxe", default=None, help="Explicitní ověření praxe komisí (ANO/NE).")
    p_prop.add_argument("--predpoklad-zdravotni", default=None, help="Explicitní ověření zdravotní způsobilosti komisí (ANO/NE).")
    p_prop.add_argument("--doklad-vzdelani", default=None, help="Reference na doložený doklad o vzdělání.")
    p_prop.add_argument("--delka-praxe", default=None, help="Reference na doloženou odbornou praxi.")
    p_prop.add_argument("--lekar-posudek", default=None, help="Reference na doložený lékařský posudek.")
    p_prop.add_argument("--ustni-okruh", action="append", dest="ustni_okruhy", default=None, help="Prozkoušený okruh ústní části.")
    p_prop.add_argument("--ustni-vyhovujici", type=int, default=None, help="Počet vyhovujících ústních odpovědí.")
    p_prop.add_argument("--ustni-celkem", type=int, default=None, help="Celkový počet ústních otázek/okruhů.")
    p_prop.add_argument("--ustni-skore-pct", type=float, default=None, help="Procentuální výsledek ústní části (0-100).")
    p_prop.add_argument("--ustni-vysledek", default=None, help="Explicitní výsledek ústní části zkoušky od komise.")
    p_prop.add_argument("--ustni-hodnoceni", default=None, help="Explicitní hodnocení ústní části zkoušky od komise.")
    p_prop.add_argument("--celkovy-vyrok", default=None, help="Explicitní celkový výrok komise (PROSPĚL / NEPROSPĚL).")
    p_prop.add_argument("--overil-komisar", default=None, help="Pověřený člen komise / školitel, který podklady a výsledek vložil.")
    p_prop.add_argument("--predchozi-neuspech-datum", default=None, help="Datum předchozího neúspěchu YYYY-MM-DD (min. 15 dnů odstup).")
    p_prop.add_argument("--participant-email", default=None, help="Volitelný e-mail účastníka pro automatické párování historie pokusů.")
    p_prop.add_argument("--attempts-store", default=None, help="Volitelná cesta k JSON registru neúspěšných pokusů místo PostgreSQL.")
    p_prop.add_argument("--attempts-schema", default=DEFAULT_ATTEMPTS_SCHEMA, help="Schéma PostgreSQL pro tabulku skoleni_neuspesne_pokusy.")
    p_prop.add_argument("--failed-term-id", default=None, help="Kanonické ID termínu neúspěšné zkoušky (pro rozlišení termínů téhož dne).")
    p_prop.add_argument("--failed-term-code", default=None, help="Kód termínu neúspěšné zkoušky.")
    p_prop.add_argument("--datum-vydani", default=None, help="Datum prvního vydání dokladu YYYY-MM-DD.")
    p_prop.add_argument("--datum-dotisku", default=None, help="Volitelné datum dotisku YYYY-MM-DD (neposouvá platnost).")
    p_prop.add_argument("--draft-only", action="store_true", help="Vytvoří jen rozpracovaný návrh bez předvyplnění předpokladů a kladného výroku.")
    p_prop.add_argument("--output-dir", default=None)
    p_prop.add_argument("--submit-decisions", action="store_true", help="Založí pending žádost v Paperclip Decisions.")
    p_prop.add_argument("--record-lhutnik", action="store_true", help="Zapíše do /zkousky, 360° Streamu a obnoví Cmd+K.")
    p_prop.add_argument("--publish-moodle", action="store_true", help="Zapíše uzavřený komisionální protokol do Moodle pro živé QR ověření.")
    p_prop.add_argument("--moodle-container", default=DEFAULT_MOODLE_CONTAINER)
    p_prop.add_argument("--helper-path", default=DEFAULT_MOODLE_PROTOCOL_HELPER)
    p_prop.add_argument("--moodle-userid", type=int, default=None)
    p_prop.add_argument("--moodle-username", default=None)
    p_prop.add_argument("--moodle-issue-code", default=None)
    p_prop.add_argument("--dry-run", action="store_true", help="Ověří vstupy a kódy bez PDF sazby, Decisions a zápisu do DB.")
    p_prop.add_argument("--postgres-vm", default=DEFAULT_POSTGRES_VM)
    p_prop.add_argument("--typst-vm", default=DEFAULT_TYPST_VM)
    p_prop.add_argument("--remote-typst-bin", default=DEFAULT_TYPST_BIN)
    p_prop.add_argument("--metadata-sock", default=str(DEFAULT_METADATA_SOCK))
    p_prop.add_argument("--creds-file", default=None)

    p_moodle = sub.add_parser("list-passing-moodle", help="Vypíše absolventy kurzu v Moodle se skóre >= 80 %%.")
    p_moodle.add_argument("--course", required=True, help="Shortname kurzu v Moodle.")
    p_moodle.add_argument("--min-score", type=float, default=PASSING_SCORE_PCT)
    p_moodle.add_argument("--brana-sock", default=str(DEFAULT_BRANA_SOCK))

    p_sync_cal = sub.add_parser(
        "sync-exam-calendar",
        help="Idempotentně synchronizuje autoritativní termíny zkoušek 2027 do kalendáře Moodle podle external_uid.",
    )
    p_sync_cal.add_argument("--course", default=None, help="Volitelný filtr shortname kurzu (např. AKAD-E2A-ELEKTRO).")
    p_sync_cal.add_argument("--input-json", default=None, help="Volitelný JSON seznam termínů místo čtení z PostgreSQL.")
    p_sync_cal.add_argument("--postgres-vm", default=DEFAULT_POSTGRES_VM)
    p_sync_cal.add_argument("--moodle-container", default=DEFAULT_MOODLE_CONTAINER)
    p_sync_cal.add_argument("--dry-run", action="store_true", help="Vypíše plánovaný JSON syncu bez zápisu do Moodle.")

    p_pub = sub.add_parser(
        "publish-protocol",
        help="Provozní zápis uzavřeného komisionálního protokolu (PROSPĚL i NEPROSPĚL) do Moodle pro živé QR ověření.",
    )
    p_pub.add_argument("--course", required=True, choices=["AKAD-E2A-ELEKTRO", "AKAD-E2A-VEDOUCI"])
    p_pub.add_argument("--cislo-protokolu", required=True)
    p_pub.add_argument("--provedeno", required=True, help="Datum zkoušky YYYY-MM-DD.")
    p_pub.add_argument("--celkovy-vyrok", required=True, help="PROSPĚL nebo NEPROSPĚL.")
    p_pub.add_argument("--skore-pct", required=True, type=float)
    p_pub.add_argument("--spravne-odpovedi", type=int, default=None)
    p_pub.add_argument("--celkem-otazek", type=int, default=None)
    p_pub.add_argument("--body-dosazene", type=float, default=None)
    p_pub.add_argument("--body-max", type=float, default=None)
    p_pub.add_argument("--ustni-vyhovujici", type=int, default=None)
    p_pub.add_argument("--ustni-celkem", type=int, default=None)
    p_pub.add_argument("--ustni-skore-pct", type=float, default=None)
    p_pub.add_argument("--oral-passed", default=None, help="ANO/NE (povinné pro uzavřený protokol).")
    p_pub.add_argument("--overil-komisar", default=None)
    p_pub.add_argument("--datum-prvniho-vydani", default=None)
    p_pub.add_argument("--datum-dotisku", default=None)
    p_pub.add_argument("--overeni-kod", default=None, help="Kód customcert_issues v Moodle.")
    p_pub.add_argument("--moodle-userid", type=int, default=None)
    p_pub.add_argument("--participant-email", default=None)
    p_pub.add_argument("--moodle-username", default=None)
    p_pub.add_argument("--ucastnik-kod", default=None)
    p_pub.add_argument("--spis", default=None)
    p_pub.add_argument("--moodle-container", default=DEFAULT_MOODLE_CONTAINER)
    p_pub.add_argument("--helper-path", default=DEFAULT_MOODLE_PROTOCOL_HELPER)
    p_pub.add_argument("--postgres-vm", default=DEFAULT_POSTGRES_VM)
    p_pub.add_argument("--attempts-schema", default=DEFAULT_ATTEMPTS_SCHEMA)
    p_pub.add_argument("--attempts-store", default=None)
    p_pub.add_argument("--failed-term-id", default=None, help="Kanonické ID termínu neúspěšné zkoušky.")
    p_pub.add_argument("--failed-term-code", default=None, help="Kód termínu neúspěšné zkoušky.")
    p_pub.add_argument("--allow-supersede", action="store_true", help="Řízený opravný/storno přepis s vyšším datem a důvodem.")
    p_pub.add_argument("--supersede-reason", default=None, help="Povinný důvod při --allow-supersede.")
    p_pub.add_argument("--dry-run", action="store_true")

    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.subcommand == "check-reminders":
        report = handle_check_reminders(args)
    elif args.subcommand == "propose-certificate":
        report = handle_propose_certificate(args)
    elif args.subcommand == "list-passing-moodle":
        report = handle_list_passing_moodle(args)
    elif args.subcommand == "sync-exam-calendar":
        report = handle_sync_exam_calendar(args)
    elif args.subcommand == "publish-protocol":
        report = handle_publish_protocol(args)
    else:
        raise ValueError(f"Neznámý podpříkaz: {args.subcommand}")

    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as exc:  # noqa: BLE001
        print(json.dumps({"status": "error", "error": f"{type(exc).__name__}: {exc}"}, ensure_ascii=False), file=sys.stderr)
        sys.exit(1)
