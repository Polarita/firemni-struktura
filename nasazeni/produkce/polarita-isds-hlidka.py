#!/usr/bin/env python3
"""Denní 14denní a 7denní hlídka expirace přístupového hesla datové schránky ISDS (`w9bbdva`) (krok M-09).

Čistý Python 3.10+ (pouze standardní knihovna), běží na hostiteli `polarita-hq`
mimo jazykové modely. Čte stav hesla ze stavového souboru
`/var/lib/polarita-isds/heslo-stav.json` (konfigurovatelného přes `--state-file`
nebo proměnnou prostředí `POLARITA_ISDS_STATE`), vyhodnocuje 90denní platnost
hesla ISDS, poskytuje výstup Checkmk local check (`--checkmk-local`) a při
dosažení prahů 14 dnů / 7 dnů / expirace odesílá idempotentní upozornění do
Zulip kanálů `#16-finance-a-kancelar` a `#17-it-secops` (`topic: provoz`) přes
`brana.sock`.
"""

from __future__ import annotations

import argparse
import base64
from collections.abc import Callable, Mapping
from datetime import date, datetime, timedelta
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
DEFAULT_DATABOX_ID = "w9bbdva"
DEFAULT_MAX_AGE_DAYS = 90
DEFAULT_STATE_FILE = Path("/var/lib/polarita-isds/heslo-stav.json")
DEFAULT_CREDS_PATH = Path("/etc/polarita/agent-brana/brana-creds")
DEFAULT_BRANA_SOCK = Path(os.environ.get("POLARITA_BRANA_SOCK", "/run/pol-agent-brana/brana.sock"))
ZULIP_BASE_URL = "http://127.0.0.1:18465/api/v1"
DEFAULT_TOPIC = "provoz"

# Cílové Zulip kanály a příslušné agent_id pro volání brana.sock
ALERT_TARGETS: tuple[tuple[str, str, str], ...] = (
    ("#16-finance-a-kancelar", "16-finance-a-kancelar", "3602"),
    ("#17-it-secops", "17-it-secops", "3704"),
)
FALLBACK_BOT_PIDS = ("3602", "3704", "3705", "3101")


def prague_today() -> date:
    """Vrátí dnešní datum v časové zóně Europe/Prague."""
    return datetime.now(PRAGUE_TZ).date()


def prague_now_iso() -> str:
    """Vrátí aktuální časové razítko v časové zóně Europe/Prague."""
    return datetime.now(PRAGUE_TZ).isoformat(timespec="seconds")


def resolve_state_file(cli_state_file: str | Path | None = None) -> Path:
    """Určí cestu ke stavovému souboru ISDS podle CLI parametru nebo proměnné prostředí."""
    if cli_state_file is not None:
        return Path(cli_state_file)
    env_path = os.environ.get("POLARITA_ISDS_STATE")
    if env_path and env_path.strip():
        return Path(env_path.strip())
    return DEFAULT_STATE_FILE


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


def vytvor_vychozi_stav(
    *,
    changed_at: date | None = None,
    databox_id: str = DEFAULT_DATABOX_ID,
    max_age_days: int = DEFAULT_MAX_AGE_DAYS,
) -> dict[str, Any]:
    """Vytvoří výchozí strukturu stavového souboru ISDS hesla."""
    base_date = changed_at if changed_at is not None else prague_today()
    expires_at = base_date + timedelta(days=int(max_age_days))
    return {
        "databox_id": databox_id,
        "password_changed_at": base_date.isoformat(),
        "password_expires_at": expires_at.isoformat(),
        "max_age_days": int(max_age_days),
        "alert_14_at": None,
        "alert_7_at": None,
        "alert_exp_at": None,
    }


def load_state_file(state_file: Path) -> dict[str, Any]:
    """Načte a ověří JSON ze stavového souboru ISDS."""
    if not state_file.is_file():
        raise FileNotFoundError(f"Stavový soubor ISDS neexistuje: {state_file}")
    raw = state_file.read_text(encoding="utf-8")
    data = json.loads(raw)
    if not isinstance(data, dict):
        raise ValueError(f"Neplatný formát JSON ve stavovém souboru: {state_file}")
    return data


def save_state_file(state_file: Path, stav: Mapping[str, Any]) -> None:
    """Atomicky zapíše stavový soubor ISDS na disk."""
    state_file.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = state_file.with_name(f".{state_file.name}.tmp.{os.getpid()}")
    tmp_path.write_text(json.dumps(dict(stav), ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp_path, state_file)


def vyhodnot_isds_expiraci(stav: Mapping[str, Any], dnes: date | None = None) -> dict[str, Any]:
    """Vyhodnotí stav expirace hesla datové schránky ISDS včetně idempotence upozornění."""
    if not isinstance(stav, Mapping):
        raise ValueError("Parametr 'stav' musí být slovník.")

    ref_date = _parse_date(dnes) if dnes is not None else prague_today()
    assert ref_date is not None

    databox_id = str(stav.get("databox_id") or DEFAULT_DATABOX_ID).strip() or DEFAULT_DATABOX_ID
    max_age_days = int(stav.get("max_age_days") or DEFAULT_MAX_AGE_DAYS)
    changed_at = _parse_date(stav.get("password_changed_at"))
    expires_at = _parse_date(stav.get("password_expires_at"))

    if expires_at is None:
        if changed_at is None:
            raise ValueError("Ve stavovém souboru ISDS chybí 'password_expires_at' i 'password_changed_at'.")
        expires_at = changed_at + timedelta(days=max_age_days)

    zbyva_dnu = (expires_at - ref_date).days

    if zbyva_dnu > 14:
        uroven = "ok"
        checkmk_state = 0
        alert_field: str | None = None
        should_notify = False
        summary = f"ISDS {databox_id}: heslo platné do {expires_at.isoformat()} (zbývá {zbyva_dnu} d)"
    elif 8 <= zbyva_dnu <= 14:
        uroven = "t14"
        checkmk_state = 1
        alert_field = "alert_14_at"
        should_notify = not _is_set(stav.get("alert_14_at"))
        summary = f"ISDS {databox_id}: expirace hesla za {zbyva_dnu} d ({expires_at.isoformat()}) — nutná výměna"
    elif 0 <= zbyva_dnu <= 7:
        uroven = "t7"
        checkmk_state = 2
        alert_field = "alert_7_at"
        should_notify = not _is_set(stav.get("alert_7_at"))
        summary = f"ISDS {databox_id}: KRITICKÁ expirace hesla za {zbyva_dnu} d ({expires_at.isoformat()})"
    else:
        uroven = "expirovano"
        checkmk_state = 2
        alert_field = "alert_exp_at"
        should_notify = not _is_set(stav.get("alert_exp_at"))
        summary = f"ISDS {databox_id}: HESLO EXPIROVALO před {abs(zbyva_dnu)} d ({expires_at.isoformat()})"

    return {
        "databox_id": databox_id,
        "password_changed_at": changed_at.isoformat() if changed_at is not None else None,
        "expires_at": expires_at.isoformat(),
        "max_age_days": max_age_days,
        "today": ref_date.isoformat(),
        "zbyva_dnu": zbyva_dnu,
        "uroven": uroven,
        "checkmk_state": checkmk_state,
        "should_notify": should_notify,
        "alert_field": alert_field,
        "summary": summary,
    }


def sestav_isds_alert_zpravu(vysledek: Mapping[str, Any]) -> str:
    """Sestaví přehlednou českou výstražnou zprávu o expiraci přístupového hesla ISDS."""
    databox_id = str(vysledek.get("databox_id") or DEFAULT_DATABOX_ID)
    expires_at = str(vysledek.get("expires_at") or "—")
    zbyva_dnu = int(vysledek.get("zbyva_dnu") or 0)
    uroven = str(vysledek.get("uroven") or "t14")
    simulace = bool(vysledek.get("simulace", False))

    prefix = "[SIMULACE/TEST] " if simulace else ""
    if uroven == "expirovano":
        hlavicka = f"**{prefix}[KRITICKÉ] Přístupové heslo ISDS `{databox_id}` EXPIROVALO**"
        termin_radek = f"- **Stav platnosti:** expirovalo před `{abs(zbyva_dnu)}` dny (datum expirace `{expires_at}`)"
    elif uroven == "t7":
        hlavicka = f"**{prefix}[KRITICKÉ · T-7] Expirace hesla ISDS `{databox_id}` do 7 dnů**"
        termin_radek = f"- **Zbývá do expirace:** `{zbyva_dnu}` dnů (platnost do `{expires_at}`)"
    elif uroven == "t14":
        hlavicka = f"**{prefix}[VAROVÁNÍ · T-14] Expirace hesla ISDS `{databox_id}` do 14 dnů**"
        termin_radek = f"- **Zbývá do expirace:** `{zbyva_dnu}` dnů (platnost do `{expires_at}`)"
    else:
        hlavicka = f"**{prefix}[INFO] Hlídka hesla ISDS `{databox_id}`**"
        termin_radek = f"- **Zbývá do expirace:** `{zbyva_dnu}` dnů (platnost do `{expires_at}`)"

    lines = [
        hlavicka,
        f"- **Datová schránka ISDS:** `{databox_id}` (90denní platnost přístupového hesla)",
        termin_radek,
        (
            "- **Výzva pro jednatele (`1001`):** Proveďte včasnou výměnu přístupového hesla v portálu ISDS "
            "a uložte nové heslo pro pověřenou osobu `3602` bezpečně do `OpenBao` "
            "(nikdy nesdílejte heslo ručně v chatu)."
        ),
        "- **Po výměně hesla:** Obnovte stavový záznam příkazem `--init-changed-today`.",
        "- **Odpovědní:** `3602` (Anna Sedláčková) · `3704` (Roman Hájek)",
    ]
    return "\n".join(lines)


def format_checkmk_local(vysledek: Mapping[str, Any]) -> str:
    """Vrátí přesný řádek ve formátu Checkmk local check."""
    state = int(vysledek.get("checkmk_state", 2))
    databox_id = str(vysledek.get("databox_id") or DEFAULT_DATABOX_ID)
    days_left = int(vysledek.get("zbyva_dnu", 0))
    summary = str(vysledek.get("summary") or f"ISDS {databox_id}")
    return f'{state} "Polarita ISDS {databox_id}" days_left={days_left};14:;7: {summary}'


def resolve_creds_path(cli_creds_file: str | None = None) -> Path:
    """Určí cestu k balíčku tajemství `brana-creds`."""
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
    """Načte tajemství z nešifrovaného souboru nebo přes `systemd-creds decrypt`."""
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
    agent_id: str = "3602",
    sock_path: Path | str = DEFAULT_BRANA_SOCK,
    timeout: float = 35.0,
) -> Any:
    """Odešle JSON požadavek na Unix socket `brana.sock` a vrátí pole `data`."""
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


def _select_zulip_bot(creds: Mapping[str, Any], preferred_pid: str) -> tuple[str, dict[str, str]]:
    bots = creds.get("zulip_bots")
    if not isinstance(bots, Mapping):
        raise RuntimeError("V brana-creds chybí sekce zulip_bots.")
    for pid in (preferred_pid, *FALLBACK_BOT_PIDS):
        bot = bots.get(pid)
        if isinstance(bot, Mapping) and bot.get("email") and bot.get("api_key"):
            return pid, {"email": str(bot["email"]), "api_key": str(bot["api_key"])}
    raise RuntimeError("V zulip_bots chybí vhodný bot (3602, 3704, 3705, 3101).")


def _send_zulip_direct(
    creds: Mapping[str, Any],
    content: str,
    *,
    stream: str,
    topic: str,
    preferred_pid: str,
    timeout: int = 15,
) -> dict[str, Any]:
    bot_pid, bot = _select_zulip_bot(creds, preferred_pid)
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
        {"type": "stream", "to": stream.lstrip("#"), "topic": topic, "content": content[:4000]}
    ).encode("utf-8")
    req = urllib.request.Request(f"{ZULIP_BASE_URL}/messages", data=form_bytes, headers=headers, method="POST")
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        text = resp.read().decode("utf-8", errors="replace")
        parsed = json.loads(text) if text.strip() else {}
    return {"transport": "brana-creds", "bot_pid": bot_pid, "stream": stream.lstrip("#"), "topic": topic, "response": parsed}


def send_zulip_message(
    *,
    stream: str,
    topic: str,
    content: str,
    agent_id: str,
    brana_sock: Path | str = DEFAULT_BRANA_SOCK,
    creds_file: str | None = None,
) -> dict[str, Any]:
    """Odešle zprávu do Zulipu přes `brana.sock` se záložním připojením přes `brana-creds`."""
    stream_clean = stream.lstrip("#")
    sock_p = Path(brana_sock)
    brana_error: str | None = None
    if sock_p.exists():
        try:
            res = call_brana(
                "zulip",
                "send_message",
                {"stream": stream_clean, "topic": topic, "content": content[:4000]},
                agent_id=agent_id,
                sock_path=sock_p,
            )
            return {
                "transport": "brana.sock",
                "bot_pid": agent_id,
                "stream": stream_clean,
                "topic": topic,
                "response": res,
            }
        except Exception as exc:  # noqa: BLE001
            brana_error = f"{type(exc).__name__}: {exc}"

    try:
        creds = load_credentials(resolve_creds_path(creds_file))
        return _send_zulip_direct(
            creds,
            content,
            stream=stream_clean,
            topic=topic,
            preferred_pid=agent_id,
        )
    except Exception as exc:  # noqa: BLE001
        detail = f"brana={brana_error}; fallback={type(exc).__name__}: {exc}" if brana_error else f"{type(exc).__name__}: {exc}"
        raise RuntimeError(f"Odeslání do Zulipu ({stream}) selhalo ({detail}).") from exc


def spust_isds_hlidku(
    *,
    state_file: Path,
    dry_run: bool = False,
    simulate_days_left: int | None = None,
    send_fn: Callable[..., Any] | None = None,
    dnes: date | None = None,
    brana_sock: Path | str = DEFAULT_BRANA_SOCK,
    creds_file: str | None = None,
) -> dict[str, Any]:
    """Spustí vyhodnocení a případné idempotentní rozeslání upozornění pro heslo ISDS `w9bbdva`."""
    ref_date = _parse_date(dnes) if dnes is not None else prague_today()
    assert ref_date is not None

    is_simulation = simulate_days_left is not None
    if is_simulation:
        base_databox = DEFAULT_DATABOX_ID
        base_max_age = DEFAULT_MAX_AGE_DAYS
        if state_file.is_file():
            try:
                existing = load_state_file(state_file)
                base_databox = str(existing.get("databox_id") or DEFAULT_DATABOX_ID)
                base_max_age = int(existing.get("max_age_days") or DEFAULT_MAX_AGE_DAYS)
            except Exception:  # noqa: BLE001
                pass
        expires = ref_date + timedelta(days=int(simulate_days_left))
        stav: dict[str, Any] = {
            "databox_id": base_databox,
            "password_changed_at": (expires - timedelta(days=base_max_age)).isoformat(),
            "password_expires_at": expires.isoformat(),
            "max_age_days": base_max_age,
            "alert_14_at": None,
            "alert_7_at": None,
            "alert_exp_at": None,
        }
    else:
        stav = load_state_file(state_file)

    vysledek = vyhodnot_isds_expiraci(stav, dnes=ref_date)
    if is_simulation:
        vysledek["simulace"] = True

    will_send = is_simulation or bool(vysledek.get("should_notify"))
    deliveries: list[dict[str, Any]] = []
    errors: list[dict[str, str]] = []
    state_updated = False

    if will_send and not dry_run:
        msg = sestav_isds_alert_zpravu(vysledek)
        sender = send_fn or (
            lambda *, stream, topic, content, agent_id: send_zulip_message(
                stream=stream,
                topic=topic,
                content=content,
                agent_id=agent_id,
                brana_sock=brana_sock,
                creds_file=creds_file,
            )
        )
        for channel_label, stream_name, agent_id in ALERT_TARGETS:
            try:
                resp = sender(
                    stream=stream_name,
                    topic=DEFAULT_TOPIC,
                    content=msg,
                    agent_id=agent_id,
                )
                deliveries.append(
                    {
                        "channel": channel_label,
                        "stream": stream_name,
                        "topic": DEFAULT_TOPIC,
                        "agent_id": agent_id,
                        "response": resp,
                    }
                )
            except Exception as exc:  # noqa: BLE001
                errors.append(
                    {
                        "channel": channel_label,
                        "agent_id": agent_id,
                        "error": f"{type(exc).__name__}: {exc}",
                    }
                )

        if not is_simulation and not errors and vysledek.get("alert_field"):
            field = str(vysledek["alert_field"])
            updated_stav = dict(stav)
            updated_stav[field] = prague_now_iso()
            save_state_file(state_file, updated_stav)
            state_updated = True

    status = "ok"
    if errors:
        status = "partial" if deliveries else "error"

    return {
        "command": "isds-hlidka",
        "status": status,
        "dry_run": bool(dry_run),
        "simulace": is_simulation,
        "state_file": str(state_file),
        "state_updated": state_updated,
        "vysledek": vysledek,
        "notified": bool(deliveries),
        "deliveries": deliveries,
        "errors": errors,
    }


def build_parser() -> argparse.ArgumentParser:
    """Sestaví CLI parser pro ISDS hlídku."""
    parser = argparse.ArgumentParser(
        description="Denní 14denní a 7denní hlídka expirace hesla ISDS w9bbdva (M-09)."
    )
    parser.add_argument("--state-file", default=None, help="Cesta ke stavovému souboru JSON.")
    parser.add_argument("--dry-run", action="store_true", help="Nevysílá zprávy a nemění stavový soubor.")
    parser.add_argument(
        "--simulate-days-left",
        type=int,
        default=None,
        help="Simuluje zbývající počet dnů do expirace bez přepisu reálného stavového souboru.",
    )
    parser.add_argument(
        "--checkmk-local",
        action="store_true",
        help="Vypíše přesný jednořádkový výstup Checkmk local check a skončí.",
    )
    parser.add_argument(
        "--init-changed-today",
        action="store_true",
        help="Inicializuje nebo resetuje stavový soubor s dnešní výměnou hesla (+90 dnů).",
    )
    parser.add_argument("--json", action="store_true", help="Vypíše strukturovaný výstup ve formátu JSON.")
    parser.add_argument("--today", default=None, help="Volitelné referenční datum YYYY-MM-DD.")
    parser.add_argument("--brana-sock", default=str(DEFAULT_BRANA_SOCK))
    parser.add_argument("--creds-file", default=None)
    return parser


def main(argv: list[str] | None = None) -> int:
    """Hlavní vstupní bod CLI pro ISDS hlídku."""
    args = build_parser().parse_args(argv)
    state_file = resolve_state_file(args.state_file)
    ref_date = _parse_date(args.today) if args.today else prague_today()
    assert ref_date is not None

    if args.init_changed_today:
        new_stav = vytvor_vychozi_stav(changed_at=ref_date)
        if not args.dry_run:
            save_state_file(state_file, new_stav)
        out = {
            "command": "init-changed-today",
            "status": "ok",
            "dry_run": bool(args.dry_run),
            "state_file": str(state_file),
            "stav": new_stav,
        }
        if args.json:
            print(json.dumps(out, ensure_ascii=False, indent=2))
        else:
            print(
                f"ISDS {new_stav['databox_id']}: inicializováno k {new_stav['password_changed_at']} "
                f"(expirace {new_stav['password_expires_at']})"
            )
        return 0

    if args.checkmk_local:
        try:
            res = spust_isds_hlidku(
                state_file=state_file,
                dry_run=True,
                simulate_days_left=args.simulate_days_left,
                dnes=ref_date,
                brana_sock=args.brana_sock,
                creds_file=args.creds_file,
            )
            print(format_checkmk_local(res["vysledek"]))
        except Exception as exc:  # noqa: BLE001
            fallback = {
                "databox_id": DEFAULT_DATABOX_ID,
                "checkmk_state": 2,
                "zbyva_dnu": 0,
                "summary": f"ISDS {DEFAULT_DATABOX_ID}: chyba čtení stavu ({type(exc).__name__}: {exc})",
            }
            print(format_checkmk_local(fallback))
        return 0

    res = spust_isds_hlidku(
        state_file=state_file,
        dry_run=bool(args.dry_run),
        simulate_days_left=args.simulate_days_left,
        dnes=ref_date,
        brana_sock=args.brana_sock,
        creds_file=args.creds_file,
    )
    if args.json:
        print(json.dumps(res, ensure_ascii=False, indent=2))
    else:
        v = res["vysledek"]
        print(f"{v['summary']} | notified={res['notified']} | dry_run={res['dry_run']}")
    return 0 if res["status"] != "error" else 1


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as exc:  # noqa: BLE001
        print(
            json.dumps({"status": "error", "error": f"{type(exc).__name__}: {exc}"}, ensure_ascii=False),
            file=sys.stderr,
        )
        sys.exit(1)
