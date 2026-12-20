#!/usr/bin/env python3
"""Univerzální osobní nástupní a samoobslužný portál Polarita s.r.o. (`/muj-profil`).

Běží na `polarita-hq` (127.0.0.1:18203) za dedikovaným Keycloak OIDC proxy
(`polarita-profil-oidc.service` na 127.0.0.1:18202).

Poskytuje každému zaměstnanci (`STAT`, `EMP`, `BRI`) i externímu partnerovi (`SUB`):
  - vlastní osobní firemní kartu načtenou v reálném čase z Keycloaku (`employee_id`, `branch_id`, `employment_type`, kancelář),
  - nástupní checklist (Keycloak + Passkey/YubiKey, firemní telefon Linphone přes jednorázový 5min QR kód,
    přístupné firemní aplikace přes SSO dle kanceláře/role, e-mail a správce hesel),
  - 1klik otočení SIP hesla při ztrátě telefonu s okamžitým `pjsip reload` v Asterisku,
  - pro jednatele (`1001` / `/kancelare/11-vedeni`) vystavení 48h nástupní pozvánky (hotový text do E-mailu i SMS)
    s osobním odkazem `/muj-profil/pozvanka/<token>`.
"""

from __future__ import annotations

from datetime import datetime, timezone
import html
from http.client import HTTPConnection, HTTPSConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import re
import secrets
import socket
import sqlite3
import ssl
import string
import subprocess
import threading
import time
from typing import Any
from urllib.parse import parse_qs, urlencode, urlparse

LISTEN_HOST = os.environ.get("POLARITA_PROFIL_HOST", "127.0.0.1")
LISTEN_PORT = int(os.environ.get("POLARITA_PROFIL_PORT", "18203"))
PORTAL_ORIGIN = os.environ.get("POLARITA_PORTAL_ORIGIN", "https://firma.polarita.cz")
AUTH_ORIGIN = os.environ.get("POLARITA_AUTH_ORIGIN", "https://auth.polarita.cz")
TAILNET_HOST = os.environ.get("POLARITA_TAILNET_HOST", "localhost")
DEFAULT_KEYCLOAK_URL = "https://auth.polarita.cz"
KEYCLOAK_URL = os.environ.get("POLARITA_KEYCLOAK_URL") or AUTH_ORIGIN or DEFAULT_KEYCLOAK_URL
KEYCLOAK_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
REALM = "polarita"
IAM_CLIENT = "polarita-iam-sprava"
ASTERISK_CT = "asterisk-test"
TS_IP = "100.111.119.111"
PORTAL_SOCK = "/var/lib/polarita-portal-oidc/portal.sock"
METADATA_SOCK = "/srv/polarita/infra/metadata-test/api.sock"
CMDK_JS_FILE = Path("/usr/local/lib/polarita-portal/kokpit-cmdk.js")
HLAS_JS_FILE = Path("/usr/local/lib/polarita-portal/kokpit-hlas.js")
HLAS_WORKLET_FILE = Path("/usr/local/lib/polarita-portal/kokpit-hlas-worklet.js")
CHYBNIK_JS_FILE = Path("/usr/local/lib/polarita-portal/chybnik-widget.js")
BRAND_LOGO_FILE = Path("/usr/local/lib/polarita-portal/brand/polarita-logo.jpg")

import sys as _sys_portal

_PORTAL_SRC_DIR = str(Path(__file__).resolve().parent)
if _PORTAL_SRC_DIR not in _sys_portal.path:
    _sys_portal.path.insert(0, _PORTAL_SRC_DIR)
if "/usr/local/lib/polarita-portal" not in _sys_portal.path:
    _sys_portal.path.insert(0, "/usr/local/lib/polarita-portal")
try:
    import kokpit_hlas  # type: ignore  # noqa: E402
except ImportError:
    kokpit_hlas = None
import chybnik  # type: ignore  # noqa: E402
import polarita_vlna34_portal  # noqa: E402
import polarita_dilensky_terminal  # noqa: E402

_LABEL_VERIFY_STORE = polarita_dilensky_terminal.LabelRegistryPgStore()


class _UnixHTTPConnection(HTTPConnection):
    def __init__(self, sock_path: str, timeout: float = 2.5) -> None:
        super().__init__("localhost", timeout=timeout)
        self._sock_path = sock_path

    def connect(self) -> None:
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(self.timeout)
        self.sock.connect(self._sock_path)


def metadata_api_json(path: str, method: str = "GET", body: Any = None) -> tuple[int, Any]:
    conn = _UnixHTTPConnection(METADATA_SOCK, timeout=2.5)
    try:
        headers = {"Accept": "application/json"}
        raw = None
        if body is not None:
            raw = json.dumps(body, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json"
        conn.request(method, path, body=raw, headers=headers)
        res = conn.getresponse()
        data = res.read().decode("utf-8", errors="replace")
        try:
            parsed = json.loads(data) if data.strip() else {}
        except Exception:
            parsed = {"raw": data[:300]}
        return res.status, parsed
    finally:
        conn.close()


def get_business_kpi(profile: dict[str, Any]) -> dict[str, Any] | None:
    offices = ",".join(profile.get("offices") or [])
    is_exec = "1" if profile.get("is_executive") else "0"
    try:
        st, data = metadata_api_json(f"/api/kpi?offices={offices}&exec={is_exec}")
        return data if st == 200 and isinstance(data, dict) else None
    except Exception:
        return None

STATE_DIR = Path(os.environ.get("POLARITA_PROFIL_STATE", "/var/lib/polarita-muj-profil"))
DB_PATH = STATE_DIR / "state.db"
AUDIT_PATH = STATE_DIR / "audit.jsonl"
SIP_CRED_FILE = Path("/etc/polarita/asterisk/sip-creds.cred")
IAM_CRED_FILE = Path("/etc/polarita/iam-proxy/polarita-iam-sprava.cred")

DB_LOCK = threading.Lock()
AUDIT_LOCK = threading.Lock()
SIP_LOCK = threading.Lock()
CHYBNIK_AUTO_RL_LOCK = threading.Lock()
CHYBNIK_AUTO_RL: dict[str, list[float]] = {}


def _allow_chybnik_auto_event(
    ident: str,
    limit: int = 10,
    window_s: float = 60.0,
    *,
    bucket: str = "auto",
) -> bool:
    now = time.monotonic()
    key = f"{bucket}:{(ident or 'anon').strip().lower()}"
    with CHYBNIK_AUTO_RL_LOCK:
        if len(CHYBNIK_AUTO_RL) > 512:
            stale = [k for k, ts in CHYBNIK_AUTO_RL.items() if not any(now - t < 300.0 for t in ts)]
            for k in stale:
                CHYBNIK_AUTO_RL.pop(k, None)
        stamps = [t for t in CHYBNIK_AUTO_RL.get(key, []) if now - t < window_s]
        if len(stamps) >= limit:
            CHYBNIK_AUTO_RL[key] = stamps
            return False
        stamps.append(now)
        CHYBNIK_AUTO_RL[key] = stamps
        return True


def _record_backend_500(exc: BaseException, url_path: str, reporter: str = "backend") -> str:
    req_id = secrets.token_hex(8)
    try:
        init_db()
        with DB_LOCK:
            con = sqlite3.connect(DB_PATH)
            try:
                chybnik.capture_backend_exception(
                    con,
                    exc,
                    app="portal",
                    url=url_path,
                    request_id=req_id,
                    reporter_label=reporter,
                )
            finally:
                con.close()
    except Exception:
        pass
    return req_id

# Katalog aplikací dostupných zaměstnancům dle kanceláře / typu
APPS_CATALOG: dict[str, dict[str, str]] = {
    "reditelstvi": {"title": "Ředitelství (přehled)", "url": "/prehled", "desc": "Přehled vedení společnosti (/prehled)"},
    "decisions": {"title": "Schvalování (Decisions)", "url": f"https://{TAILNET_HOST}:8445/POL/approvals", "desc": "Fronta návrhů ke schválení jednatelem (mutation_confirm)"},
    "zulip": {"title": "Týmový chat (Zulip)", "url": f"https://{TAILNET_HOST}:8444/", "desc": "Firemní komunikace podle kanceláří a spisů"},
    "paperclip": {"title": "Řízení firmy (Paperclip)", "url": f"https://{TAILNET_HOST}:8445/", "desc": "Úkoly, hlídky a spolupráce s 20 ai kolegy"},
    "vault": {"title": "Znalostní paměť (Vault)", "url": f"https://{TAILNET_HOST}:8446/pamet/", "desc": "Metodiky, normy, šablony a provozní postupy"},
    "vikunja": {"title": "Úkolovník (Vikunja)", "url": f"https://{TAILNET_HOST}:8447/", "desc": "Osobní i týmové úkoly a termíny"},
    "paperless": {"title": "Archiv dokumentů (Paperless)", "url": f"https://{TAILNET_HOST}:8448/", "desc": "Faktury, smlouvy, protokoly a doklady"},
    "umami": {"title": "Webová analytika (Umami)", "url": f"https://{TAILNET_HOST}:8449/", "desc": "Návštěvnost a konverze firemních webů"},
    "medusa": {"title": "E-shop administrace (Medusa)", "url": f"https://{TAILNET_HOST}:8450/app/", "desc": "Objednávky, katalog, skladové položky a ceníky"},
    "eshop_web": {"title": "E-shop (polarita.eu)", "url": "https://www.polarita.eu/", "desc": "Veřejný obchod Polarita pro zákazníky (Cloudflare)"},
    "web_cenik": {"title": "Firemní web (polarita.cz)", "url": "https://www.polarita.cz/", "desc": "Veřejná prezentace, kalkulačka SVJ a ceník služeb"},
    "konfigurator": {"title": "Konfigurátor Elektro Správa", "url": "/konfigurator", "desc": "Kalkulace měsíčního paušálu pro SVJ a firmy"},
    "spisy": {"title": "Spisy zakázek", "url": "/spisy", "desc": "Evidence firemních spisů POL-RRRR-NNNNN"},
    "lhutnik": {"title": "Lhůtník & revize", "url": "/lhutnik/", "desc": "Hlídání termínů revizí, kalibrací a kontrol"},
    "dohled": {"title": "Stav firemních služeb", "url": "/dohled", "desc": "Živý dohled serveru a kontejnerů (Checkmk)"},
    "planovac": {"title": "Plánovač úloh & sledované weby", "url": "/planovac", "desc": "Živý výpis všech pravidelných úloh (systemd, Moodle, Paperclip) a sledovaných úředních webů"},
    "chyby": {"title": "Hlášení chyb", "url": "/chyby", "desc": "Odeslané i automaticky zachycené chyby (Gitea Issues + Paperclip)"},
    "moodle": {"title": "Akademie Polarita (Moodle)", "url": "https://akademie.polarita.cz/my/", "desc": "Školení BOZP, odborné kurzy a zkoušky"},
    "chatwoot": {"title": "Zákaznická podpora (Chatwoot)", "url": f"https://{TAILNET_HOST}:8453/", "desc": "Dotazy zákazníků a příchozí požadavky"},
    "traccar": {"title": "GPS flotila (Traccar)", "url": f"https://{TAILNET_HOST}:8454/", "desc": "Sledování firemních vozidel a kniha jízd"},
    "gitea": {"title": "Firemní Git (Gitea)", "url": f"https://{TAILNET_HOST}/git/user/oauth2/keycloak", "desc": "Zdrojové kódy, konfigurace a dokumentace"},
    "kc_account": {"title": "Můj účet (Keycloak)", "url": f"{AUTH_ORIGIN}/identita/realms/{REALM}/account/", "desc": "Správa Passkey, YubiKey a aktivních relací"},
    "kc_admin": {"title": "Správa uživatelů (Keycloak Admin)", "url": f"{AUTH_ORIGIN}/identita/admin/{REALM}/console/", "desc": "Administrace rolí, skupin a kanceláří"},
    "hesla": {"title": "Správce hesel (Vaultwarden)", "url": "/hesla/", "desc": "Trezor pro běžná hesla k externím portálům"},
    "telefon_web": {"title": "Telefonní seznam", "url": "/telefon", "desc": "Živý 4místný seznam lidí, kanceláří a 20 ai kolegů (včetně tiskového PDF)"},
    "telefon_pdf": {"title": "Telefonní seznam (PDF)", "url": "/telefon.pdf", "desc": "Tiskový 2stránkový A4 přehled"},
    "posta": {"title": "Pošta info@polarita.cz", "url": "/posta", "desc": "Ostrá schránka Forpsi (read-only IMAP) a schvalované odesílání v Režimu A"},
    "hovory": {"title": "Živé hovory & záznamník", "url": "/hovory", "desc": "Poslech WAV nahrávek, živé přepisy ai a adresář volajících"},
    "ocr_faktur": {"title": "Přijaté faktury OCR", "url": "/ocr-faktur", "desc": "Kontrola ADIS/IČO, 4-eyes schvalování a export ISDOC XML"},
    "cashflow": {"title": "Cash-flow & 4 osy", "url": "/cashflow", "desc": "13týdenní predikce likvidity a detekce nevyfakturovaných spisů"},
    "svj": {"title": "SVJ Portál", "url": "/svj", "desc": "Digitální kniha objektu, požadavky výboru a správa domů"},
    "van_wms": {"title": "Sklad & dodávka (VAN-WMS)", "url": "/van-wms", "desc": "Příjem a výdej materiálu a kabelových bubnů (mm) na zakázku"},
    "bom_ce": {"title": "Kusovníky & CE", "url": "/bom-ce", "desc": "Verzované kusovníky rozváděčů a generování výrobního pasu CE (PDF)"},
}

EXEC_APP_GROUPS: list[tuple[str, str, list[str]]] = [
    ("11", "Oddělení 11 — Vedení a strategie", ["reditelstvi"]),
    ("12", "Oddělení 12 — Marketing, obsah a GEO", ["web_cenik", "umami"]),
    ("13", "Oddělení 13 — E-shop a nákup", ["eshop_web", "medusa"]),
    ("14", "Oddělení 14 — Elektro zakázky, revize, sklad a Akademie", ["spisy", "lhutnik", "svj", "van_wms", "bom_ce", "konfigurator", "moodle"]),
    ("15", "Oddělení 15 — Právo, normy a dokumenty", ["paperless", "vault"]),
    ("16", "Oddělení 16 — Finance, pošta a kancelář", ["posta", "ocr_faktur", "cashflow", "zulip", "chatwoot", "telefon_web", "vikunja"]),
    ("17", "Oddělení 17 — IT, bezpečnost a dohled", ["gitea", "hesla", "kc_admin", "planovac", "chyby"]),
    ("18", "Oddělení 18 — HR, flotila a terén", ["traccar"]),
]

EXEC_DEPT_NOTES: dict[str, str] = {
    "11": "KPI nahoře: Schvalování (Decisions), ai oddělení (Paperclip)",
    "16": "KPI nahoře: Živé hovory & záznamník (/hovory)",
    "17": "KPI nahoře: Stav služeb (Checkmk /dohled)",
    "18": "Sbalitelná sekce dole: Správa zaměstnanců a partnerů",
}

PAPERCLIP_COMPANY = "13f88077-751a-43e1-9b84-3f49b02242a3"


def user_slug(profile: dict[str, Any]) -> str:
    """Kanonická osobní URL: <jmeno-prijmeni>-<4mistne-cislo> (např. vaclav-sercl-1001)."""
    import unicodedata

    raw_name = profile.get("full_name") or profile.get("username") or "uzivatel"
    norm = unicodedata.normalize("NFKD", raw_name)
    ascii_only = "".join(ch for ch in norm if not unicodedata.combining(ch))
    name_part = re.sub(r"[^a-z0-9]+", "-", ascii_only.lower()).strip("-") or "uzivatel"
    emp_id = (profile.get("employee_id") or "").strip()
    if re.fullmatch(r"[1-9][0-9]{3}", emp_id):
        return f"{name_part}-{emp_id}"
    return name_part


METRICS_LOCK = threading.Lock()
CHECKMK_STALE_SECONDS = 180
METRICS_CACHE: dict[str, Any] = {
    "ts": 0.0,
    "samples": {},
    "chk_error": None,
    "data": {
        "decisions_pending": None,
        "ai_total": 20,
        "ai_live": 20,
        "ai_running": 0,
        "routines_active": 7,
        "vm9999_msgs": 0,
        "sip_avail": 0,
        "chk_ok": 0,
        "chk_warn": 0,
        "chk_down": 0,
        "chk_unknown": 0,
        "chk_stale": False,
        "chk_error": None,
        "chk_total": 0,
    },
}


def evaluate_checkmk_samples(
    raw_samples: dict[str, Any] | None,
    *,
    now_ts: float | None = None,
    read_error: str | None = None,
) -> dict[str, Any]:
    """Vyhodnotí čerstvost a stavy sond Checkmk včetně stavu hlavní kontroly Check_MK a _meta."""
    eff_now = float(time.time() if now_ts is None else now_ts)
    warnings: list[str] = []
    if read_error:
        warnings.append(f"Nepodařilo se načíst aktuální stav dohledu ({read_error}).")
    if not isinstance(raw_samples, dict) or not raw_samples:
        if not read_error:
            warnings.append("Soubor dohledu Checkmk je prázdný nebo neplatný.")
        return {
            "rows": [],
            "cnt_ok": 0,
            "cnt_warn": 0,
            "cnt_down": 0,
            "cnt_unknown": 0,
            "total": 0,
            "is_stale": True,
            "warnings": warnings,
            "core_check": None,
            "meta": None,
            "max_age_s": None,
        }

    meta = raw_samples.get("_meta") if isinstance(raw_samples.get("_meta"), dict) else None
    core_check = raw_samples.get("Check_MK") if isinstance(raw_samples.get("Check_MK"), dict) else None

    meta_stale = False
    livestatus_failed = False
    if meta is None:
        meta_stale = True
        warnings.append("Chybí metadata přenosu Checkmk (_meta).")
    else:
        if meta.get("livestatus_ok") is not True:
            livestatus_failed = True
            err_txt = str(meta.get("chyba") or "stav livestatus_ok není potvrzen").strip()
            warnings.append(f"Dotaz na jádro Checkmk (Livestatus) selhal: {err_txt}.")
        written_ts = meta.get("zapsano")
        if isinstance(written_ts, (int, float)) and not isinstance(written_ts, bool) and written_ts > 0:
            meta_age = eff_now - float(written_ts)
            if meta_age > CHECKMK_STALE_SECONDS or meta_age < -60:
                meta_stale = True
                warnings.append(
                    f"Přenos z Checkmk je zastaralý (poslední zápis před {int(max(0.0, meta_age))} s; limit {CHECKMK_STALE_SECONDS} s)."
                )
        else:
            meta_stale = True
            warnings.append("Chybí platný čas zápisu přenosu Checkmk.")

    core_problem = False
    if core_check is None:
        core_problem = True
        warnings.append("Chybí hlavní aktivní kontrola jádra Check_MK.")
    else:
        core_st = core_check.get("stav")
        core_ts = core_check.get("cas")
        core_detail = str(core_check.get("detail") or "").strip()
        if core_st != 0:
            core_problem = True
            warnings.append(
                f"Hlavní aktivní kontrola Check_MK není v pořádku (stav {core_st}"
                + (f": {core_detail}" if core_detail else "")
                + ")."
            )
        if isinstance(core_ts, (int, float)) and not isinstance(core_ts, bool) and core_ts > 0:
            core_age = eff_now - float(core_ts)
            if core_age > CHECKMK_STALE_SECONDS or core_age < -60:
                core_problem = True
                warnings.append(
                    f"Hlavní kontrola Check_MK nemá čerstvé měření (stáří {int(max(0.0, core_age))} s > {CHECKMK_STALE_SECONDS} s)."
                )
        else:
            core_problem = True
            warnings.append("Hlavní kontrola Check_MK nemá platný čas měření.")

    rows: list[dict[str, Any]] = []
    cnt_ok = cnt_warn = cnt_down = cnt_unknown = 0
    max_age_s: int | None = None
    any_row_stale = False

    for name, info in raw_samples.items():
        if name in ("_meta", "Check_MK") or not isinstance(info, dict):
            continue
        try:
            raw_st = int(info.get("stav", 3))
        except (TypeError, ValueError):
            raw_st = 3
        if raw_st not in (0, 1, 2, 3):
            raw_st = 3

        ts_val = info.get("cas")
        age_s: float | None = None
        if isinstance(ts_val, (int, float)) and not isinstance(ts_val, bool) and ts_val > 0:
            age_s = eff_now - float(ts_val)
            age_int = int(max(0.0, age_s))
            if max_age_s is None or age_int > max_age_s:
                max_age_s = age_int

        row_stale = (
            bool(read_error)
            or livestatus_failed
            or meta_stale
            or core_problem
            or (age_s is None)
            or (age_s > CHECKMK_STALE_SECONDS)
            or (age_s < -60)
        )
        if row_stale:
            any_row_stale = True
            eff_st = 3
        else:
            eff_st = raw_st

        if eff_st == 0:
            cnt_ok += 1
        elif eff_st == 1:
            cnt_warn += 1
        elif eff_st == 2:
            cnt_down += 1
        else:
            cnt_unknown += 1

        detail = str(info.get("detail") or "").strip()
        if row_stale:
            if age_s is None:
                stale_note = "Chybí čas měření"
            elif age_s > CHECKMK_STALE_SECONDS or age_s < -60:
                stale_note = f"Zastaralé měření (stáří {int(max(0.0, age_s))} s > {CHECKMK_STALE_SECONDS} s)"
            else:
                stale_note = "Jádro Check_MK nehlásí aktuální stav — výsledek neověřen"
            detail = f"{stale_note}" + (f" · {detail}" if detail else "")

        rows.append(
            {
                "name": name,
                "stav": eff_st,
                "raw_stav": raw_st,
                "cas": ts_val,
                "age_s": int(max(0.0, age_s)) if age_s is not None else None,
                "stale": row_stale,
                "zmeny_pct": info.get("zmeny_pct"),
                "detail": detail,
            }
        )

    if any_row_stale and not (read_error or livestatus_failed or meta_stale):
        warnings.append(
            f"Část nebo všechna měření překročila limit čerstvosti {CHECKMK_STALE_SECONDS} s"
            + (f" (nejstarší {max_age_s} s)." if max_age_s is not None else ".")
        )
    if not rows and not warnings:
        warnings.append("V souboru dohledu nejsou evidovány žádné služby Polarita.")

    is_stale = bool(read_error or livestatus_failed or meta_stale or core_problem or any_row_stale or not rows)
    return {
        "rows": rows,
        "cnt_ok": cnt_ok,
        "cnt_warn": cnt_warn,
        "cnt_down": cnt_down,
        "cnt_unknown": cnt_unknown,
        "total": len(rows),
        "is_stale": is_stale,
        "warnings": warnings,
        "core_check": core_check,
        "meta": meta,
        "max_age_s": max_age_s,
    }


def _refresh_executive_metrics_once() -> None:
    data: dict[str, Any] = {
        "decisions_pending": None,
        "ai_total": 20,
        "ai_live": 20,
        "ai_running": 0,
        "routines_active": 7,
        "vm9999_msgs": 0,
        "sip_avail": 0,
        "chk_ok": 0,
        "chk_warn": 0,
        "chk_down": 0,
        "chk_unknown": 0,
        "chk_stale": False,
        "chk_error": None,
        "chk_total": 0,
    }
    try:
        sql = (
            "SELECT "
            "(SELECT count(*) FROM approvals WHERE status IN ('pending','revision_requested')), "
            "(SELECT count(*) FROM agents), "
            "(SELECT count(*) FROM agents WHERE metadata->>'mode' = 'LIVE'), "
            "(SELECT count(*) FROM agents WHERE status = 'running'), "
            "(SELECT count(*) FROM routines WHERE status = 'active');"
        )
        out = subprocess.check_output(
            ["incus", "exec", "-T", "postgres-test", "--", "su", "-", "postgres", "-c", f"psql -At -F '|' -d db_paperclip -c \"{sql}\""],
            text=True, timeout=8,
        ).strip()
        parts = out.split("|")
        if len(parts) == 5:
            data["decisions_pending"] = int(parts[0])
            data["ai_total"] = int(parts[1])
            data["ai_live"] = int(parts[2])
            data["ai_running"] = int(parts[3])
            data["routines_active"] = int(parts[4])
    except Exception:
        pass

    try:
        ast_out = subprocess.check_output(
            ["incus", "exec", "-T", ASTERISK_CT, "--", "sh", "-c",
             "m=$(ls -1 /var/spool/asterisk/voicemail/polarita/9999/INBOX/msg*.wav 2>/dev/null | wc -l); "
             "c=$(asterisk -rx 'pjsip show contacts' 2>/dev/null | grep -c ' Avail ' || true); "
             "printf '%s|%s\\n' \"$m\" \"$c\""],
            text=True, timeout=8,
        ).strip()
        p = ast_out.split("|")
        if len(p) == 2:
            data["vm9999_msgs"] = int(p[0])
            data["sip_avail"] = int(p[1])
    except Exception:
        pass

    chk_samples: dict[str, Any] = {}
    chk_read_error: str | None = None
    try:
        chk_raw = subprocess.check_output(
            ["incus", "exec", "-T", "reditelstvi-test", "--", "cat", "/usr/local/share/polarita-dohled.json"],
            text=True, timeout=6,
        )
        samples = json.loads(chk_raw)
        if isinstance(samples, dict):
            chk_samples = samples
        else:
            chk_read_error = "Neplatný formát JSON dohledu"
    except Exception as exc:
        chk_read_error = type(exc).__name__

    with METRICS_LOCK:
        effective_samples = chk_samples if chk_samples else dict(METRICS_CACHE.get("samples") or {})
        ev = evaluate_checkmk_samples(effective_samples, read_error=chk_read_error)
        data["chk_total"] = ev["total"]
        data["chk_ok"] = ev["cnt_ok"]
        data["chk_warn"] = ev["cnt_warn"]
        data["chk_down"] = ev["cnt_down"]
        data["chk_unknown"] = ev["cnt_unknown"]
        data["chk_stale"] = ev["is_stale"]
        data["chk_error"] = "; ".join(ev["warnings"]) if ev["warnings"] else None
        METRICS_CACHE["ts"] = time.time()
        METRICS_CACHE["data"] = data
        METRICS_CACHE["chk_error"] = chk_read_error
        if chk_samples:
            METRICS_CACHE["samples"] = chk_samples


def get_checkmk_samples() -> tuple[dict[str, Any], str | None]:
    with METRICS_LOCK:
        cached = dict(METRICS_CACHE.get("samples") or {})
        cached_err = METRICS_CACHE.get("chk_error")
        cached_ts = float(METRICS_CACHE.get("ts") or 0.0)
    if cached_ts > 0 and ((time.time() - cached_ts) < 60 or cached or cached_err):
        return cached, cached_err
    _refresh_executive_metrics_once()
    with METRICS_LOCK:
        return dict(METRICS_CACHE.get("samples") or {}), METRICS_CACHE.get("chk_error")


def _metrics_bg_loop() -> None:
    while True:
        try:
            _refresh_executive_metrics_once()
        except Exception:
            pass
        time.sleep(30)


def get_executive_metrics() -> dict[str, Any]:
    """Vrátí okamžitě poslední živé ukazatele z paměťové cache (obnovované na pozadí každých 30 s)."""
    with METRICS_LOCK:
        data = dict(METRICS_CACHE["data"])
        ts = float(METRICS_CACHE.get("ts") or 0.0)
    if ts > 0 and (time.time() - ts) > CHECKMK_STALE_SECONDS:
        data["chk_stale"] = True
        data["chk_ok"] = 0
        data["chk_unknown"] = int(data.get("chk_total") or 0)
        data["chk_error"] = data.get("chk_error") or "Metriky dohledu v paměti portálu jsou zastaralé."
    return data


def create_paperclip_directive(assignee_pid: str, title: str, description: str, priority: str, created_by: str) -> dict[str, str]:
    """Založí živý úkol v Paperclipu a probudí vybraného ai zaměstnance (výchozí 3101 ai Marek Kovář)."""
    if not re.fullmatch(r"3[1-8][0-9]{2}", assignee_pid):
        raise ValueError("Neplatné 4místné číslo ai zaměstnance.")
    if priority not in ("low", "medium", "high", "urgent"):
        priority = "medium"

    out = subprocess.check_output(
        [
            "incus", "exec", "-T", "postgres-test", "--", "su", "-", "postgres", "-c",
            "psql -At -F '|' -d db_paperclip -c \""
            f"SELECT (SELECT id::text FROM agents WHERE metadata->>'polaritaId' = '{assignee_pid}' LIMIT 1), "
            "(SELECT token FROM session WHERE user_id = '5P0M7QzuIu3w5g4Qser9Ns3ANT9A6QXZ' AND expires_at > now() ORDER BY expires_at DESC LIMIT 1);\"",
        ],
        text=True, timeout=10,
    ).strip()
    parts = out.split("|")
    if len(parts) != 2 or not parts[0] or not parts[1]:
        raise RuntimeError("Nepodařilo se najít agenta nebo aktivní správce relaci v Paperclipu.")
    agent_uuid, tok = parts[0].strip(), parts[1].strip()

    full_desc = f"{description.strip()}\n\n---\n_Zadáno jednatelem ({created_by}) přes Kokpit Polarita._"
    body = {
        "title": title.strip()[:160],
        "description": full_desc,
        "status": "todo",
        "priority": priority,
        "assigneeAgentId": agent_uuid,
    }
    helper = (
        "import base64, hashlib, hmac, http.client, json, sys, urllib.parse\n"
        "req = json.loads(sys.stdin.read())\n"
        "secret = open('/run/secrets/paperclip-auth', 'r', encoding='utf-8').read().strip()\n"
        "tok = req['token']\n"
        "sig = base64.b64encode(hmac.new(secret.encode(), tok.encode(), hashlib.sha256).digest()).decode()\n"
        "val = tok + '.' + urllib.parse.quote(sig, safe='')\n"
        "cookie = f'paperclip-default.session_token={val}; __Secure-paperclip-default.session_token={val}'\n"
        "conn = http.client.HTTPConnection('127.0.0.1', 3100, timeout=30)\n"
        "host = req['host']\n"
        "hdrs = {'Host': host, 'Origin': 'https://' + host, 'X-Forwarded-Proto': 'https', 'Accept': 'application/json', 'Content-Type': 'application/json', 'Cookie': cookie}\n"
        "conn.request('POST', req['path'], json.dumps(req['body']).encode('utf-8'), hdrs)\n"
        "resp = conn.getresponse()\n"
        "raw = resp.read().decode('utf-8', errors='replace')\n"
        "if resp.status >= 400:\n"
        "    raise SystemExit(f'HTTP {resp.status}: {raw[:300]}')\n"
        "print(raw)\n"
    )
    pc_host = f"{TAILNET_HOST}:8445"
    raw = subprocess.check_output(
        ["incus", "exec", "-T", "paperclip-test", "--", "python3", "-c", helper],
        input=json.dumps({
            "token": tok,
            "host": pc_host,
            "path": f"/api/companies/{PAPERCLIP_COMPANY}/issues",
            "body": body,
        }),
        text=True, timeout=35,
    )
    created = json.loads(raw)
    ident = created.get("identifier") or created.get("id") or "POL"
    audit_log({"event": "executive_directive_created", "by": created_by, "assignee": assignee_pid, "issue": ident, "priority": priority})
    threading.Thread(target=_refresh_executive_metrics_once, daemon=True).start()
    return {
        "identifier": str(ident),
        "url": f"https://{pc_host}/POL/issues/{ident}",
        "assignee": assignee_pid,
    }

OFFICE_UI_APPS: dict[str, list[str]] = {
    "11": ["paperclip", "zulip", "vikunja", "vault", "paperless", "moodle", "chatwoot", "medusa", "umami", "traccar", "gitea", "hesla", "planovac"],
    "12": ["zulip", "vikunja", "vault", "umami", "moodle", "hesla"],
    "13": ["zulip", "vikunja", "vault", "medusa", "chatwoot", "moodle", "hesla"],
    "14": ["zulip", "vikunja", "vault", "paperless", "traccar", "moodle", "hesla"],
    "15": ["zulip", "vikunja", "vault", "paperless", "moodle", "hesla"],
    "16": ["zulip", "vikunja", "vault", "paperless", "chatwoot", "moodle", "hesla"],
    "17": ["zulip", "vikunja", "vault", "gitea", "planovac", "moodle", "hesla"],
    "18": ["zulip", "vikunja", "vault", "moodle", "traccar", "hesla"],
}


# =============================================================================
# Generátor QR kódu (knihovna python3-segno — 100% standardní PNG data URI)
# =============================================================================
def qr_svg(text: str, scale: int = 8, border: int = 4) -> str:
    """Vygeneruje ostrý, standardní QR kód jako PNG data URI (ověřeno čtečkou zbarimg)."""
    import segno

    qr = segno.make(text, error="m")
    uri = qr.png_data_uri(scale=scale, border=border, dark="#000000", light="#ffffff")
    return (
        f'<img src="{uri}" width="260" height="260" alt="QR kód pro nastavení Linphone" '
        f'style="display:block;width:260px;height:260px;image-rendering:pixelated;'
        f'background:#ffffff;border-radius:10px;border:1px solid #cbd5e1">'
    )


# =============================================================================
# Audit, SQLite stav jednorázových tokenů a souhlasů
# =============================================================================
def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def audit_log(entry: dict[str, Any]) -> None:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    entry = {"ts": utc_now(), **entry}
    with AUDIT_LOCK:
        with AUDIT_PATH.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry, ensure_ascii=False) + "\n")


def init_db() -> None:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    with DB_LOCK:
        con = sqlite3.connect(DB_PATH)
        try:
            con.executescript(
                """
                CREATE TABLE IF NOT EXISTS sip_qr_tokens (
                    token TEXT PRIMARY KEY,
                    employee_id TEXT NOT NULL,
                    email TEXT NOT NULL,
                    full_name TEXT NOT NULL,
                    created_at INTEGER NOT NULL,
                    expires_at INTEGER NOT NULL,
                    used_at INTEGER
                );
                CREATE TABLE IF NOT EXISTS onboarding_invites (
                    token TEXT PRIMARY KEY,
                    employee_id TEXT NOT NULL,
                    email TEXT NOT NULL,
                    full_name TEXT NOT NULL,
                    employment_type TEXT NOT NULL,
                    office_label TEXT NOT NULL,
                    created_by TEXT NOT NULL,
                    created_at INTEGER NOT NULL,
                    expires_at INTEGER NOT NULL,
                    opened_at INTEGER
                );
                CREATE TABLE IF NOT EXISTS call_recording_consents (
                    employee_id TEXT PRIMARY KEY,
                    email TEXT NOT NULL,
                    consented_at TEXT NOT NULL
                );
                """
            )
            chybnik.init_schema(con)
            con.commit()
        finally:
            con.close()


# =============================================================================
# Keycloak Admin REST klient (ověřené HTTPS/TLS, fail-closed bez plaintext HTTP)
# =============================================================================
def build_keycloak_ssl_context(ca_file: str | None = None) -> ssl.SSLContext:
    """Vytvoří přísný ověřený TLS kontext pro komunikaci s Keycloakem (CERT_REQUIRED + check_hostname)."""
    ca = ca_file if ca_file is not None else (os.environ.get("POLARITA_KEYCLOAK_CA_FILE", "").strip() or None)
    if ca and not Path(ca).is_file():
        raise FileNotFoundError(f"Chybí CA certifikát pro Keycloak: {ca}")
    ctx = ssl.create_default_context(ssl.Purpose.SERVER_AUTH, cafile=ca)
    ctx.check_hostname = True
    ctx.verify_mode = ssl.CERT_REQUIRED
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    return ctx


def resolve_keycloak_base_url(base_url: str | None = None) -> str:
    raw = (
        base_url
        or os.environ.get("POLARITA_KEYCLOAK_URL", "").strip()
        or KEYCLOAK_URL
        or AUTH_ORIGIN
        or DEFAULT_KEYCLOAK_URL
    ).strip().rstrip("/")
    parsed = urlparse(raw)
    scheme = (parsed.scheme or "").lower()
    host = (parsed.hostname or "").strip().lower()
    if not host:
        raise ValueError(f"Neplatná adresa Keycloaku bez hostitele: {raw!r}")
    if scheme == "https":
        return raw
    if scheme == "http":
        if host in KEYCLOAK_LOOPBACK_HOSTS:
            return raw
        raise ValueError(
            f"Nešifrované HTTP připojení ke Keycloaku na nelokální hostitel '{host}' je zakázáno (vyžadováno ověřené HTTPS/TLS)."
        )
    raise ValueError(f"Nepodporované schéma URL pro Keycloak: {scheme!r} (vyžadováno https://).")


def open_keycloak_connection(
    base_url: str | None = None,
    *,
    timeout: float = 15.0,
    ca_file: str | None = None,
) -> tuple[HTTPConnection | HTTPSConnection, str]:
    """Otevře ověřené HTTPS spojení ke Keycloaku (plaintext HTTP povolen jen na loopbacku pro lokální testy)."""
    validated = resolve_keycloak_base_url(base_url)
    parsed = urlparse(validated)
    scheme = parsed.scheme.lower()
    host = parsed.hostname or ""
    base_path = parsed.path.rstrip("/")
    prefix = base_path if base_path.endswith("/identita") else f"{base_path}/identita"
    if scheme == "https":
        ctx = build_keycloak_ssl_context(ca_file=ca_file)
        return HTTPSConnection(host, parsed.port or 443, timeout=timeout, context=ctx), prefix
    return HTTPConnection(host, parsed.port or 80, timeout=timeout), prefix


def get_iam_secret() -> str:
    cred_dir = os.environ.get("CREDENTIALS_DIRECTORY")
    if cred_dir:
        p = Path(cred_dir) / IAM_CLIENT
        if p.is_file():
            return p.read_text(encoding="utf-8").strip()
    return subprocess.check_output(
        ["systemd-creds", "decrypt", f"--name={IAM_CLIENT}", str(IAM_CRED_FILE), "-"],
        text=True,
    ).strip()


def kc_token(base_url: str | None = None, *, ca_file: str | None = None) -> str:
    sec = get_iam_secret()
    conn, prefix = open_keycloak_connection(base_url, timeout=15, ca_file=ca_file)
    body = urlencode({"grant_type": "client_credentials", "client_id": IAM_CLIENT, "client_secret": sec}).encode("utf-8")
    try:
        conn.request(
            "POST",
            f"{prefix}/realms/{REALM}/protocol/openid-connect/token",
            body=body,
            headers={"Content-Type": "application/x-www-form-urlencoded"},
        )
        res = conn.getresponse()
        raw = res.read()
        if res.status != 200:
            raise RuntimeError(f"Keycloak token HTTP {res.status}")
        return json.loads(raw)["access_token"]
    finally:
        conn.close()


def kc_api(
    tok: str,
    method: str,
    path: str,
    data: Any = None,
    *,
    base_url: str | None = None,
    ca_file: str | None = None,
) -> Any:
    conn, prefix = open_keycloak_connection(base_url, timeout=15, ca_file=ca_file)
    hdrs = {"Authorization": f"Bearer {tok}"}
    body = None
    if data is not None:
        hdrs["Content-Type"] = "application/json"
        body = json.dumps(data, ensure_ascii=False).encode("utf-8")
    try:
        conn.request(method, f"{prefix}/admin/realms/{REALM}{path}", body=body, headers=hdrs)
        res = conn.getresponse()
        raw = res.read()
        if res.status >= 400:
            raise RuntimeError(f"Keycloak {method} {path} HTTP {res.status}")
        return json.loads(raw) if raw else None
    finally:
        conn.close()


def fetch_kc_profile(email_or_sub: str) -> dict[str, Any]:
    tok = kc_token()
    user = None
    if "@" in email_or_sub:
        arr = kc_api(tok, "GET", f"/users?{urlencode({'email': email_or_sub, 'exact': 'true'})}") or []
        if arr:
            user = arr[0]
    else:
        try:
            user = kc_api(tok, "GET", f"/users/{email_or_sub}")
        except Exception:
            user = None
    if not user:
        raise LookupError(f"Uživatel '{email_or_sub}' nebyl nalezen v Keycloaku.")
    if not user.get("enabled", False):
        raise PermissionError("Účet je deaktivován.")

    uid = user["id"]
    groups = kc_api(tok, "GET", f"/users/{uid}/groups") or []
    creds = kc_api(tok, "GET", f"/users/{uid}/credentials") or []
    attrs = user.get("attributes") or {}
    emp_id = (attrs.get("employee_id") or [""])[0].strip()
    branch_id = (attrs.get("branch_id") or ["CZ-101"])[0].strip()
    emp_type = (attrs.get("employment_type") or ["EMP"])[0].strip()

    group_paths = sorted(g.get("path", "") for g in groups)
    offices = []
    for gp in group_paths:
        m = re.match(r"^/kancelare/(1[1-8])-", gp)
        if m:
            offices.append(m.group(1))
    is_partner = emp_type == "SUB" or any(gp.startswith("/partneri/") for gp in group_paths)
    is_executive = emp_id == "1001" or "11" in offices
    has_webauthn = any(c.get("type") in ("webauthn", "webauthn-passwordless") for c in creds)

    full_name = f"{user.get('firstName') or ''} {user.get('lastName') or ''}".strip() or user.get("username") or user.get("email") or ""
    return {
        "uid": uid,
        "email": user.get("email") or "",
        "username": user.get("username") or "",
        "full_name": full_name,
        "employee_id": emp_id,
        "branch_id": branch_id,
        "employment_type": emp_type,
        "groups": group_paths,
        "offices": sorted(set(offices)),
        "is_partner": is_partner,
        "is_executive": is_executive,
        "has_webauthn": has_webauthn,
    }


def list_active_kc_users() -> list[dict[str, Any]]:
    tok = kc_token()
    users = kc_api(tok, "GET", "/users?enabled=true&max=200") or []
    out = []
    for u in users:
        attrs = u.get("attributes") or {}
        emp_id = (attrs.get("employee_id") or [""])[0].strip()
        if not emp_id:
            continue
        emp_type = (attrs.get("employment_type") or ["EMP"])[0].strip()
        full_name = f"{u.get('firstName') or ''} {u.get('lastName') or ''}".strip() or u.get("email", "")
        out.append({
            "employee_id": emp_id,
            "email": u.get("email") or "",
            "full_name": full_name,
            "employment_type": emp_type,
        })
    return sorted(out, key=lambda x: x["employee_id"])


def next_free_employee_id() -> str:
    """Najde nejbližší neobsazené 4místné osobní číslo kmenového zaměstnance (1002–1099, bez kolize s 3xxx/5xxx/7xxx–9xxx)."""
    tok = kc_token()
    users = kc_api(tok, "GET", "/users?max=500") or []
    used = {1001}
    for u in users:
        attrs = u.get("attributes") or {}
        raw = (attrs.get("employee_id") or [""])[0].strip()
        if re.fullmatch(r"10[0-9]{2}", raw):
            used.add(int(raw))
    for cand in range(1002, 1100):
        if cand not in used:
            return str(cand)
    return "1100"


OFFICES_LABELS: list[tuple[str, str]] = [
    ("14-elektro-revize", "14 — Elektro služby, projekce, revize a Akademie"),
    ("18-lide-teren", "18 — Lidé, personalistika, BOZP a terén"),
    ("13-eshop-obchod", "13 — E-shop, obchod, nákup a logistika"),
    ("16-finance-kancelar", "16 — Finance, fakturace a kancelář"),
    ("12-marketing", "12 — Marketing, reklama a obsah"),
    ("15-pravo-normy", "15 — Právo, legislativa a technické normy"),
    ("17-it-secops", "17 — IT, vývoj a kyberbezpečnost"),
    ("11-vedeni", "11 — Vedení společnosti"),
]
ALLOWED_OFFICES = {k for k, _ in OFFICES_LABELS}
NOVY_ZAM_SCRIPT = Path("/srv/polarita/infra/produkce/novy-zamestnanec.py")


# =============================================================================
# Šifrované SIP tajemství + živá synchronizace do Asterisku (`pjsip.conf`)
# =============================================================================
def gen_secret(length: int = 20) -> str:
    alphabet = string.ascii_letters + string.digits
    return "".join(secrets.choice(alphabet) for _ in range(length))


def load_sip_store() -> dict[str, Any]:
    raw = subprocess.check_output(
        ["systemd-creds", "decrypt", "--name=sip-creds", str(SIP_CRED_FILE), "-"],
        text=True,
    )
    data = json.loads(raw)
    exts = data.setdefault("extensions", {})
    if "1001" not in exts and data.get("sip_1001_password"):
        exts["1001"] = {
            "password": data["sip_1001_password"],
            "vm_pin": data.get("vm_1001_pin", "000000"),
            "name": "Vaclav Sercl",
        }
    return data


def save_sip_store(data: dict[str, Any]) -> None:
    if "1001" in data.get("extensions", {}):
        data["sip_1001_password"] = data["extensions"]["1001"]["password"]
        data["vm_1001_pin"] = data["extensions"]["1001"]["vm_pin"]
    tmp = SIP_CRED_FILE.with_suffix(".cred.tmp")
    subprocess.run(
        ["systemd-creds", "encrypt", "--name=sip-creds", "-", str(tmp)],
        input=json.dumps(data).encode("utf-8"),
        check=True,
    )
    os.chmod(tmp, 0o600)
    tmp.replace(SIP_CRED_FILE)


def ascii_callerid(name: str) -> str:
    import unicodedata
    norm = unicodedata.normalize("NFKD", name)
    clean = "".join(ch for ch in norm if not unicodedata.combining(ch))
    return re.sub(r'[^A-Za-z0-9 ._-]+', "", clean).strip() or "Polarita"


def sync_asterisk_from_store(data: dict[str, Any]) -> None:
    """Znovu vygeneruje pjsip.conf + voicemail.conf pro všechny aktivní klapky a provede live reload."""
    lines = [
        "[global]",
        "type=global",
        "user_agent=Polarita-PBX",
        "endpoint_identifier_order=username,ip,anonymous",
        "",
        "[transport-udp]",
        "type=transport",
        "protocol=udp",
        "bind=0.0.0.0:5060",
        "local_net=127.0.0.0/8",
        f"external_media_address={TS_IP}",
        f"external_signaling_address={TS_IP}",
        "",
        "[transport-tcp]",
        "type=transport",
        "protocol=tcp",
        "bind=0.0.0.0:5060",
        "local_net=127.0.0.0/8",
        f"external_media_address={TS_IP}",
        f"external_signaling_address={TS_IP}",
        "",
        "[polarita-ep](!)",
        "type=endpoint",
        "context=polarita-interni",
        "disallow=all",
        "allow=opus",
        "allow=alaw",
        "allow=ulaw",
        f"media_address={TS_IP}",
        "direct_media=no",
        "rtp_symmetric=yes",
        "force_rport=yes",
        "rewrite_contact=yes",
        "dtmf_mode=rfc4733",
        "language=en",
        "",
        "[polarita-aor](!)",
        "type=aor",
        "max_contacts=5",
        "remove_existing=yes",
        "qualify_frequency=60",
        "",
    ]

    vm_pin = data.get("vm_1000_pin", "000000")
    vm_lines = [
        "[general]",
        "format=wav",
        "maxmsg=200",
        "maxsecs=300",
        "minsecs=2",
        "attach=no",
        "saycid=no",
        "envelope=no",
        "delete=no",
        "",
        "[polarita]",
        f"9999 => {vm_pin},Spolecny zaznamnik Polarita 9999",
        f"9011 => {vm_pin},Zaznamnik Kancelar 11 Vedeni",
        f"9012 => {vm_pin},Zaznamnik Kancelar 12 Marketing",
        f"9013 => {vm_pin},Zaznamnik Kancelar 13 Eshop",
        f"9014 => {vm_pin},Zaznamnik Kancelar 14 Elektro",
        f"9015 => {vm_pin},Zaznamnik Kancelar 15 Pravo",
        f"9016 => {vm_pin},Zaznamnik Kancelar 16 Finance",
        f"9017 => {vm_pin},Zaznamnik Kancelar 17 IT SecOps",
        f"9018 => {vm_pin},Zaznamnik Kancelar 18 Lide Teren",
        f"3101 => {vm_pin},Marek Kovar CEO 3101",
        f"3201 => {vm_pin},Tomas Dvorak Marketing 3201",
        f"3202 => {vm_pin},Klara Novotna Obsah 3202",
        f"3301 => {vm_pin},Jakub Cerny Eshop 3301",
        f"3302 => {vm_pin},Petra Vesela Nakupci 3302",
        f"3401 => {vm_pin},Pavel Horak Projektant 3401",
        f"3402 => {vm_pin},Radek Benes Rozpoctar 3402",
        f"3403 => {vm_pin},Lukas Kral Revizak 3403",
        f"3404 => {vm_pin},Martin Pokorny Skolitel 3404",
        f"3405 => {vm_pin},Lucie Krejcova Zakazky 3405",
        f"3501 => {vm_pin},Tereza Jelinkova Pravo 3501",
        f"3502 => {vm_pin},Zdenek Fiala Normovac 3502",
        f"3601 => {vm_pin},Eva Kucerova Ucetni 3601",
        f"3602 => {vm_pin},Anna Sedlackova Tajemnik 3602",
        f"3701 => {vm_pin},Ondrej Nemec Programator 3701",
        f"3702 => {vm_pin},Filip Urban Webmaster 3702",
        f"3703 => {vm_pin},Michal Vlcek Spravce site 3703",
        f"3704 => {vm_pin},Roman Hajek Klicnik 3704",
        f"3705 => {vm_pin},Viktor Simek ai provoz 3705",
        f"3801 => {vm_pin},Sarka Benesova Personalista 3801",
    ]

    for ext, info in sorted((data.get("extensions") or {}).items()):
        if not re.fullmatch(r"[1-9][0-9]{3}", ext):
            continue
        cid = ascii_callerid(info.get("name", f"Linka {ext}"))
        mboxes = f"{ext}@polarita,9999@polarita" if ext == "1001" else f"{ext}@polarita"
        lines.extend([
            f"[{ext}](polarita-ep)",
            f"auth={ext}-auth",
            f"aors={ext}",
            f'callerid="{cid}" <{ext}>',
            f"mailboxes={mboxes}",
            "",
            f"[{ext}-auth]",
            "type=auth",
            "auth_type=userpass",
            f"username={ext}",
            f"password={info['password']}",
            "",
            f"[{ext}](polarita-aor)",
            "",
        ])
        vm_lines.append(f"{ext} => {info.get('vm_pin', '000000')},{cid} {ext}")

    # Diagnostická klapka 9099 (mimo lidský rozsah 1001-1099)
    if data.get("sip_1099_password"):
        lines.extend([
            "[9099](polarita-ep)",
            "auth=9099-auth",
            "aors=9099",
            'callerid="Polarita Dohled" <9099>',
            "",
            "[9099-auth]",
            "type=auth",
            "auth_type=userpass",
            "username=9099",
            f"password={data['sip_1099_password']}",
            "",
            "[9099](polarita-aor)",
            "",
        ])

    pjsip_text = "\n".join(lines) + "\n"
    vm_text = "\n".join(vm_lines) + "\n"

    subprocess.run(
        ["incus", "exec", "-T", ASTERISK_CT, "--", "sh", "-c",
         "cat > /etc/asterisk/pjsip.conf && chown asterisk:asterisk /etc/asterisk/pjsip.conf && chmod 640 /etc/asterisk/pjsip.conf"],
        input=pjsip_text,
        text=True,
        check=True,
    )
    subprocess.run(
        ["incus", "exec", "-T", ASTERISK_CT, "--", "sh", "-c",
         "cat > /etc/asterisk/voicemail.conf && chown asterisk:asterisk /etc/asterisk/voicemail.conf && chmod 640 /etc/asterisk/voicemail.conf"],
        input=vm_text,
        text=True,
        check=True,
    )
    subprocess.run(
        ["incus", "exec", "-T", ASTERISK_CT, "--", "sh", "-c",
         "asterisk -rx 'module reload res_pjsip.so' >/dev/null && asterisk -rx 'voicemail reload' >/dev/null"],
        check=True,
    )


def ensure_sip_extension(emp_id: str, full_name: str, rotate: bool = False) -> dict[str, str]:
    with SIP_LOCK:
        data = load_sip_store()
        exts = data.setdefault("extensions", {})
        changed = False
        if emp_id not in exts or rotate:
            old_pin = exts.get(emp_id, {}).get("vm_pin")
            exts[emp_id] = {
                "password": gen_secret(20),
                "vm_pin": old_pin or "".join(secrets.choice(string.digits) for _ in range(6)),
                "name": ascii_callerid(full_name),
            }
            changed = True
        if changed:
            save_sip_store(data)
            sync_asterisk_from_store(data)
        return dict(exts[emp_id])


def create_sip_qr_token(profile: dict[str, Any]) -> tuple[str, int]:
    ensure_sip_extension(profile["employee_id"], profile["full_name"], rotate=False)
    token = secrets.token_urlsafe(24)  # 32 znaků (192 bitů entropie) — kompaktnější, lépe čitelný QR kód
    now = int(time.time())
    exp = now + 300  # 5 minut
    with DB_LOCK:
        con = sqlite3.connect(DB_PATH)
        try:
            # Zneplatni případné starší nevyužité tokeny stejného uživatele
            con.execute(
                "UPDATE sip_qr_tokens SET used_at = ? WHERE employee_id = ? AND used_at IS NULL",
                (now, profile["employee_id"]),
            )
            con.execute(
                "INSERT INTO sip_qr_tokens (token, employee_id, email, full_name, created_at, expires_at, used_at) VALUES (?, ?, ?, ?, ?, ?, NULL)",
                (token, profile["employee_id"], profile["email"], profile["full_name"], now, exp),
            )
            con.commit()
        finally:
            con.close()
    audit_log({"event": "sip_qr_created", "employee_id": profile["employee_id"], "email": profile["email"], "expires_in_sec": 300})
    return token, exp


def consume_sip_qr_token(token: str) -> str | None:
    now = int(time.time())
    with DB_LOCK:
        con = sqlite3.connect(DB_PATH)
        try:
            row = con.execute(
                "SELECT employee_id, email, full_name, expires_at, used_at FROM sip_qr_tokens WHERE token = ?",
                (token,),
            ).fetchone()
            if not row:
                return None
            emp_id, email, full_name, expires_at, used_at = row
            if used_at is not None or now > expires_at:
                return None
            # Burn-after-read: okamžitě spálit token před vydáním XML
            con.execute("UPDATE sip_qr_tokens SET used_at = ? WHERE token = ?", (now, token))
            con.commit()
        finally:
            con.close()

    ext_info = ensure_sip_extension(emp_id, full_name, rotate=False)
    domain = urlparse(PORTAL_ORIGIN).hostname or "firma.polarita.cz"
    cid = html.escape(ascii_callerid(full_name), quote=True)
    pw = html.escape(ext_info["password"], quote=True)
    ext = html.escape(emp_id, quote=True)

    audit_log({"event": "sip_qr_consumed", "employee_id": emp_id, "email": email})
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<config xmlns="http://www.linphone.org/xsds/lpconfig.xsd"
        xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance"
        xsi:schemaLocation="http://www.linphone.org/xsds/lpconfig.xsd lpconfig.xsd">
  <section name="misc">
    <entry name="transient_provisioning" overwrite="true">1</entry>
  </section>
  <section name="sip">
    <entry name="default_proxy" overwrite="true">0</entry>
    <entry name="use_ipv6" overwrite="true">0</entry>
  </section>
  <section name="proxy_0">
    <entry name="reg_identity" overwrite="true">&quot;{cid}&quot; &lt;sip:{ext}@{domain}&gt;</entry>
    <entry name="reg_proxy" overwrite="true">&lt;sip:{domain};transport=udp&gt;</entry>
    <entry name="reg_sendregister" overwrite="true">1</entry>
    <entry name="reg_expires" overwrite="true">3600</entry>
    <entry name="publish" overwrite="true">0</entry>
    <entry name="dial_escape_plus" overwrite="true">0</entry>
  </section>
  <section name="auth_info_0">
    <entry name="username" overwrite="true">{ext}</entry>
    <entry name="userid" overwrite="true">{ext}</entry>
    <entry name="passwd" overwrite="true">{pw}</entry>
    <entry name="realm" overwrite="true">asterisk</entry>
    <entry name="domain" overwrite="true">{domain}</entry>
  </section>
  <section name="sound">
    <entry name="ec_calibrator_status" overwrite="true">0</entry>
  </section>
</config>
"""


def create_onboarding_invite(target: dict[str, Any], created_by: str) -> tuple[str, int]:
    token = secrets.token_urlsafe(32)
    now = int(time.time())
    exp = now + 48 * 3600  # 48 hodin
    office_label = ", ".join(target.get("groups") or []) or target.get("employment_type", "EMP")
    with DB_LOCK:
        con = sqlite3.connect(DB_PATH)
        try:
            # Zneplatni staré pozvánky stejného člověka
            con.execute("DELETE FROM onboarding_invites WHERE email = ?", (target["email"],))
            con.execute(
                "INSERT INTO onboarding_invites (token, employee_id, email, full_name, employment_type, office_label, created_by, created_at, expires_at, opened_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, NULL)",
                (token, target["employee_id"], target["email"], target["full_name"], target["employment_type"], office_label, created_by, now, exp),
            )
            con.commit()
        finally:
            con.close()
    audit_log({"event": "onboarding_invite_created", "target_employee_id": target["employee_id"], "target_email": target["email"], "created_by": created_by})
    return token, exp


def get_consent(emp_id: str) -> str | None:
    with DB_LOCK:
        con = sqlite3.connect(DB_PATH)
        try:
            row = con.execute("SELECT consented_at FROM call_recording_consents WHERE employee_id = ?", (emp_id,)).fetchone()
            return row[0] if row else None
        finally:
            con.close()


def save_consent(emp_id: str, email: str) -> str:
    ts = utc_now()
    with DB_LOCK:
        con = sqlite3.connect(DB_PATH)
        try:
            con.execute(
                "INSERT OR REPLACE INTO call_recording_consents (employee_id, email, consented_at) VALUES (?, ?, ?)",
                (emp_id, email, ts),
            )
            con.commit()
        finally:
            con.close()
    audit_log({"event": "call_recording_consent", "employee_id": emp_id, "email": email})
    return ts


# =============================================================================
# HTML šablony (čisté, responzivní, 0 externích knihoven / CDN)
# =============================================================================
CSS = """
:root { --bg:#f4f7fb; --card:#ffffff; --ink:#0f172a; --muted:#475569; --line:#dbe4ef; --brand:#0b5fff; --ok:#0f766e; --warn:#b45309; --danger:#b91c1c; }
* { box-sizing:border-box; }
body { margin:0; font-family:system-ui,-apple-system,Segoe UI,Roboto,sans-serif; background:var(--bg); color:var(--ink); line-height:1.5; }
.wrap { max-width:980px; margin:0 auto; padding:24px 16px 48px; }
.top { display:flex; flex-wrap:wrap; justify-content:space-between; align-items:center; gap:12px; margin-bottom:20px; }
.brand { font-size:20px; font-weight:700; color:var(--ink); }
.badge { display:inline-block; padding:3px 10px; border-radius:999px; font-size:12px; font-weight:600; background:#e0ecff; color:#0b46b5; }
.badge-ok { background:#dcfce7; color:#166534; }
.badge-warn { background:#fef3c7; color:#92400e; }
.grid { display:grid; grid-template-columns:repeat(auto-fit,minmax(290px,1fr)); gap:16px; margin-bottom:18px; }
.card { background:var(--card); border:1px solid var(--line); border-radius:14px; padding:18px 20px; box-shadow:0 1px 3px rgba(15,23,42,.04); margin-bottom:16px; }
h1 { margin:0 0 6px; font-size:24px; }
h2 { margin:0 0 10px; font-size:18px; }
p { margin:0 0 10px; color:var(--muted); }
.kv { display:grid; grid-template-columns:150px 1fr; gap:6px 12px; font-size:14px; }
.kv dt { color:var(--muted); }
.kv dd { margin:0; font-weight:600; word-break:break-word; }
.btn { display:inline-block; padding:9px 15px; border-radius:9px; border:0; background:var(--brand); color:#fff; font-weight:600; font-size:14px; cursor:pointer; text-decoration:none; }
.btn:hover { filter:brightness(.94); }
.btn-sec { background:#e2e8f0; color:var(--ink); }
.btn-danger { background:var(--danger); color:#fff; }
.apps { display:grid; grid-template-columns:repeat(auto-fill,minmax(210px,1fr)); gap:10px; }
.app-tile { display:block; padding:12px 14px; border:1px solid var(--line); border-radius:10px; text-decoration:none; color:var(--ink); background:#fbfdff; }
.app-tile:hover { border-color:var(--brand); background:#f0f6ff; }
.app-tile strong { display:block; font-size:14px; margin-bottom:3px; }
.app-tile span { font-size:12px; color:var(--muted); }
.alert { padding:12px 14px; border-radius:10px; margin-bottom:14px; font-size:14px; background:#eff6ff; border:1px solid #bfdbfe; color:#1e3a8a; }
.alert-ok { background:#ecfdf5; border-color:#a7f3d0; color:#065f46; }
.alert-warn { background:#fffbeb; border-color:#fde68a; color:#92400e; }
.qr-box { display:flex; flex-wrap:wrap; gap:18px; align-items:center; padding:14px; background:#f8fafc; border:1px dashed #94a3b8; border-radius:12px; margin:12px 0; }
pre, textarea { width:100%; font-family:ui-monospace,SFMono-Regular,Consolas,monospace; font-size:12.5px; background:#0f172a; color:#e2e8f0; padding:12px; border-radius:10px; overflow-x:auto; border:0; }
.row { display:flex; flex-wrap:wrap; gap:10px; align-items:center; margin-top:10px; }
select, input[type=text], input[type=email] { padding:8px 10px; border:1px solid var(--line); border-radius:8px; font-size:14px; background:#fff; width:100%; }
.fgrid { display:grid; grid-template-columns:repeat(auto-fit,minmax(200px,1fr)); gap:10px 14px; margin:12px 0; }
.fgrid label { display:block; font-size:12.5px; font-weight:600; color:var(--muted); margin-bottom:4px; }
hr.sep { border:0; border-top:1px solid var(--line); margin:18px 0; }
code { background:#edf2f7; padding:2px 6px; border-radius:5px; font-size:13px; }
.kpi-stat { display:block; padding:12px 14px; border:1px solid var(--line); border-radius:10px; color:var(--ink); background:#fbfdff; }
.kpi-stat strong { display:block; font-size:22px; margin:2px 0; }
.kpi-stat span { font-size:12px; color:var(--muted); }
.dept-head { margin:18px 0 8px; padding-top:12px; border-top:1px solid var(--line); }
.dept-head:first-of-type { margin-top:8px; padding-top:0; border-top:0; }
.dept-head h3 { margin:0; font-size:15px; color:#1e3a8a; }
.dept-sub { margin:3px 0 0; font-size:12.5px; color:var(--muted); }
.dept-sub code { font-size:11.5px; padding:1px 5px; }
details.acc { padding:0; }
details.acc > summary { list-style:none; cursor:pointer; padding:16px 20px; font-size:16px; font-weight:700; display:flex; justify-content:space-between; align-items:center; gap:10px; user-select:none; }
details.acc > summary::-webkit-details-marker { display:none; }
details.acc > summary::after { content:"▾"; font-size:16px; color:var(--muted); transition:transform .15s ease; }
details.acc[open] > summary::after { transform:rotate(180deg); }
details.acc > summary:hover { background:#f8fafc; border-radius:14px; }
details.acc[open] > summary { border-bottom:1px solid var(--line); border-radius:14px 14px 0 0; }
details.acc > .acc-body { padding:16px 20px 18px; }
"""


_IT_PLANOVAC_IDS: frozenset[str] = frozenset({"3701", "3702", "3703", "3704", "3705"})


def _can_access_planovac(profile: dict[str, Any]) -> bool:
    return bool(
        profile.get("is_executive")
        or "17" in (profile.get("offices") or [])
        or str(profile.get("employee_id") or "").strip() in _IT_PLANOVAC_IDS
    )


def visible_apps_for(profile: dict[str, Any]) -> list[str]:
    if profile["is_partner"]:
        return ["moodle"]
    if profile["is_executive"]:
        return list(OFFICE_UI_APPS["11"])
    seen: list[str] = []
    for off in profile["offices"]:
        for k in OFFICE_UI_APPS.get(off, []):
            if k not in seen:
                seen.append(k)
    if _can_access_planovac(profile) and "planovac" not in seen:
        seen.append("planovac")
    if not seen:
        seen = ["zulip", "vikunja", "moodle", "hesla"]
    return seen


def render_profile_page(
    profile: dict[str, Any],
    *,
    prefix: str = "/muj-profil",
    flash: str = "",
    qr_url: str = "",
    qr_svg_html: str = "",
    invite_info: dict[str, str] | None = None,
    directive_info: dict[str, str] | None = None,
    show_vm_pin: str = "",
    open_section: str = "",
) -> str:
    esc = html.escape
    emp_id = profile["employee_id"] or "—"
    slug = user_slug(profile)
    p = prefix.rstrip("/")
    prehled_url = f"{p}/prehled" if p else "/prehled"
    phone_web_url = f"{p}/telefon/seznam" if p else "/telefon"
    dohled_url = f"{p}/dohled" if p else "/dohled"
    planovac_url = f"{p}/planovac" if p else "/planovac"
    chyby_url = f"{p}/chyby" if p else "/chyby"
    posta_url = f"{p}/posta" if p else "/posta"
    hovory_url = f"{p}/hovory" if p else "/hovory"
    ocr_faktur_url = f"{p}/ocr-faktur" if p else "/ocr-faktur"
    cashflow_url = f"{p}/cashflow" if p else "/cashflow"
    svj_url = f"{p}/svj" if p else "/svj"
    van_wms_url = f"{p}/van-wms" if p else "/van-wms"
    bom_ce_url = f"{p}/bom-ce" if p else "/bom-ce"
    signout_url = f"{p}/oauth2/sign_out?rd=/odhlaseno"
    consent_ts = get_consent(emp_id) if emp_id != "—" else None
    route_overrides = {
        "reditelstvi": prehled_url,
        "telefon_web": phone_web_url,
        "dohled": dohled_url,
        "planovac": planovac_url,
        "chyby": chyby_url,
        "posta": posta_url,
        "hovory": hovory_url,
        "ocr_faktur": ocr_faktur_url,
        "cashflow": cashflow_url,
        "svj": svj_url,
        "van_wms": van_wms_url,
        "bom_ce": bom_ce_url,
    }
    app_keys = visible_apps_for(profile)
    app_tiles = "".join(
        f'<a class="app-tile" href="{esc(route_overrides.get(k, APPS_CATALOG[k]["url"]))}" target="_blank" rel="noopener noreferrer">'
        f'<strong>{esc(APPS_CATALOG[k]["title"])}</strong><span>{esc(APPS_CATALOG[k]["desc"])}</span></a>'
        for k in app_keys if k in APPS_CATALOG
    )

    flash_html = f'<div class="alert alert-ok">{esc(flash)}</div>' if flash else ""
    if directive_info:
        flash_html += (
            f'<div class="alert alert-ok">Pokyn byl úspěšně zadán jako úkol <strong><code>{esc(directive_info["identifier"])}</code></strong> '
            f'pro <code>{esc(directive_info["assignee"])}</code> a agent byl probuzen. '
            f'<a href="{esc(directive_info["url"])}" target="_blank" rel="noopener noreferrer"><strong>Otevřít úkol v Paperclipu →</strong></a></div>'
        )
    webauthn_badge = (
        '<span class="badge badge-ok">YubiKey / Passkey aktivní</span>'
        if profile["has_webauthn"]
        else '<span class="badge badge-warn">Doporučeno přidat Passkey / YubiKey</span>'
    )

    flash_low = flash.lower()
    phone_open = bool(
        qr_url
        or qr_svg_html
        or show_vm_pin
        or open_section == "phone"
        or (flash and any(w in flash_low for w in ("linphone", "sip", "qr", "hovor")))
    )
    exec_open = bool(
        invite_info
        or open_section == "exec"
        or (flash and any(w in flash_low for w in ("účet", "pozvánk", "deaktiv", "zaměstn")))
    )

    # Sekce Telefon (Linphone QR — bez duplicitních tlačítek na telefonní seznam)
    if not re.fullmatch(r"[1-9][0-9]{3}", emp_id):
        phone_section = '<p>Váš účet zatím nemá přidělené 4místné osobní číslo (klapku). Kontaktujte jednatele.</p>'
    elif not consent_ts:
        phone_section = f"""
        <div class="alert alert-warn">
          Před prvním vygenerováním jednorázového QR kódu pro firemní telefon potvrďte seznámení s tím, že vnější a recepční hovory na lince <code>1000</code> jsou nahrávány a přepisovány dle provozního řádu Polarita s.r.o. (vnitřní hovory a kanál zaměstnance nikdy nepodléhají emoční analýze).
        </div>
        <form method="post" action="{p}/souhlas-hovory">
          <button class="btn" type="submit">Potvrzuji seznámení a chci nastavit telefon (klapka {esc(emp_id)})</button>
        </form>
        """
    else:
        qr_block = ""
        if qr_url and qr_svg_html:
            qr_block = f"""
            <div class="qr-box">
              <div>{qr_svg_html}</div>
              <div style="flex:1;min-width:240px">
                <strong>Jednorázový QR kód připraven (platnost 5 minut)</strong>
                <p style="margin-top:6px">1. Na mobilu/PC mějte zapnutý <strong>Tailscale</strong>.<br>
                2. Otevřete aplikaci <strong>Linphone</strong> a přímo na přihlašovací obrazovce klepněte na <strong>Načíst QR kód</strong> <em>(u starší verze: Načíst vzdálenou konfiguraci → Naskenovat QR kód)</em>.<br>
                3. Po 1 načtení se odkaz automaticky zničí (<em>burn-after-read</em>). Potom zkuste vytočit <code>9000</code> (echo test).</p>
                <p style="font-size:12px">Záložní odkaz (nebo ruční nastavení účtu 3. strany — uživatel <code>{esc(emp_id)}</code>, doména <code>firma.polarita.cz</code>, UDP 5060):<br><code>{esc(qr_url)}</code></p>
              </div>
            </div>
            """
        vm_block = f'<div class="alert">PIN hlasové schránky (vlastní <code>9001</code> / firemní <code>9002</code>): <code>{esc(show_vm_pin)}</code></div>' if show_vm_pin else ""
        phone_section = f"""
        <p>Vaše přidělená linka je <strong><code>{esc(emp_id)}</code></strong> (seznámení potvrzeno {esc(consent_ts[:10])}).<br>
        <strong>4místný telefonní seznam:</strong> recepce <code>1000</code> · kmenoví lidé <code>1001–1099</code> · brigádníci/partneři <code>5xxx</code> · ai kolegové <code>3101–3801</code> (CEO <code>3101</code>, tajemnice <code>3602</code>, obecná ai <code>3000</code>) · kanceláře <code>7011–7018</code> · porady <code>8000</code> / <code>8011–8018</code> · echo test <code>9000</code> · vlastní schránka <code>9001</code> · poslech firemního záznamníku <code>9002</code> · záznamníky kanceláří <code>9011–9018</code> · společný firemní záznamník <code>9999</code>.</p>
        {qr_block}
        {vm_block}
        <div class="row">
          <form method="post" action="{p}/telefon/qr"><button class="btn" type="submit">Vygenerovat jednorázový QR kód pro Linphone</button></form>
          <form method="post" action="{p}/telefon/pin"><button class="btn btn-sec" type="submit">Zobrazit PIN schránky</button></form>
          <form method="post" action="{p}/telefon/rotovat" onsubmit="return confirm('Opravdu otočit SIP heslo? Starý telefon přestane volat, dokud nenaskenujete nový QR kód.');">
            <button class="btn btn-danger" type="submit">Ztracený telefon — otočit SIP heslo</button>
          </form>
        </div>
        """

    # Sekce Vedení: Přijetí nového člověka + Pozvánky + Bezpečný odchod (jen STAT-1001 / Vedení 11)
    exec_section = ""
    if profile["is_executive"]:
        users = list_active_kc_users()
        next_cislo = next_free_employee_id()
        opts = "".join(
            f'<option value="{esc(u["email"])}">{esc(u["employment_type"])}-{esc(u["employee_id"])} · {esc(u["full_name"])} ({esc(u["email"])})</option>'
            for u in users
        )
        leaver_opts = "".join(
            f'<option value="{esc(u["email"])}">{esc(u["employment_type"])}-{esc(u["employee_id"])} · {esc(u["full_name"])} ({esc(u["email"])})</option>'
            for u in users if u["employee_id"] != "1001" and u["email"] != profile["email"]
        )
        office_opts = "".join(
            f'<option value="{esc(k)}">{esc(lbl)}</option>'
            for k, lbl in OFFICES_LABELS
        )
        inv_block = ""
        if invite_info:
            inv_block = f"""
            <div class="alert alert-ok">Pozvánka pro <strong>{esc(invite_info['full_name'])}</strong> byla vystavena (platnost 48 hodin).</div>
            <p><strong>Odkaz pozvánky:</strong> <code>{esc(invite_info['url'])}</code></p>
            <p><strong>Text do E-mailu (připraveno ke zkopírování):</strong></p>
            <textarea rows="9" readonly>{esc(invite_info['email_text'])}</textarea>
            <p style="margin-top:10px"><strong>Krátká SMS pozvánka:</strong></p>
            <textarea rows="3" readonly>{esc(invite_info['sms_text'])}</textarea>
            """
        leaver_block = ""
        if leaver_opts:
            leaver_block = f"""
            <hr class="sep">
            <h3 style="margin:0 0 8px;font-size:15px">Bezpečný odchod / deaktivace přístupu (Leaver)</h3>
            <p>Okamžitě deaktivuje účet v Keycloaku (se zachováním auditu), odhlásí relace, odebere YubiKey/Passkey, deaktivuje Zulip, smaže SIP klapku z Asterisku a zneplatní všechny pozvánky i QR tokeny.</p>
            <form method="post" action="{p}/vedeni/odchod" class="row" onsubmit="return confirm('Opravdu okamžitě deaktivovat vybranou osobu a zneplatnit všechny její přístupy?');">
              <select name="email" style="max-width:440px">{leaver_opts}</select>
              <button class="btn btn-danger" type="submit">Deaktivovat účet a odebrat přístupy</button>
            </form>
            """
        exec_section = f"""
        <details class="card acc"{' open' if exec_open else ''}>
          <summary>Správa zaměstnanců a partnerů (nábor / deaktivace)</summary>
          <div class="acc-body">
            <p>Jedním kliknutím založí centrální účet v Keycloaku (s povinným Passkey/YubiKey), účet v Zulipu (u zaměstnanců), aktivní telefonní klapku v Asterisku a rovnou vygeneruje 48h nástupní pozvánku do E-mailu i SMS.</p>
            <form method="post" action="{p}/vedeni/prijmout">
              <div class="fgrid">
                <div><label for="jmeno">Jméno</label><input id="jmeno" name="jmeno" type="text" required placeholder="Jan"></div>
                <div><label for="prijmeni">Příjmení</label><input id="prijmeni" name="prijmeni" type="text" required placeholder="Novák"></div>
                <div><label for="cislo">Osobní číslo / SIP klapka</label><input id="cislo" name="cislo" type="text" required value="{esc(next_cislo)}" pattern="[1-9][0-9]{{3}}"></div>
                <div><label for="typ">Typ spolupráce</label>
                  <select id="typ" name="typ">
                    <option value="EMP">EMP — kmenový zaměstnanec (HPP)</option>
                    <option value="BRI">BRI — brigádník (DPP / DPČ)</option>
                    <option value="SUB">SUB — externí partner / OSVČ (jen Moodle + telefon)</option>
                  </select>
                </div>
                <div><label for="kancelar">Kancelář / oddělení</label><select id="kancelar" name="kancelar">{office_opts}</select></div>
                <div><label for="pobocka">Pobočka</label><input id="pobocka" name="pobocka" type="text" required value="CZ-101" pattern="[A-Z]{{2}}-[1-9][0-9]{{2}}"></div>
                <div><label for="email_custom">Vlastní e-mail (nepovinné — 1. osoba dostane jmeno.prijmeni@polarita.cz, shoda jména automaticky s osobním číslem)</label><input id="email_custom" name="email" type="email" placeholder="ponechte prázdné pro automatický firemní"></div>
              </div>
              <button class="btn" type="submit">Přijmout a vystavit pozvánku (Keycloak + Zulip + Asterisk + QR)</button>
            </form>

            <hr class="sep">
            <h3 style="margin:0 0 8px;font-size:15px">Znovu vystavit 48h pozvánku existující osobě</h3>
            <form method="post" action="{p}/pozvanka/vytvorit" class="row">
              <select name="email" style="max-width:440px">{opts}</select>
              <button class="btn btn-sec" type="submit">Vystavit pozvánku (E-mail + SMS)</button>
            </form>
            {inv_block}
            {leaver_block}
          </div>
        </details>
        """

    # Kompaktní obchodní KPI lišta (živé přehledové hodnoty bez duplicitních odkazů;
    # moduly Vlny 3+4 jsou přímo v 8 odděleních EXEC_APP_GROUPS bez duplicitního
    # polarita_vlna34_portal.render_kokpit_vlna34_cards(prefix=prefix))
    business_kpi_html = ""
    bkpi = get_business_kpi(profile)
    if bkpi:
        fmt_kc = lambda n: f"{int(n or 0):,}".replace(",", " ") + " Kč"
        kpi_boxes = []
        if bkpi.get("rozsah_opravneni") == "plny":
            mrr_czk = fmt_kc(bkpi.get("aktivni_mrr_czk", 0))
            mrr_n = int(bkpi.get("aktivni_mrr_pocet", 0))
            due_n = int(bkpi.get("po_splatnosti_pocet", 0))
            due_czk = fmt_kc(bkpi.get("po_splatnosti_czk", 0))
            due_style = "border-color:#fca5a5;background:#fef2f2" if due_n > 0 else "border-color:#86efac;background:#f0fdf4"
            kpi_boxes.append(
                f'<a class="app-tile" href="{esc(APPS_CATALOG["spisy"]["url"])}?pohled=pausaly" target="_blank" rel="noopener noreferrer" style="border-color:#86efac;background:#f0fdf4">'
                f'<span style="font-size:11.5px;font-weight:700;text-transform:uppercase;color:#166534">Aktivní MRR paušály</span>'
                f'<strong style="font-size:20px;margin:2px 0;color:#166534">{esc(mrr_czk)} / měs.</strong>'
                f'<span>Aktivních smluv: {mrr_n} · klientů: {int(bkpi.get("klienti_pocet", 0))} →</span></a>'
            )
            kpi_boxes.append(
                f'<a class="app-tile" href="{esc(cashflow_url)}#po-splatnosti" target="_blank" rel="noopener noreferrer" style="{due_style}">'
                f'<span style="font-size:11.5px;font-weight:700;text-transform:uppercase;color:#475569">Faktury po splatnosti</span>'
                f'<strong style="font-size:20px;margin:2px 0;color:{"#991b1b" if due_n > 0 else "#166534"}">{due_n} · {esc(due_czk)}</strong>'
                f'<span>{"Vyžaduje kontrolu (3601 / ORG-UOL) →" if due_n > 0 else "Vše v termínu splatnosti →"}</span></a>'
            )
        rev30 = int(bkpi.get("revize_do_30_dnu", 0))
        rev_late = int(bkpi.get("revize_po_lhute", 0))
        rev_style = "border-color:#fcd34d;background:#fffbeb" if rev30 > 0 else "border-color:#86efac;background:#f0fdf4"
        kpi_boxes.append(
            f'<a class="app-tile" href="{esc(APPS_CATALOG["lhutnik"]["url"])}?filtr=do-30-dnu" target="_blank" rel="noopener noreferrer" style="{rev_style}">'
            f'<span style="font-size:11.5px;font-weight:700;text-transform:uppercase;color:#475569">Revize končící ≤ 30 dnů</span>'
            f'<strong style="font-size:20px;margin:2px 0;color:{"#92400e" if rev30 > 0 else "#166534"}">{rev30}</strong>'
            f'<span>Po lhůtě: {rev_late} · spisů celkem: {int(bkpi.get("spisy_celkem", 0))} →</span></a>'
        )
        business_kpi_html = (
            '<div class="card" style="padding:14px 16px;margin-bottom:16px">'
            '<div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:10px">'
            '<strong style="font-size:13px;text-transform:uppercase;letter-spacing:.3px;color:#334155">Obchodní a provozní přehled (živá data z db_erp_lhutnik)</strong>'
            f'<span style="font-size:12px;color:#64748b">Oprávnění: {esc(bkpi.get("rozsah_opravneni", ""))} · {bkpi.get("query_ms", 0)} ms</span>'
            '</div>'
            f'<div class="grid" style="grid-template-columns:repeat(auto-fit,minmax(205px,1fr));margin-bottom:0">{"".join(kpi_boxes)}</div>'
            '</div>'
        )

    # Kokpit jednatele (horní sekce pouze pro STAT-1001 / Vedení 11)
    cockpit_top = ""
    directive_card_html = ""
    apps_card_html = f"""
    <div class="card">
      <h2>Moje firemní aplikace (podle vaší role)</h2>
      <p>Všechny níže uvedené systémy používají vaše jednotné přihlášení Polarita — žádné samostatné heslo nepotřebujete.</p>
      <div class="apps">{app_tiles}</div>
    </div>
    """
    if profile["is_executive"]:
        m = get_executive_metrics()
        dec_n = m["decisions_pending"]
        dec_val = str(dec_n) if dec_n is not None else "—"
        dec_style = "border-color:#f59e0b;background:#fffbeb" if (dec_n or 0) > 0 else "border-color:#86efac;background:#f0fdf4"
        chk_style = (
            "border-color:#fca5a5;background:#fef2f2" if (m["chk_down"] > 0 or m.get("chk_stale") or m.get("chk_error"))
            else (
                "border-color:#fcd34d;background:#fffbeb" if (m["chk_warn"] > 0 or m.get("chk_unknown", 0) > 0)
                else ("border-color:#86efac;background:#f0fdf4" if m["chk_total"] > 0 else "border-color:#cbd5e1;background:#f8fafc")
            )
        )
        vm_style = "border-color:#93c5fd;background:#eff6ff" if m["vm9999_msgs"] > 0 else ""

        ai_opts = "".join(
            f'<option value="{esc(ext)}"{" selected" if ext == "3101" else ""}>'
            f'{esc(ext)} · ai {esc(name)} — {esc(role)}{" (deleguje dál)" if ext == "3101" else ""}</option>'
            for ext, name, _sysid, role, _dept in AI_DIRECTORY
        )

        cockpit_top = f"""
        <div class="card" style="background:linear-gradient(135deg,#0f172a 0%,#1e3a8a 100%);color:#fff;border:0">
          <div style="display:flex;flex-wrap:wrap;justify-content:space-between;align-items:center;gap:14px">
            <div>
              <div style="font-size:12px;color:#bfdbfe;font-weight:600;letter-spacing:.3px">KOKPIT JEDNATELE · POLARITA s.r.o.</div>
              <h1 style="margin:2px 0 0;color:#fff">{esc(profile['full_name'])} <span class="badge" style="background:#dbeafe;color:#1e3a8a">{esc(profile['employment_type'])}-{esc(emp_id)}</span></h1>
              <div style="font-size:12.5px;color:#cbd5e1;margin-top:4px">Osobní adresa: <code style="background:rgba(255,255,255,.15);color:#fff">/{esc(slug)}</code> · klapka <code style="background:rgba(255,255,255,.15);color:#fff">{esc(emp_id)}</code> · {esc(profile['email'])}</div>
            </div>
            <img src="{p}/brand/polarita-logo.jpg" alt="Polarita s.r.o." style="height:50px;width:auto;background:#fff;padding:4px 10px;border-radius:8px;object-fit:contain;display:block">
          </div>
        </div>

        <div class="grid" style="grid-template-columns:repeat(auto-fit,minmax(205px,1fr))">
          <a class="app-tile" href="{esc(APPS_CATALOG['decisions']['url'])}" target="_blank" rel="noopener noreferrer" style="{dec_style}">
            <span style="font-size:11.5px;font-weight:700;text-transform:uppercase;color:#475569">Ke schválení (Decisions)</span>
            <strong style="font-size:24px;margin:2px 0">{esc(dec_val)}</strong>
            <span>{"Čeká na podpis jednatele" if (dec_n or 0) > 0 else "Fronta je čistá"}</span>
          </a>
          <a class="app-tile" href="{esc(APPS_CATALOG['paperclip']['url'])}" target="_blank" rel="noopener noreferrer" style="border-color:#93c5fd;background:#eff6ff">
            <span style="font-size:11.5px;font-weight:700;text-transform:uppercase;color:#1e3a8a">ai oddělení (Paperclip)</span>
            <strong style="font-size:24px;margin:2px 0;color:#1d4ed8">{m['ai_live']}/{m['ai_total']} LIVE</strong>
            <span>Právě pracuje: {m['ai_running']} · aktivní hlídky: {m['routines_active']}</span>
          </a>
          <a class="app-tile" href="{hovory_url}" target="_blank" rel="noopener noreferrer" style="{vm_style}">
            <span style="font-size:11.5px;font-weight:700;text-transform:uppercase;color:#475569">Živé hovory &amp; záznamník</span>
            <strong style="font-size:24px;margin:2px 0">{m['vm9999_msgs']} zpráv</strong>
            <span>Připojených telefonů: {m['sip_avail']} · nahrávky a přepisy</span>
          </a>
          <a class="app-tile" href="{dohled_url}" target="_blank" rel="noopener noreferrer" style="{chk_style}">
            <span style="font-size:11.5px;font-weight:700;text-transform:uppercase;color:#475569">Stav služeb (Checkmk)</span>
            <strong style="font-size:24px;margin:2px 0">{m['chk_ok']}/{m['chk_total']} OK</strong>
            <span>Upozornění: {m['chk_warn']} · výpadky: {m['chk_down']} · neznámé/zastaralé: {m.get('chk_unknown', 0)}</span>
          </a>
        </div>
        """

        directive_card_html = f"""
        <div class="card" style="border-color:#93c5fd">
          <h2>Zadat pokyn firmě (Paperclip)</h2>
          <p>Napište požadavek normálně česky. <strong>ai Marek Kovář (3101)</strong> jej automaticky rozpadne a deleguje příslušným kancelářím (<code>3201–3801</code>), případně můžete vybrat přímo konkrétního specialistu.</p>
          <form method="post" action="{p}/vedeni/ukol">
            <div class="fgrid">
              <div style="grid-column:span 2"><label for="dir_assignee">Komu zadat</label><select id="dir_assignee" name="assignee">{ai_opts}</select></div>
              <div><label for="dir_prio">Priorita</label>
                <select id="dir_prio" name="priority">
                  <option value="medium" selected>Běžná (medium)</option>
                  <option value="high">Vysoká (high)</option>
                  <option value="urgent">Urgentní (urgent)</option>
                </select>
              </div>
              <div style="grid-column:1 / -1"><label for="dir_title">Stručný název pokynu</label><input id="dir_title" name="title" type="text" required maxlength="160" placeholder="Např. Připravit přehled prošlých revizí za tento měsíc"></div>
              <div style="grid-column:1 / -1"><label for="dir_desc">Podrobný popis požadavku</label><textarea id="dir_desc" name="description" rows="3" required style="background:#fff;color:var(--ink);border:1px solid var(--line);font-family:inherit;font-size:14px" placeholder="Popište, co přesně má firma udělat a v jaké formě chcete výstup..."></textarea></div>
            </div>
            <button class="btn" type="submit">Odeslat pokyn do firmy a probudit ai</button>
          </form>
        </div>
        """

        grouped_sections = []
        for dept_code, g_title, keys in EXEC_APP_GROUPS:
            g_tiles = []
            for k in keys:
                if k not in APPS_CATALOG:
                    continue
                href = route_overrides.get(k, APPS_CATALOG[k]["url"])
                g_tiles.append(
                    f'<a class="app-tile" href="{esc(href)}" target="_blank" rel="noopener noreferrer">'
                    f'<strong>{esc(APPS_CATALOG[k]["title"])}</strong><span>{esc(APPS_CATALOG[k]["desc"])}</span></a>'
                )
            dept_agents = [
                f'<code>{esc(ext)}</code> ai {esc(name)} ({esc(role)})'
                for ext, name, _sysid, role, dept in AI_DIRECTORY
                if dept == dept_code
            ]
            sub_parts = []
            if dept_agents:
                sub_parts.append("ai kolegové: " + " · ".join(dept_agents))
            dept_note = EXEC_DEPT_NOTES.get(dept_code)
            if dept_note:
                sub_parts.append(f"<em>{esc(dept_note)}</em>")
            sub_html = f'<div class="dept-sub">{" — ".join(sub_parts)}</div>' if sub_parts else ""
            grouped_sections.append(
                f'<div class="dept-head"><h3>{esc(g_title)}</h3>{sub_html}</div>'
                f'<div class="apps">{"".join(g_tiles)}</div>'
            )
        apps_card_html = f"""
        <div class="card">
          <h2>Firemní systémy a aplikace podle 8 oddělení (11–18)</h2>
          <p>Jednotné přihlášení přes Keycloak SSO — všechny ostré nástroje Polarity rozdělené podle kanonických oddělení a jejich ai kolegů (každý systém přesně 1×).</p>
          {''.join(grouped_sections)}
        </div>
        """

    groups_text = ", ".join(profile["groups"]) if profile["groups"] else "—"
    personal_card_html = "" if profile["is_executive"] else f"""
    <div class="card">
      <h1>{esc(profile['full_name'])} <span class="badge">{esc(profile['employment_type'])}-{esc(emp_id)}</span></h1>
      <dl class="kv" style="margin-top:12px">
        <dt>Osobní adresa</dt><dd><code>/{esc(slug)}</code></dd>
        <dt>Firemní e-mail</dt><dd>{esc(profile['email'])}</dd>
        <dt>Osobní číslo / klapka</dt><dd><code>{esc(emp_id)}</code></dd>
        <dt>Pobočka</dt><dd>{esc(profile['branch_id'])}</dd>
        <dt>Kancelář / role IAM</dt><dd>{esc(groups_text)}</dd>
        <dt>Zabezpečení účtu</dt><dd>{webauthn_badge}</dd>
      </dl>
    </div>
    """
    top_right_extra = (
        ""
        if profile["is_executive"]
        else (
            f'<a class="btn btn-sec" href="{esc(chyby_url)}" target="_blank" rel="noopener noreferrer">Hlášení chyb</a>'
            f'<a class="btn btn-sec" href="{phone_web_url}" target="_blank" rel="noopener noreferrer">Telefonní seznam</a>'
        )
    )
    return f"""<!doctype html>
<html lang="cs">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width,initial-scale=1">
  <title>{esc(profile['full_name'])} ({esc(emp_id)}) · Polarita s.r.o.</title>
  <link rel="icon" type="image/jpeg" href="{p}/brand/polarita-logo.jpg">
  <style>{CSS}</style>
</head>
<body>
  <div class="wrap">
    <div class="top">
      <div style="display:flex;align-items:center;gap:12px;flex-wrap:wrap">
        <img src="{p}/brand/polarita-logo.jpg" alt="Polarita s.r.o." style="height:44px;width:auto;background:#fff;padding:3px 9px;border-radius:8px;border:1px solid var(--line);object-fit:contain;display:block">
        <div>
          <div class="brand">Polarita s.r.o. · {"Kokpit jednatele &amp; osobní profil" if profile["is_executive"] else "Osobní profil a aplikace"}</div>
          <p style="margin:2px 0 0;font-size:13px">Jednotný personalizovaný firemní portál (Keycloak SSO · 4místná číselná soustava)</p>
        </div>
      </div>
      <div class="row" style="margin:0">
        <button type="button" id="cmdk-open" class="btn btn-sec" style="background:#eef6ff;border-color:#93c5fd;color:#1e3a8a">🔍 Hledat vše (⌘K / Ctrl+K)</button>
        {top_right_extra}
        <a class="btn btn-sec" href="{signout_url}">Odhlásit se</a>
      </div>
    </div>

    {flash_html}
    {cockpit_top}
    {business_kpi_html}
    {personal_card_html}
    {apps_card_html}
    {directive_card_html}

    <details class="card acc"{' open' if phone_open else ''}>
      <summary>Firemní telefon (Linphone — nastavení 1 QR kódem)</summary>
      <div class="acc-body">
        {phone_section}
      </div>
    </details>

    <details class="card acc">
      <summary>Můj účet, identita a zabezpečení (Keycloak SSO / Passkey)</summary>
      <div class="acc-body">
        <dl class="kv" style="margin-bottom:12px">
          <dt>Osobní adresa</dt><dd><code>/{esc(slug)}</code></dd>
          <dt>Firemní e-mail</dt><dd><code>{esc(profile['email'])}</code></dd>
          <dt>Osobní číslo / klapka</dt><dd><code>{esc(emp_id)}</code> · pobočka {esc(profile['branch_id'])}</dd>
          <dt>Kancelář / role IAM</dt><dd>{esc(groups_text)}</dd>
          <dt>Zabezpečení účtu</dt><dd>{webauthn_badge}</dd>
        </dl>
        <a class="btn btn-sec" href="{esc(APPS_CATALOG['kc_account']['url'])}" target="_blank" rel="noopener noreferrer">Otevřít správu mého účtu / Passkey v Keycloaku</a>
      </div>
    </details>

    {exec_section}
  </div>
  <div id="cmdk-overlay" data-tailnet="{esc(TAILNET_HOST)}" data-api-base="{p}/api/hledat" hidden style="position:fixed;inset:0;background:rgba(15,23,42,.55);z-index:9999;display:none;align-items:flex-start;justify-content:center;padding-top:10vh">
    <div style="width:min(680px,92vw);background:#fff;border-radius:12px;box-shadow:0 20px 50px rgba(0,0,0,.28);overflow:hidden;border:1px solid #cbd5e1">
      <div style="padding:12px 14px;border-bottom:1px solid #e2e8f0;display:flex;gap:8px;align-items:center">
        <span style="font-size:16px">🔍</span>
        <input id="cmdk-input" type="search" autocomplete="off" placeholder="Hledat klienty/SVJ, objekty, spisy POL-..., IČO, faktury, lhůty i Vault…" style="border:0;outline:0;width:100%;font-size:15px;padding:4px">
        <kbd style="font-size:11px;padding:2px 6px;border:1px solid #cbd5e1;border-radius:4px;color:#64748b">Esc</kbd><button id="cmdk-close" type="button" aria-label="Zavřít vyhledávání" style="border:0;background:transparent;font-size:18px;line-height:1;padding:2px 6px;color:#64748b;cursor:pointer">✕</button>
      </div>
      <div id="cmdk-results" style="max-height:55vh;overflow-y:auto"></div>
      <div id="cmdk-meta" style="padding:8px 14px;font-size:12px;color:#64748b;background:#f8fafc;border-top:1px solid #e2e8f0"></div>
    </div>
  </div>
  <script src="{p}/kokpit-cmdk.js" defer></script>
  <script src="{p}/kokpit-hlas.js" data-api-base="{p}/api/hlas" data-worklet-url="{p}/kokpit-hlas-worklet.js" defer></script>
  <script src="{p}/chybnik-widget.js" data-api-base="{p}/api/chyby" data-app="portal" data-release="Polarita-5.7" defer></script>
</body>
</html>
"""


AI_DIRECTORY: list[tuple[str, str, str, str, str]] = [
    ("3101", "Marek Kovář", "ceo", "Výkonný ředitel provozu (CEO)", "11"),
    ("3201", "Tomáš Dvořák", "marketing", "Marketing a kampaně", "12"),
    ("3202", "Klára Novotná", "obsah-geo", "Obsah, SEO a GEO", "12"),
    ("3301", "Jakub Černý", "eshop", "Správce e-shopu a obchodu", "13"),
    ("3302", "Petra Veselá", "nakupci", "Nákupčí a skladová logistika", "13"),
    ("3401", "Pavel Horák", "projektant", "Projektant elektro", "14"),
    ("3402", "Radek Beneš", "rozpoctar", "Rozpočtář a kalkulace", "14"),
    ("3403", "Lukáš Král", "revizak", "Podpora revizí elektro", "14"),
    ("3404", "Martin Pokorný", "skolitel", "Školitel Akademie Polarita", "14"),
    ("3405", "Lucie Krejčová", "zakazky", "Koordinace zakázek a spisů", "14"),
    ("3501", "Tereza Jelínková", "pravni-specialista", "Právní a smluvní podpora", "15"),
    ("3502", "Zdeněk Fiala", "normovac", "Metodik technických norem", "15"),
    ("3601", "Eva Kučerová", "ucetni", "Účetní a fakturační agenda", "16"),
    ("3602", "Anna Sedláčková", "tajemnik", "Tajemnice, podatelna a recepce", "16"),
    ("3701", "Ondřej Němec", "programator", "Programátor a integrace", "17"),
    ("3702", "Filip Urban", "webmaster", "Webmaster", "17"),
    ("3703", "Michal Vlček", "spravce-site", "Správce sítě a infrastruktury", "17"),
    ("3704", "Roman Hájek", "klicnik", "Bezpečnost a správa přístupů (SecOps)", "17"),
    ("3705", "Viktor Šimek", "ai-provoz", "Správce ai provozu a registru hlídek", "17"),
    ("3801", "Šárka Benešová", "personalista", "Personalistika, BOZP a flotila", "18"),
]

OFFICE_DIR_NAMES: list[tuple[str, str]] = [
    ("11", "Vedení společnosti a Governance"),
    ("12", "Marketing, reklama a obsah"),
    ("13", "E-shop, obchod, nákup a logistika"),
    ("14", "Elektro služby, projekce, rozpočty, revize a Akademie"),
    ("15", "Právo, legislativa a technické normy"),
    ("16", "Finance, fakturace a kancelář"),
    ("17", "IT, vývoj, bezpečnost a ai provoz"),
    ("18", "Lidé, personalistika, BOZP a terén"),
]


def render_phone_directory_page(profile: dict[str, Any]) -> str:
    esc = html.escape
    domain = urlparse(PORTAL_ORIGIN).hostname or "firma.polarita.cz"
    office_map = dict(OFFICE_DIR_NAMES)
    active_people = list_active_kc_users()

    def sip_link(ext: str) -> str:
        return f'<a href="sip:{esc(ext)}@{esc(domain)}" style="text-decoration:none"><code>{esc(ext)}</code></a>'

    people_rows = "".join(
        f'<tr>'
        f'<td>{sip_link(u["employee_id"])}</td>'
        f'<td><strong>{esc(u["full_name"])}</strong> <span class="badge">{esc(u["employment_type"])}</span></td>'
        f'<td><code>{esc(u["email"])}</code></td>'
        f'</tr>'
        for u in active_people
    ) or '<tr><td colspan="3">Zatím nejsou načteni žádní aktivní uživatelé.</td></tr>'

    office_rows = []
    for code, title in OFFICE_DIR_NAMES:
        ai_in_off = ", ".join(
            f'{sip_link(a[0])} <span class="badge" style="background:#cffafe;color:#155e75;padding:1px 5px;font-size:11px">ai</span> {esc(a[1])}'
            for a in AI_DIRECTORY if a[4] == code
        )
        office_rows.append(
            f'<tr>'
            f'<td><strong>{esc(code)}</strong></td>'
            f'<td>{esc(title)}</td>'
            f'<td>{sip_link("70" + code)}</td>'
            f'<td>{sip_link("80" + code)}</td>'
            f'<td>{sip_link("90" + code)}</td>'
            f'<td style="font-size:13px">{ai_in_off}</td>'
            f'</tr>'
        )

    ai_rows = "".join(
        f'<tr>'
        f'<td>{sip_link(ext)}</td>'
        f'<td><span class="badge" style="background:#cffafe;color:#155e75;margin-right:4px">ai</span><strong>{esc(name)}</strong></td>'
        f'<td>{esc(role)} <span style="color:var(--muted);font-size:12px">({esc(sysid)})</span></td>'
        f'<td>{esc(dept)} · {esc(office_map.get(dept, ""))}</td>'
        f'</tr>'
        for ext, name, sysid, role, dept in AI_DIRECTORY
    )

    quick_cards = [
        ("+420 217 217 313", "Veřejná · Jednatel (1001)", "Odorik 796321 · odchozí výchozí / *1", True),
        ("+420 217 217 314", "Veřejná · Recepce (1000)", "Odorik 796322 · odchozí *2 · noc 3602", True),
        ("+420 217 217 315", "Veřejná · Servis (9900)", "Odorik 796323 · odchozí *3 · Odd. 14", True),
        ("1000", "Hlavní recepce firmy", "Zvoní 20 s na 1001 → záznamník 9999", True),
        ("1001", "Václav Šercl (jednatel)", "Přímá klapka STAT-1001", True),
        ("9999", "Společný firemní záznamník", "Přímý diktát / vzkazy celé firmě", False),
        ("9000", "Echo test (zvuk)", "Ověření mikrofonu a sluchátka", False),
        ("9001", "Poslech vlastní schránky", "Vaše schránka + PIN#", False),
        ("9002", "Poslech záznamníku 9999", "Celofiremní záznamník + PIN#", False),
        ("8000", "Celofiremní porada", "Konferenční místnost (až 25 osob)", False),
        ("3000", "Obecná ai recepce", "Přesměruje na 3602 ai Anna Sedláčková", False),
    ]
    quick_html = "".join(
        f'<a class="app-tile" href="sip:{esc(num)}@{esc(domain)}" style="{"border-color:#93c5fd;background:#eff6ff" if accent else ""}">'
        f'<strong style="font-size:18px;font-family:ui-monospace,Consolas,monospace;color:{"#1d4ed8" if accent else "var(--ink)"}">{esc(num)}</strong>'
        f'<strong>{esc(title)}</strong><span>{esc(desc)}</span></a>'
        for num, title, desc, accent in quick_cards
    )

    extra_css = (
        "table{width:100%;border-collapse:collapse;font-size:14px;margin-top:8px}"
        "th{text-align:left;padding:8px 10px;background:#f1f5f9;border-bottom:2px solid var(--line);font-size:13px}"
        "td{padding:8px 10px;border-bottom:1px solid var(--line);vertical-align:top}"
        "tr:hover td{background:#f8fbff}"
        ".tscroll{overflow-x:auto}"
    )

    return f"""<!doctype html>
<html lang="cs">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width,initial-scale=1">
  <title>Firemní telefonní seznam · Polarita s.r.o.</title>
  <style>{CSS}{extra_css}</style>
</head>
<body>
  <div class="wrap">
    <div class="top">
      <div>
        <div class="brand">Polarita s.r.o. · Firemní telefonní seznam (4místný)</div>
        <p style="margin:2px 0 0;font-size:13px">Jednotná 4místná číselná řada (osobní číslo = telefonní klapka v ústředně Asterisk · Tailscale)</p>
      </div>
      <div class="row" style="margin:0">
        <a class="btn" href="/muj-profil/telefon/seznam.pdf" target="_blank" rel="noopener">Stáhnout PDF k tisku</a>
        <a class="btn btn-sec" href="/muj-profil">Můj profil / Linphone QR</a>
        {('<a class="btn btn-sec" href="/prehled">Ředitelství</a>' if profile["is_executive"] else '')}
      </div>
    </div>

    <div class="card">
      <h2>Rychlá volba — hlavní a servisní linky</h2>
      <p>Klepnutím na číslo otevřete volání přímo v Linphone (nebo číslo vytočte ručně přes Tailscale).</p>
      <div class="apps">{quick_html}</div>
    </div>

    <div class="card">
      <h2>1. Živí zaměstnanci a partneři (živě z Keycloaku)</h2>
      <div class="tscroll">
        <table>
          <thead><tr><th style="width:90px">Klapka</th><th>Jméno a typ</th><th>Firemní e-mail</th></tr></thead>
          <tbody>{people_rows}</tbody>
        </table>
      </div>
      <p style="margin-top:8px;font-size:12.5px">Rozsahy: <code>1001–1099</code> kmenoví zaměstnanci (<code>STAT</code>/<code>EMP</code>, 1:1 pro blok 100 veřejných čísel) · <code>2xxx</code> budoucí pobočky · <code>5001–5499</code> brigádníci (<code>BRI</code>) · <code>5501–5999</code> externí partneři (<code>SUB</code>) · <code>6xxx</code> brány, sklady a dílny.</p>
    </div>

    <div class="card">
      <h2>2. Kanceláře 11–18 (jednotná logika: 70xx volat · 80xx porada · 90xx záznamník)</h2>
      <div class="tscroll">
        <table>
          <thead><tr><th>Kanc.</th><th>Oddělení</th><th>Volat</th><th>Porada</th><th>Záznamník</th><th>ai kolegové v kanceláři</th></tr></thead>
          <tbody>{''.join(office_rows)}</tbody>
        </table>
      </div>
    </div>

    <div class="card">
      <h2>3. Všech 20 ai zaměstnanců — sjednocená 4místná čísla (3101–3801)</h2>
      <div class="tscroll">
        <table>
          <thead><tr><th style="width:90px">Číslo / klapka</th><th style="width:210px">Jméno</th><th>Role a systémové ID</th><th>Kancelář</th></tr></thead>
          <tbody>{ai_rows}</tbody>
        </table>
      </div>
    </div>

    <div class="card">
      <h2>4. Ovládání záznamníků (9001 a 9002)</h2>
      <p>Vytočte <code>9001</code> (vlastní schránka) nebo <code>9002</code> (celofiremní záznamník <code>9999</code>), zadejte svůj 6místný PIN z <a href="/muj-profil">/muj-profil</a> a potvrďte <code>#</code>. V menu: <code>1</code> přehrát nové zprávy · <code>5</code> zopakovat · <code>7</code> smazat · <code>9</code> uložit · <code>#</code> ukončit.</p>
    </div>
  </div>
</body>
</html>
"""


def render_invite_landing(invite: dict[str, Any]) -> str:
    esc = html.escape
    exp_str = datetime.fromtimestamp(invite["expires_at"], tz=timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    return f"""<!doctype html>
<html lang="cs">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width,initial-scale=1">
  <title>Pozvánka do Polarita s.r.o.</title>
  <style>{CSS}</style>
</head>
<body>
  <div class="wrap" style="max-width:680px">
    <div class="card">
      <div class="badge" style="margin-bottom:10px">Nástupní pozvánka · Polarita s.r.o.</div>
      <h1>Vítejte, {esc(invite['full_name'])}!</h1>
      <p>Byl vám připraven osobní firemní účet a nástupní stránka, na které si během 2 minut nastavíte přihlášení, firemní telefon (Linphone přes QR kód) a otevřete své firemní aplikace.</p>
      <dl class="kv" style="margin:14px 0">
        <dt>Vaše osobní číslo</dt><dd><code>{esc(invite['employment_type'])}-{esc(invite['employee_id'])}</code> (telefonní klapka <code>{esc(invite['employee_id'])}</code>)</dd>
        <dt>Firemní e-mail</dt><dd><code>{esc(invite['email'])}</code></dd>
        <dt>Platnost pozvánky</dt><dd>do {esc(exp_str)}</dd>
      </dl>
      <div class="alert">
        <strong>Jak postupovat:</strong><br>
        1. Mějte na tomto zařízení zapnutý <strong>Tailscale</strong> (pokud vidíte tuto stránku, VPN vám už funguje).<br>
        2. Klikněte na tlačítko níže a přihlaste se do svého firemního účtu Polarita (při prvním přihlášení si spárujete svůj Passkey / YubiKey).<br>
        3. Na stránce <strong>Můj profil</strong> naskenujte 1 QR kód v aplikaci <strong>Linphone</strong> a máte nastavený i firemní telefon.
      </div>
      <a class="btn" href="/muj-profil">Přihlásit se a otevřít můj osobní profil →</a>
    </div>
  </div>
</body>
</html>
"""


def build_invite_texts(target: dict[str, Any], invite_url: str) -> dict[str, str]:
    email_text = (
        f"Dobrý den {target['full_name']},\n\n"
        f"vítejte ve společnosti Polarita s.r.o. Připravili jsme pro vás firemní identitu:\n"
        f"- Osobní číslo / vnitřní telefonní klapka: {target['employment_type']}-{target['employee_id']} (klapka {target['employee_id']})\n"
        f"- Firemní e-mail / přihlašovací jméno: {target['email']}\n\n"
        f"Na tomto osobním odkazu (platnost 48 hodin, vyžaduje zapnutý Tailscale) si nastavíte přihlášení, "
        f"naskenujete QR kód pro firemní telefon Linphone a najdete odkazy na všechny své aplikace:\n"
        f"{invite_url}\n\n"
        f"S pozdravem,\nPolarita s.r.o."
    )
    sms_text = (
        f"Polarita s.r.o.: Vítejte! Vaše klapka je {target['employee_id']}. "
        f"Zapněte Tailscale a nastavte si profil + telefon na odkazu (platí 48 h): {invite_url}"
    )
    return {
        "full_name": target["full_name"],
        "url": invite_url,
        "email_text": email_text,
        "sms_text": sms_text,
    }


def render_dohled_page(
    profile: dict[str, Any],
    *,
    prefix: str = "",
    raw_samples: dict[str, Any] | None = None,
    read_error: str | None = None,
    now_ts: float | None = None,
) -> str:
    """Živý přehled stavu firemních služeb (Checkmk · polarita-hq) přímo v portálu."""
    from zoneinfo import ZoneInfo

    esc = html.escape
    slug = user_slug(profile)
    p = prefix.rstrip("/")
    back_url = f"{p}/{slug}" if p else f"/{slug}"
    self_url = f"{p}/dohled" if p else "/dohled"
    if raw_samples is None and read_error is None:
        samples, read_error = get_checkmk_samples()
    else:
        samples = raw_samples or {}
    ev = evaluate_checkmk_samples(samples, now_ts=now_ts, read_error=read_error)
    tz_prg = ZoneInfo("Europe/Prague")

    state_meta = {
        0: ("V provozu", "#dcfce7", "#166534", 4),
        1: ("Upozornění", "#fef3c7", "#92400e", 1),
        2: ("Výpadek", "#fee2e2", "#991b1b", 0),
        3: ("Neznámý / zastaralé", "#e2e8f0", "#334155", 2),
    }

    rows_data = []
    for item in ev["rows"]:
        st = item["stav"]
        label, bg, fg, prio = state_meta.get(st, state_meta[3])
        if item["stale"]:
            label = "Zastaralé / neznámý"
        ts_val = item["cas"]
        if isinstance(ts_val, (int, float)) and ts_val > 0:
            when_str = datetime.fromtimestamp(float(ts_val), tz=timezone.utc).astimezone(tz_prg).strftime("%Y-%m-%d %H:%M:%S")
        else:
            when_str = "—"
        fluct = item.get("zmeny_pct")
        fluct_str = f"{float(fluct):.1f} %" if isinstance(fluct, (int, float)) else "—"
        detail_str = item.get("detail") or "—"
        rows_data.append((prio, item["name"].lower(), item["name"], label, bg, fg, fluct_str, when_str, detail_str))

    rows_data.sort(key=lambda x: (x[0], x[1]))
    cnt_ok = ev["cnt_ok"]
    cnt_warn = ev["cnt_warn"]
    cnt_down = ev["cnt_down"]
    cnt_unknown = ev["cnt_unknown"]
    total = ev["total"]
    if rows_data:
        tbody = "".join(
            f"<tr>"
            f"<td><strong>{esc(name)}</strong></td>"
            f"<td><span class='badge' style='background:{bg};color:{fg}'>{esc(label)}</span></td>"
            f"<td>{esc(fluct_str)}</td>"
            f"<td><code>{esc(when_str)}</code></td>"
            f"<td style='color:var(--muted);font-size:13px'>{esc(detail_str)}</td>"
            f"</tr>"
            for _, _, name, label, bg, fg, fluct_str, when_str, detail_str in rows_data
        )
    else:
        tbody = "<tr><td colspan='5'>Výsledky Checkmk nejsou momentálně dostupné — ověřte stav jádra Checkmk a spojení.</td></tr>"

    banner_html = ""
    if ev["warnings"]:
        warn_items = "".join(f"<li>{esc(w)}</li>" for w in ev["warnings"])
        banner_html = (
            "<div class='card' role='alert' style='border-color:#fca5a5;background:#fef2f2;color:#7f1d1d'>"
            "<strong>Pozor — přehled dohledu není aktuální nebo úplný:</strong>"
            f"<ul style='margin:8px 0 0;padding-left:20px'>{warn_items}</ul>"
            "</div>"
        )

    return f"""<!doctype html>
<html lang="cs">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Stav firemních služeb (Checkmk) · Polarita s.r.o.</title>
<style>
  :root{{--bg:#f4f6f9;--card:#fff;--ink:#132030;--muted:#526173;--pri:#0b5fff;--line:#dce3ec;--r:12px}}
  *{{box-sizing:border-box}}
  body{{margin:0;font-family:system-ui,-apple-system,"Segoe UI",Roboto,sans-serif;background:var(--bg);color:var(--ink);line-height:1.5}}
  header{{background:#0f1d33;color:#fff;padding:14px 22px;display:flex;justify-content:space-between;align-items:center;flex-wrap:wrap;gap:10px}}
  header a{{color:#dbeafe;text-decoration:none;font-size:14px}}
  main{{max-width:1120px;margin:24px auto;padding:0 16px 40px}}
  .card{{background:var(--card);border:1px solid var(--line);border-radius:var(--r);padding:20px;margin-bottom:18px;box-shadow:0 1px 3px rgba(15,29,51,.05)}}
  .grid{{display:grid;grid-template-columns:repeat(auto-fit,minmax(170px,1fr));gap:12px;margin-bottom:18px}}
  .kpi{{background:#fff;border:1px solid var(--line);border-radius:10px;padding:14px 16px}}
  .kpi span{{display:block;font-size:12px;font-weight:700;text-transform:uppercase;color:var(--muted)}}
  .kpi strong{{font-size:24px}}
  .badge{{display:inline-block;padding:3px 10px;border-radius:999px;font-size:12px;font-weight:700}}
  .btn{{display:inline-block;padding:8px 14px;border-radius:8px;background:var(--pri);color:#fff;text-decoration:none;font-weight:600;font-size:14px}}
  .btn-sec{{background:#e2e8f0;color:var(--ink)}}
  table{{width:100%;border-collapse:collapse;font-size:14px}}
  th,td{{text-align:left;padding:10px 12px;border-bottom:1px solid var(--line)}}
  th{{background:#f8fafc;color:var(--muted);font-size:12px;text-transform:uppercase;letter-spacing:.3px}}
  code{{background:#eef2f7;padding:2px 6px;border-radius:5px;font-size:12.5px}}
</style>
</head>
<body>
<header>
  <div><strong>Polarita s.r.o.</strong> · Stav firemních služeb (Checkmk · polarita-hq)</div>
  <div style="display:flex;gap:14px;align-items:center">
    <a href="{esc(back_url)}">← Zpět do Kokpitu</a>
  </div>
</header>
<main>
  {banner_html}
  <div class="grid">
    <div class="kpi" style="border-color:{'#86efac' if (cnt_ok == total and total > 0 and not ev['is_stale']) else '#dce3ec'};background:{'#f0fdf4' if (cnt_ok == total and total > 0 and not ev['is_stale']) else '#fff'}"><span>V provozu</span><strong style="color:{'#166534' if (cnt_ok == total and total > 0 and not ev['is_stale']) else '#132030'}">{cnt_ok} / {total}</strong></div>
    <div class="kpi" style="border-color:{'#fcd34d' if cnt_warn else '#dce3ec'};background:{'#fffbeb' if cnt_warn else '#fff'}"><span>Upozornění</span><strong style="color:{'#92400e' if cnt_warn else '#132030'}">{cnt_warn}</strong></div>
    <div class="kpi" style="border-color:{'#fca5a5' if cnt_down else '#dce3ec'};background:{'#fef2f2' if cnt_down else '#fff'}"><span>Výpadky</span><strong style="color:{'#991b1b' if cnt_down else '#132030'}">{cnt_down}</strong></div>
    <div class="kpi" style="border-color:{'#cbd5e1' if cnt_unknown else '#dce3ec'};background:{'#f1f5f9' if cnt_unknown else '#fff'}"><span>Neznámý / zastaralé</span><strong style="color:#334155">{cnt_unknown}</strong></div>
  </div>
  <div class="card">
    <div style="display:flex;justify-content:space-between;align-items:center;flex-wrap:wrap;gap:10px;margin-bottom:14px">
      <div>
        <h1 style="margin:0;font-size:20px">Živý dohled Checkmk · polarita-hq</h1>
        <div style="font-size:13px;color:var(--muted)">Výpadky, upozornění a zastaralá měření jsou řazeny nahoře · limit čerstvosti 180 s.</div>
      </div>
      <div style="display:flex;gap:8px">
        <a class="btn" href="{esc(self_url)}">Obnovit stav</a>
        <a class="btn btn-sec" href="{esc(back_url)}">Zpět do Kokpitu</a>
      </div>
    </div>
    <table>
      <thead><tr><th>Služba / sonda</th><th>Stav</th><th>Kolísání</th><th>Poslední měření (Praha)</th><th>Detail</th></tr></thead>
      <tbody>{tbody}</tbody>
    </table>
  </div>
</main>
<script src="{esc(p)}/chybnik-widget.js" data-api-base="{esc(p)}/api/chyby" data-app="dohled" data-release="Polarita-5.7" defer></script>
</body>
</html>"""


WATCHED_EXTERNAL_PORTALS: list[dict[str, str]] = [
    {
        "name": "TIČR — zkušební sady pro elektrotechniky a RT",
        "url": "https://www.ticr.eu/inpage/testove-otazky-ez/",
        "owner": "3404 ai Martin Pokorný (garant Akademie)",
        "cadence": "Měsíčně (1. den v 07:30)",
        "mode": "Automaticky (polarita-ticr-mesicni-kontrola.timer)",
        "scope": "Nové a aktualizované zkušební otázky (vč. sad platných od 1. 1. 2027) pro 4 kurzy Akademie",
    },
    {
        "name": "e-Sbírka — platná česká legislativa",
        "url": "https://www.e-sbirka.cz/",
        "owner": "3501 ai Tereza Jelínková (právo)",
        "cadence": "Týdně",
        "mode": "Řízená hlídka (Právní báze Vault)",
        "scope": "Vyhrazená elektrická zařízení, odborná způsobilost, BOZP, pracovněprávní, daňové a spotřebitelské předpisy",
    },
    {
        "name": "EUR-Lex — předpisy Evropské unie",
        "url": "https://eur-lex.europa.eu/",
        "owner": "3501 ai Tereza Jelínková (právo)",
        "cadence": "Měsíčně",
        "mode": "Řízená hlídka (Právní báze Vault)",
        "scope": "Ochrana osobních údajů, pravidla pro umělou inteligenci, bezpečnost výrobků a prohlášení o shodě CE",
    },
    {
        "name": "ÚNMZ / Česká agentura pro standardizaci (Věstník norem)",
        "url": "https://www.agentura-cas.cz/",
        "owner": "3502 ai Zdeněk Fiala (normovač)",
        "cadence": "Měsíčně po vydání Věstníku",
        "mode": "Řízená hlídka (Normová báze Vault)",
        "scope": "Nové, změněné a zrušené technické normy pro elektroinstalace, revize, hromosvody a rozváděče",
    },
    {
        "name": "SÚIP — Státní úřad inspekce práce",
        "url": "https://www.suip.cz/",
        "owner": "3501 / 3801 (právo a BOZP)",
        "cadence": "Měsíčně",
        "mode": "Řízená hlídka",
        "scope": "Metodiky bezpečnosti práce, inspekce vyhrazených technických zařízení a přehled správních pokut",
    },
    {
        "name": "ČOI — Česká obchodní inspekce",
        "url": "https://coi.gov.cz/",
        "owner": "3501 / 3301 (právo a e-shop)",
        "cadence": "Čtvrtletně",
        "mode": "Řízená hlídka",
        "scope": "Spotřebitelské požadavky na e-shop, tlačítka s povinností platby, obchodní podmínky a reklamace",
    },
    {
        "name": "Česká resuscitační rada — postupy první pomoci",
        "url": "https://www.resuscitace.cz/",
        "owner": "3404 ai Martin Pokorný (Akademie)",
        "cadence": "Půlročně",
        "mode": "Řízená hlídka",
        "scope": "Aktuální algoritmy laické první pomoci a telefonicky asistované resuscitace (155 / TANR) v lekcích a testech",
    },
    {
        "name": "ISDS — datová schránka w9bbdva",
        "url": "https://www.mojedatovaschranka.cz/",
        "owner": "3602 ai Anna Sedláčková / 3701",
        "cadence": "Denně v 06:45",
        "mode": "Automaticky (polarita-isds-hlidka.timer)",
        "scope": "Expirace hesla datové schránky a provozní dostupnost podatelny",
    },
    {
        "name": "MFČR ADIS & ARES — rejstříky plátců DPH a firem",
        "url": "https://adisreg.mfcr.cz/",
        "owner": "3601 ai Eva Kučerová (finance)",
        "cadence": "Průběžně při každé faktuře (každých 5 min OCR)",
        "mode": "Automaticky (polarita-mail-ocr-ingest.timer)",
        "scope": "Ověřování nespolehlivých plátců DPH, zveřejněných bankovních účtů a IČO dodavatelů",
    },
    {
        "name": "Bankovní pohyby — Česká spořitelna (avíza) a Fio API",
        "url": "https://www.fio.cz/",
        "owner": "3601 ai Eva Kučerová (finance)",
        "cadence": "Každých 5 minut (e-mail ČS) / na vyžádání Fio API (OpenBao)",
        "mode": "Automaticky (polarita-info-posta.timer + OpenBao banky-cteni)",
        "scope": "Párování příchozích plateb (ČS 6359094389/0800 přes info@polarita.cz, Fio 2902115850/2010 přes OpenBao)",
    },
    {
        "name": "Bezpečnostní aktualizace a zranitelnosti (ClamAV, CVE, SW balíky)",
        "url": "https://ubuntu.com/security/notices",
        "owner": "3703 / 3704 / 3701 (IT a bezpečnost)",
        "cadence": "ClamAV 2× denně / OS a aplikace týdně (npm audit, CVE)",
        "mode": "Automaticky (polarita-clamav-signatury.timer) + údržbová okna",
        "scope": "Virové signatury karantény, aktualizace OS, OpenBao, Moodle, Medusa, Paperclip, Zulip, Keycloak a PostgreSQL",
    },
]

_PLANOVAC_CACHE_LOCK = threading.Lock()
_PLANOVAC_CACHE: dict[str, Any] = {"ts": 0.0, "data": None}
_WATCHED_PORTALS_LOCK = threading.Lock()
WATCHED_PORTALS_FILE = Path(
    os.environ.get("POLARITA_WATCHED_PORTALS_FILE", "/var/lib/polarita-planovac/sledovane-weby.json")
)


_STOCK_CONTAINER_OS_TIMERS: frozenset[str] = frozenset({
    "apt-daily.timer",
    "apt-daily-upgrade.timer",
    "dpkg-db-backup.timer",
    "e2scrub_all.timer",
    "fstrim.timer",
    "logrotate.timer",
    "man-db.timer",
    "motd-news.timer",
    "systemd-tmpfiles-clean.timer",
    "ua-timer.timer",
})

_STOCK_CONTAINER_CRON_FILES: frozenset[str] = frozenset({
    "0anacron",
    "apt-compat",
    "bsdmainutils",
    "dpkg",
    "e2scrub_all",
    "logrotate",
    "man-db",
    "passwd",
    "popularity-contest",
    "shadow",
})

_CRON_SPECIAL_SCHEDULES: frozenset[str] = frozenset({
    "@reboot",
    "@yearly",
    "@annually",
    "@monthly",
    "@weekly",
    "@daily",
    "@midnight",
    "@hourly",
})


def load_watched_external_portals_status() -> tuple[list[dict[str, str]], bool, str]:
    """Načte živý seznam sledovaných externích webů z úložiště.

    Rozlišuje:
      - soubor ještě neexistuje -> jednorázově zaseeduje výchozích 11 kanonických portálů,
      - soubor existuje a obsahuje `[]` -> respektuje prázdný seznam uživatele (nikdy nevrací 11 výchozích!),
      - soubor existuje, ale je nečitelný/poškozený -> vrátí `ok=False` + detail chyby bez přepsání souboru.
    """
    with _WATCHED_PORTALS_LOCK:
        if WATCHED_PORTALS_FILE.exists():
            try:
                raw = json.loads(WATCHED_PORTALS_FILE.read_text(encoding="utf-8"))
                if not isinstance(raw, list):
                    return [], False, f"Soubor {WATCHED_PORTALS_FILE.name} neobsahuje JSON pole."
                if not all(isinstance(item, dict) and item.get("url") for item in raw):
                    return [], False, f"Soubor {WATCHED_PORTALS_FILE.name} obsahuje neplatnou položku bez URL."
                return raw, True, ""
            except Exception as exc:
                return [], False, f"Chyba čtení {WATCHED_PORTALS_FILE.name}: {str(exc)[:180]}"
        seeded = [dict(item) for item in WATCHED_EXTERNAL_PORTALS]
        try:
            WATCHED_PORTALS_FILE.parent.mkdir(parents=True, exist_ok=True)
            tmp = WATCHED_PORTALS_FILE.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(seeded, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            tmp.replace(WATCHED_PORTALS_FILE)
        except Exception as exc:
            return seeded, False, f"Nepodařilo se inicializovat {WATCHED_PORTALS_FILE.name}: {str(exc)[:180]}"
        return seeded, True, ""


def load_watched_external_portals() -> list[dict[str, str]]:
    """Načte živý seznam sledovaných externích webů z úložiště (bez tichého přepisování prázdného seznamu)."""
    items, _ok, _err = load_watched_external_portals_status()
    return items


def save_watched_external_portals(items: list[dict[str, str]]) -> None:
    """Atomicky uloží aktualizovaný seznam sledovaných externích webů."""
    with _WATCHED_PORTALS_LOCK:
        WATCHED_PORTALS_FILE.parent.mkdir(parents=True, exist_ok=True)
        tmp = WATCHED_PORTALS_FILE.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(items, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        tmp.replace(WATCHED_PORTALS_FILE)


def _load_latest_ticr_receipt() -> dict[str, Any] | None:
    receipt_path = Path("/var/lib/polarita-ticr-kontrola/posledni-kontrola.json")
    try:
        if receipt_path.is_file():
            raw = json.loads(receipt_path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                return raw
    except Exception:
        pass
    return None


def _discover_running_containers_checked() -> tuple[list[str], bool, str]:
    """Dynamicky zjistí všechny aktuálně běžící kontejnery na polarita-hq včetně stavu zdroje."""
    try:
        out = subprocess.check_output(
            ["incus", "list", "-c", "n", "status=running", "--format", "csv"],
            text=True,
            timeout=20,
            stderr=subprocess.PIPE,
        )
        cts = [ln.strip() for ln in out.splitlines() if ln.strip() and re.fullmatch(r"[A-Za-z0-9._-]+", ln.strip())]
        return cts, True, ""
    except Exception as exc:
        return [], False, f"Incus list selhal: {str(exc)[:180]}"


def _discover_running_containers() -> list[str]:
    """Dynamicky zjistí všechny aktuálně běžící kontejnery na polarita-hq."""
    cts, _ok, _err = _discover_running_containers_checked()
    return cts


def _parse_cron_line(line: str, *, has_user_col: bool) -> tuple[str, str, str] | None:
    """Rozparsuje 1 řádek cronu (5polový plán i @hourly/@daily/@reboot). Vrací (schedule, user, command)."""
    s = line.strip()
    if not s or s.startswith("#"):
        return None
    first_tok = s.split(None, 1)[0]
    if "=" in first_tok and not first_tok.startswith("@"):
        return None
    if first_tok.lower() in _CRON_SPECIAL_SCHEDULES:
        if has_user_col:
            parts = s.split(None, 2)
            if len(parts) < 3:
                return None
            return parts[0], parts[1], parts[2].strip()
        parts = s.split(None, 1)
        if len(parts) < 2:
            return None
        return parts[0], "", parts[1].strip()
    if has_user_col:
        parts = s.split(None, 6)
        if len(parts) < 7:
            return None
        return " ".join(parts[:5]), parts[5], parts[6].strip()
    parts = s.split(None, 5)
    if len(parts) < 6:
        return None
    return " ".join(parts[:5]), "", parts[5].strip()


def _is_skippable_cron_filename(name: str) -> bool:
    return (
        not name
        or name.startswith(".")
        or name.endswith("~")
        or ".dpkg-" in name
        or name.endswith(".rpmsave")
        or name.endswith(".rpmnew")
    )


def _collect_cron_jobs(
    root: Path = Path("/"),
    *,
    host_label: str = "polarita-hq",
    skip_stock_os: bool = False,
) -> tuple[list[dict[str, str]], list[str]]:
    """Kompletně prohledá `/etc/crontab`, `/etc/cron.d/*`, `/etc/cron.{hourly,daily,weekly,monthly}/*`
    a všechny uživatelské crontaby v `/var/spool/cron/crontabs/*` (i `/etc/crontabs/*`)."""
    rows: list[dict[str, str]] = []
    errors: list[str] = []

    # 1. /etc/crontab
    etc_crontab = root / "etc" / "crontab"
    if etc_crontab.is_file():
        try:
            for ln in etc_crontab.read_text(encoding="utf-8", errors="replace").splitlines():
                parsed = _parse_cron_line(ln, has_user_col=True)
                if not parsed:
                    continue
                sched, user, cmd = parsed
                if skip_stock_os and "run-parts --report /etc/cron." in cmd:
                    continue
                rows.append({
                    "host": host_label,
                    "unit": "cron:/etc/crontab",
                    "activates": cmd[:80],
                    "schedule": sched,
                    "active": "active",
                    "result": "cron",
                    "next_run": "dle cronu",
                    "last_run": "—",
                    "desc": f"/etc/crontab ({user}): {cmd[:95]}",
                })
        except Exception as exc:
            errors.append(f"{host_label}: /etc/crontab: {exc}")

    # 2. /etc/cron.d/*
    cron_d = root / "etc" / "cron.d"
    if cron_d.is_dir():
        try:
            for p_file in sorted(cron_d.iterdir(), key=lambda x: x.name):
                if not p_file.is_file() or _is_skippable_cron_filename(p_file.name):
                    continue
                if skip_stock_os and p_file.name in _STOCK_CONTAINER_CRON_FILES:
                    continue
                try:
                    for ln in p_file.read_text(encoding="utf-8", errors="replace").splitlines():
                        parsed = _parse_cron_line(ln, has_user_col=True)
                        if not parsed:
                            continue
                        sched, user, cmd = parsed
                        rows.append({
                            "host": host_label,
                            "unit": f"cron.d:{p_file.name}",
                            "activates": cmd[:80],
                            "schedule": sched,
                            "active": "active",
                            "result": "cron",
                            "next_run": "dle cronu",
                            "last_run": "—",
                            "desc": f"/etc/cron.d/{p_file.name} ({user}): {cmd[:95]}",
                        })
                except Exception as exc:
                    errors.append(f"{host_label}: /etc/cron.d/{p_file.name}: {exc}")
        except Exception as exc:
            errors.append(f"{host_label}: /etc/cron.d: {exc}")

    # 3. /etc/cron.{hourly,daily,weekly,monthly}/*
    for period, sched_label in (
        ("hourly", "@hourly"),
        ("daily", "@daily"),
        ("weekly", "@weekly"),
        ("monthly", "@monthly"),
    ):
        p_dir = root / "etc" / f"cron.{period}"
        if not p_dir.is_dir():
            continue
        try:
            for script in sorted(p_dir.iterdir(), key=lambda x: x.name):
                if not script.is_file() or _is_skippable_cron_filename(script.name):
                    continue
                if skip_stock_os and script.name in _STOCK_CONTAINER_CRON_FILES:
                    continue
                rows.append({
                    "host": host_label,
                    "unit": f"cron.{period}:{script.name}",
                    "activates": f"/etc/cron.{period}/{script.name}",
                    "schedule": sched_label,
                    "active": "active",
                    "result": "cron",
                    "next_run": "dle cronu",
                    "last_run": "—",
                    "desc": f"/etc/cron.{period}/{script.name}",
                })
        except Exception as exc:
            errors.append(f"{host_label}: /etc/cron.{period}: {exc}")

    # 4. Všechny uživatelské crontaby (/var/spool/cron/crontabs/* i Alpine /etc/crontabs/*)
    seen_spool_dirs: set[Path] = set()
    for spool_rel in (Path("var/spool/cron/crontabs"), Path("etc/crontabs")):
        spool_dir = root / spool_rel
        if not spool_dir.is_dir():
            continue
        try:
            resolved_spool = spool_dir.resolve()
        except Exception:
            resolved_spool = spool_dir
        if resolved_spool in seen_spool_dirs:
            continue
        seen_spool_dirs.add(resolved_spool)
        try:
            for tab_file in sorted(spool_dir.iterdir(), key=lambda x: x.name):
                if not tab_file.is_file() or _is_skippable_cron_filename(tab_file.name):
                    continue
                try:
                    for ln in tab_file.read_text(encoding="utf-8", errors="replace").splitlines():
                        parsed = _parse_cron_line(ln, has_user_col=False)
                        if not parsed:
                            continue
                        sched, _user, cmd = parsed
                        if skip_stock_os and cmd.startswith("run-parts /etc/periodic/"):
                            continue
                        rows.append({
                            "host": host_label,
                            "unit": f"crontab:{tab_file.name}",
                            "activates": cmd[:80],
                            "schedule": sched,
                            "active": "active",
                            "result": "cron",
                            "next_run": "dle cronu",
                            "last_run": "—",
                            "desc": f"crontab ({tab_file.name}): {cmd[:95]}",
                        })
                except Exception as exc:
                    errors.append(f"{host_label}: crontab {tab_file.name}: {exc}")
        except Exception as exc:
            errors.append(f"{host_label}: {spool_rel}: {exc}")

    return rows, errors


def _container_rootfs_path(cname: str) -> Path:
    return Path(f"/var/lib/incus/storage-pools/default/containers/{cname}/rootfs")


def _container_has_nonstock_systemd_timers(cname: str, *, rootfs: Path | None = None) -> bool:
    """Kontroluje všechny systemd timer adresáře v rootfs (/etc/systemd/system, /usr/lib/systemd/system, /lib/systemd/system)."""
    rf = rootfs if rootfs is not None else _container_rootfs_path(cname)
    if not rf.is_dir():
        return True
    try:
        etc_sys = rf / "etc" / "systemd" / "system"
        if etc_sys.is_dir():
            if any(p.name not in _STOCK_CONTAINER_OS_TIMERS for p in etc_sys.glob("*.timer")):
                return True
            wants_dir = etc_sys / "timers.target.wants"
            if wants_dir.is_dir() and any(p.name not in _STOCK_CONTAINER_OS_TIMERS for p in wants_dir.glob("*.timer")):
                return True
        for lib_rel in (Path("usr/lib/systemd/system"), Path("lib/systemd/system")):
            lib_dir = rf / lib_rel
            if not lib_dir.is_dir():
                continue
            if any(lib_dir.glob("polarita-*.timer")):
                return True
            wants_dir = lib_dir / "timers.target.wants"
            if wants_dir.is_dir() and any(p.name not in _STOCK_CONTAINER_OS_TIMERS for p in wants_dir.glob("*.timer")):
                return True
        return False
    except Exception:
        return True


def _container_has_polarita_timers(cname: str, *, rootfs: Path | None = None) -> bool:
    """Rychlý lokální filtr: kontroluje systemd timers (/etc, /usr/lib, /lib) i cron adresáře v rootfs kontejneru."""
    rf = rootfs if rootfs is not None else _container_rootfs_path(cname)
    if _container_has_nonstock_systemd_timers(cname, rootfs=rf):
        return True
    if not rf.is_dir():
        return True
    try:
        cron_rows, _errs = _collect_cron_jobs(root=rf, host_label=cname, skip_stock_os=True)
        return bool(cron_rows)
    except Exception:
        return True


def _collect_container_timers(
    cname: str,
    *,
    rootfs: Path | None = None,
    errors_out: list[str] | None = None,
) -> list[dict[str, str]]:
    """Načte aktivní systemd časovače i cron úlohy uvnitř kontejneru bez tichého přeskakování."""
    rf = rootfs if rootfs is not None else _container_rootfs_path(cname)
    found: list[dict[str, str]] = []

    if _container_has_nonstock_systemd_timers(cname, rootfs=rf):
        try:
            cout = subprocess.check_output(
                [
                    "incus", "exec", "-T", cname, "--",
                    "systemctl", "list-timers", "--all", "--full", "--no-pager", "--no-legend",
                ],
                text=True,
                timeout=20,
                stderr=subprocess.PIPE,
            )
            crows = _parse_systemd_timers_output(cout, source_host=cname, include_all=True)
            crows = [r for r in crows if r["unit"] not in _STOCK_CONTAINER_OS_TIMERS]
            if crows:
                units = [r["unit"] for r in crows]
                try:
                    meta_raw = subprocess.check_output(
                        [
                            "incus", "exec", "-T", cname, "--",
                            "systemctl", "show", "--no-pager",
                            "-p", "Id", "-p", "Description", "-p", "ActiveState", "-p", "TimersCalendar", "-p", "TimersMonotonic",
                            *units,
                        ],
                        text=True,
                        timeout=20,
                        stderr=subprocess.PIPE,
                    )
                    meta_by_id: dict[str, dict[str, str]] = {}
                    for block in meta_raw.strip().split("\n\n"):
                        info: dict[str, str] = {}
                        for ln in block.splitlines():
                            if "=" in ln:
                                k, v = ln.split("=", 1)
                                info[k] = v
                        if info.get("Id"):
                            meta_by_id[info["Id"]] = info
                    for r in crows:
                        info = meta_by_id.get(r["unit"], {})
                        if info.get("Description"):
                            r["desc"] = info["Description"]
                        r["active"] = info.get("ActiveState") or r["active"]
                        cal = info.get("TimersCalendar", "")
                        mono = info.get("TimersMonotonic", "")
                        m_cal = re.search(r"OnCalendar=([^;\}]+)", cal)
                        m_mono = re.search(r"(OnUnit(?:Active|Inactive)USec=[^;\}]+)", mono)
                        if m_cal:
                            r["schedule"] = m_cal.group(1).strip()
                        elif m_mono:
                            r["schedule"] = m_mono.group(1).replace("OnUnitActiveUSec=", "každých ").replace("OnUnitInactiveUSec=", "po dokončení +").strip()
                        r["result"] = "success" if r["active"] == "active" else r["active"]
                except Exception as exc:
                    if errors_out is not None:
                        errors_out.append(f"{cname} (systemctl show): {str(exc)[:120]}")
            found.extend(crows)
        except Exception as exc:
            if errors_out is not None:
                errors_out.append(f"{cname} (systemctl): {str(exc)[:140]}")

    if rf.is_dir():
        cron_rows, cron_errs = _collect_cron_jobs(root=rf, host_label=cname, skip_stock_os=True)
        found.extend(cron_rows)
        if errors_out is not None and cron_errs:
            errors_out.extend(cron_errs)

    return found


def _collect_host_cron_jobs(root: Path = Path("/")) -> list[dict[str, str]]:
    """Dynamicky dohledá všechny cron úlohy na hostu (`/etc/crontab`, `/etc/cron.d/*`, `cron.{hourly,daily,weekly,monthly}`, `/var/spool/cron/crontabs/*`)."""
    rows, _errs = _collect_cron_jobs(root=root, host_label="polarita-hq", skip_stock_os=False)
    return rows


def _parse_systemd_timers_output(
    raw_timers: str,
    *,
    source_host: str,
    include_all: bool = True,
) -> list[dict[str, str]]:
    """Zpracuje řádky z `systemctl list-timers --all --full --no-pager --no-legend` bez přeskakování časovačů."""
    rows: list[dict[str, str]] = []
    for line in raw_timers.splitlines():
        line = line.strip()
        if not line:
            continue
        m = re.search(r"([A-Za-z0-9_.@-]+\.timer)\s+([A-Za-z0-9_.@-]+\.(?:service|target|mount)|-)\s*$", line)
        if not m:
            continue
        unit, activates = m.group(1), m.group(2)
        if not include_all and not (
            unit.startswith("polarita-")
            or unit in ("certbot.timer", "zfs-scrub-monthly@polarita_zfs.timer", "dpkg-db-backup.timer", "sanoid.timer")
        ):
            continue
        prefix_part = line[: m.start()].strip()
        dates = re.findall(r"(?:Mon|Tue|Wed|Thu|Fri|Sat|Sun)\s+\d{4}-\d{2}-\d{2}\s+\d{2}:\d{2}:\d{2}\s+[A-Z0-9+-]+", prefix_part)
        next_run = dates[0] if len(dates) >= 1 else "—"
        last_run = dates[1] if len(dates) >= 2 else (dates[0] if (prefix_part.startswith("-") or prefix_part.lower().startswith("n/a")) and len(dates) == 1 else "—")
        if prefix_part.startswith("-") or prefix_part.lower().startswith("n/a"):
            next_run = "—"
        rows.append(
            {
                "host": source_host,
                "unit": unit,
                "activates": activates,
                "next_run": next_run,
                "last_run": last_run,
                "schedule": "—",
                "active": "active",
                "result": "—",
                "desc": activates,
            }
        )
    return rows


PLANOVAC_JS = """(function () {
  document.addEventListener("submit", function (ev) {
    var form = ev.target;
    if (!form || !form.getAttribute) {
      return;
    }
    var msg = form.getAttribute("data-confirm");
    if (msg && !window.confirm(msg)) {
      ev.preventDefault();
    }
  });
  var body = document.body;
  var refreshUrl = body ? body.getAttribute("data-refresh-url") : "";
  if (refreshUrl) {
    setInterval(function () {
      var tag = ((document.activeElement && document.activeElement.tagName) || "").toUpperCase();
      if (tag !== "INPUT" && tag !== "TEXTAREA" && tag !== "SELECT") {
        window.location.href = refreshUrl;
      }
    }, 60000);
  }
})();
"""


def _is_truthy_flag(val: Any) -> bool:
    return str(val or "").strip().lower() in ("true", "t", "1", "yes")


def summarize_paperclip_routines(
    routines: list[dict[str, Any]],
) -> tuple[int, int, list[dict[str, str]]]:
    """Deduplikuje rutiny Paperclip podle ID/názvu, vyřadí archivované spouštěče a spočítá aktivní vs. celkový počet."""
    by_key: dict[str, dict[str, Any]] = {}
    order: list[str] = []
    for raw in routines:
        if not isinstance(raw, dict):
            continue
        rid = str(raw.get("id") or "").strip()
        title = str(raw.get("title") or "").strip()
        key = rid or title
        if not key:
            continue
        status = str(raw.get("status") or "").strip()
        if status.lower() == "archived":
            continue
        trigger_archived = _is_truthy_flag(raw.get("archived")) or _is_truthy_flag(raw.get("trigger_archived")) or (
            str(raw.get("trigger_status") or "").strip().lower() == "archived"
        )
        cron_val = str(raw.get("cron") or "ručně").strip() or "ručně"
        last_run = str(raw.get("last_run") or "—").strip() or "—"
        next_run = str(raw.get("next_run") or "—").strip() or "—"
        has_enabled_key = "enabled" in raw and raw.get("enabled") is not None and str(raw.get("enabled")).strip() != ""
        if trigger_archived:
            enabled_bool = False
            eff_cron = ""
            eff_next_run = "—"
        else:
            enabled_bool = _is_truthy_flag(raw.get("enabled")) if has_enabled_key else (status.lower() == "active")
            eff_cron = cron_val
            eff_next_run = next_run if enabled_bool else "—"
        if key not in by_key:
            order.append(key)
            by_key[key] = {
                "id": rid,
                "title": title or key,
                "status": status or "unknown",
                "crons": [eff_cron] if eff_cron else [],
                "enabled_bool": enabled_bool,
                "last_run": last_run,
                "next_run": eff_next_run,
            }
        else:
            rec = by_key[key]
            if eff_cron and eff_cron not in rec["crons"]:
                rec["crons"].append(eff_cron)
            rec["enabled_bool"] = bool(rec["enabled_bool"] or enabled_bool)
            if rec["last_run"] == "—" and last_run != "—":
                rec["last_run"] = last_run
            if eff_next_run != "—" and (rec["next_run"] == "—" or eff_next_run < rec["next_run"]):
                rec["next_run"] = eff_next_run

    normalized: list[dict[str, str]] = []
    active_cnt = 0
    for key in order:
        rec = by_key[key]
        is_active = rec["status"].lower() == "active" and bool(rec["enabled_bool"])
        if is_active:
            active_cnt += 1
        crons_clean = [c for c in rec["crons"] if c and c != "ručně"] or (["ručně"] if not rec["crons"] else rec["crons"])
        normalized.append({
            "id": rec["id"],
            "title": rec["title"],
            "status": rec["status"],
            "cron": " ; ".join(crons_clean),
            "enabled": "true" if rec["enabled_bool"] else "false",
            "last_run": rec["last_run"],
            "next_run": rec["next_run"] if is_active else "—",
            "is_active": "true" if is_active else "false",
        })
    return active_cnt, len(normalized), normalized


def get_scheduled_tasks_snapshot(*, force: bool = False) -> dict[str, Any]:
    """Načte vždy živý přehled všech pravidelných úloh (systemd, cron, všechny běžící kontejnery, Paperclip, TIČR).

    Sleduje dostupnost každého zdroje zvlášť (`sources`), aby při výpadku nikdy tiše nezobrazoval `0 / 0`.
    """
    from concurrent.futures import ThreadPoolExecutor

    now = time.monotonic()
    with _PLANOVAC_CACHE_LOCK:
        cached = _PLANOVAC_CACHE.get("data")
        if not force and cached is not None and (now - float(_PLANOVAC_CACHE.get("ts", 0.0))) < 30.0:
            return cached

    host_timers: list[dict[str, str]] = []
    container_timers: list[dict[str, str]] = []
    paperclip_routines: list[dict[str, str]] = []
    sources: dict[str, dict[str, Any]] = {
        "host_systemd": {"ok": True, "error": ""},
        "host_cron": {"ok": True, "error": ""},
        "containers": {"ok": True, "error": "", "failed_containers": []},
        "paperclip": {"ok": True, "error": ""},
        "watched_portals": {"ok": True, "error": ""},
    }

    try:
        out = subprocess.check_output(
            ["systemctl", "list-timers", "--all", "--full", "--no-pager", "--no-legend"],
            text=True,
            timeout=20,
            stderr=subprocess.PIPE,
        )
        host_timers = _parse_systemd_timers_output(out, source_host="polarita-hq", include_all=True)
        if host_timers:
            units = [r["unit"] for r in host_timers]
            svcs = [r["activates"] for r in host_timers if r["activates"] and r["activates"] != "-"]
            meta_raw = subprocess.check_output(
                [
                    "systemctl",
                    "show",
                    "--no-pager",
                    "-p",
                    "Id",
                    "-p",
                    "Description",
                    "-p",
                    "ActiveState",
                    "-p",
                    "TimersCalendar",
                    "-p",
                    "TimersMonotonic",
                    *units,
                ],
                text=True,
                timeout=20,
                stderr=subprocess.PIPE,
            )
            meta_by_id: dict[str, dict[str, str]] = {}
            for block in meta_raw.strip().split("\n\n"):
                info: dict[str, str] = {}
                for ln in block.splitlines():
                    if "=" in ln:
                        k, v = ln.split("=", 1)
                        info[k] = v
                if info.get("Id"):
                    meta_by_id[info["Id"]] = info

            res_by_id: dict[str, str] = {}
            if svcs:
                svc_raw = subprocess.check_output(
                    ["systemctl", "show", "--no-pager", "-p", "Id", "-p", "Result", *svcs],
                    text=True,
                    timeout=20,
                    stderr=subprocess.PIPE,
                )
                for block in svc_raw.strip().split("\n\n"):
                    info = {}
                    for ln in block.splitlines():
                        if "=" in ln:
                            k, v = ln.split("=", 1)
                            info[k] = v
                    if info.get("Id"):
                        res_by_id[info["Id"]] = info.get("Result", "—")

            for row in host_timers:
                info = meta_by_id.get(row["unit"], {})
                row["desc"] = info.get("Description") or row["activates"]
                row["active"] = info.get("ActiveState") or row["active"]
                row["result"] = res_by_id.get(row["activates"], "—")
                cal = info.get("TimersCalendar", "")
                mono = info.get("TimersMonotonic", "")
                m_cal = re.search(r"OnCalendar=([^;\}]+)", cal)
                m_mono = re.search(r"(OnUnit(?:Active|Inactive)USec=[^;\}]+)", mono)
                if m_cal:
                    row["schedule"] = m_cal.group(1).strip()
                elif m_mono:
                    row["schedule"] = m_mono.group(1).replace("OnUnitActiveUSec=", "každých ").replace("OnUnitInactiveUSec=", "po dokončení +").strip()
    except Exception as exc:
        sources["host_systemd"] = {"ok": False, "error": f"systemd (polarita-hq): {str(exc)[:180]}"}

    try:
        host_cron_rows, host_cron_errs = _collect_cron_jobs(root=Path("/"), host_label="polarita-hq", skip_stock_os=False)
        host_timers.extend(host_cron_rows)
        if host_cron_errs:
            sources["host_cron"] = {"ok": False, "error": "; ".join(host_cron_errs)[:220]}
    except Exception as exc:
        sources["host_cron"] = {"ok": False, "error": f"cron (polarita-hq): {str(exc)[:180]}"}

    # Dynamické paralelní zjištění všech pravidelných úloh napříč VŠEMI běžícími kontejnery
    containers, cts_ok, cts_err = _discover_running_containers_checked()
    if not cts_ok:
        sources["containers"] = {"ok": False, "error": cts_err, "failed_containers": []}
    else:
        ct_errors: list[str] = []
        ct_errors_lock = threading.Lock()
        timer_containers = [c for c in containers if _container_has_polarita_timers(c)]
        if timer_containers:
            def _scan_ct(cname: str) -> list[dict[str, str]]:
                local_errs: list[str] = []
                rows = _collect_container_timers(cname, errors_out=local_errs)
                if local_errs:
                    with ct_errors_lock:
                        ct_errors.extend(local_errs)
                return rows

            with ThreadPoolExecutor(max_workers=min(4, len(timer_containers))) as pool:
                for crows in pool.map(_scan_ct, timer_containers):
                    container_timers.extend(crows)
        if ct_errors:
            sources["containers"] = {
                "ok": False,
                "error": "; ".join(ct_errors)[:220],
                "failed_containers": ct_errors,
            }
    container_timers.sort(key=lambda r: (r["host"], r["unit"]))

    try:
        sql = (
            "SELECT r.id::text, r.title, r.status, "
            "COALESCE(NULLIF(string_agg(DISTINCT COALESCE(t.cron_expression, t.kind), ' ; ' ORDER BY COALESCE(t.cron_expression, t.kind)) FILTER (WHERE COALESCE(t.archived, false) = false), ''), 'ručně'), "
            "COALESCE(bool_or(COALESCE(t.enabled, false)) FILTER (WHERE COALESCE(t.archived, false) = false)::text, 'false'), "
            "COALESCE(to_char((SELECT max(rr.created_at) AT TIME ZONE 'Europe/Prague' FROM routine_runs rr WHERE rr.routine_id = r.id), 'YYYY-MM-DD HH24:MI'), '—'), "
            "COALESCE(to_char(min(t.next_run_at) FILTER (WHERE COALESCE(t.enabled, false) = true AND COALESCE(t.archived, false) = false) AT TIME ZONE 'Europe/Prague', 'YYYY-MM-DD HH24:MI'), '—') "
            "FROM routines r LEFT JOIN routine_triggers t ON t.routine_id = r.id AND COALESCE(t.archived, false) = false "
            "WHERE COALESCE(r.status, '') <> 'archived' "
            "GROUP BY r.id, r.title, r.status "
            "ORDER BY r.title;"
        )
        pout = subprocess.check_output(
            ["incus", "exec", "-T", "postgres-test", "--", "runuser", "-u", "postgres", "--", "psql", "-d", "db_paperclip", "-At", "-F", "\t", "-c", sql],
            text=True,
            timeout=20,
            stderr=subprocess.PIPE,
        )
        for line in pout.splitlines():
            parts = line.split("\t")
            if len(parts) >= 5:
                paperclip_routines.append(
                    {
                        "id": parts[0].strip(),
                        "title": parts[1].strip(),
                        "status": parts[2].strip(),
                        "cron": parts[3].strip(),
                        "enabled": parts[4].strip(),
                        "last_run": parts[5].strip() if len(parts) >= 6 else "—",
                        "next_run": parts[6].strip() if len(parts) >= 7 else "—",
                    }
                )
    except Exception as exc:
        sources["paperclip"] = {"ok": False, "error": f"db_paperclip nedostupná: {str(exc)[:180]}"}

    watched_items, wp_ok, wp_err = load_watched_external_portals_status()
    if not wp_ok:
        sources["watched_portals"] = {"ok": False, "error": wp_err}

    host_timers.sort(key=lambda r: (0 if r["active"] == "active" else 1, r["unit"]))
    snapshot = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "host_timers": host_timers,
        "container_timers": container_timers,
        "containers_scanned": len(containers),
        "paperclip_routines": paperclip_routines,
        "ticr_receipt": _load_latest_ticr_receipt(),
        "watched_portals": watched_items,
        "sources": sources,
    }
    all_sources_ok = all(bool(meta.get("ok", True)) for meta in sources.values())
    with _PLANOVAC_CACHE_LOCK:
        if all_sources_ok:
            _PLANOVAC_CACHE["ts"] = now
            _PLANOVAC_CACHE["data"] = snapshot
        else:
            _PLANOVAC_CACHE["ts"] = 0.0
            _PLANOVAC_CACHE["data"] = None
    return snapshot


def render_planovac_page(
    profile: dict[str, Any],
    *,
    prefix: str = "",
    force: bool = False,
    flash: str = "",
) -> str:
    """Živý přehled všech pravidelných úloh (systemd, cron, kontejnery, Paperclip) a živě spravovaných sledovaných webů."""
    from zoneinfo import ZoneInfo

    esc = html.escape
    slug = user_slug(profile)
    p = prefix.rstrip("/")
    back_url = f"{p}/{slug}" if p else f"/{slug}"
    self_url = f"{p}/planovac?obnovit=1" if p else "/planovac?obnovit=1"
    planovac_js_url = f"{p}/planovac.js" if p else "/planovac.js"
    add_portal_url = f"{p}/planovac/web-pridat" if p else "/planovac/web-pridat"
    del_portal_url = f"{p}/planovac/web-smazat" if p else "/planovac/web-smazat"
    restore_portals_url = f"{p}/planovac/web-obnovit" if p else "/planovac/web-obnovit"
    snap = get_scheduled_tasks_snapshot(force=force)
    tz_prg = ZoneInfo("Europe/Prague")
    refreshed = datetime.now(timezone.utc).astimezone(tz_prg).strftime("%Y-%m-%d %H:%M:%S CET")

    host_timers = snap.get("host_timers") or []
    container_timers = snap.get("container_timers") or []
    containers_scanned = int(snap.get("containers_scanned") or 0)
    raw_routines = snap.get("paperclip_routines") or []
    ticr_receipt = snap.get("ticr_receipt")
    if "watched_portals" in snap and snap.get("watched_portals") is not None:
        watched_portals = list(snap["watched_portals"])
    else:
        watched_portals = list(WATCHED_EXTERNAL_PORTALS)

    raw_sources = snap.get("sources") if isinstance(snap.get("sources"), dict) else {}
    def _src(name: str) -> dict[str, Any]:
        meta = raw_sources.get(name)
        return meta if isinstance(meta, dict) else {"ok": True, "error": ""}

    src_host_sys = _src("host_systemd")
    src_host_cron = _src("host_cron")
    src_containers = _src("containers")
    src_paperclip = _src("paperclip")
    src_portals = _src("watched_portals")

    failed_banners: list[str] = []
    for label, meta in (
        ("Systémové časovače (polarita-hq)", src_host_sys),
        ("Cron úlohy (polarita-hq)", src_host_cron),
        ("Kontejnerové úlohy (Incus)", src_containers),
        ("ai hlídky Paperclip (db_paperclip)", src_paperclip),
        ("Sledované externí weby", src_portals),
    ):
        if not meta.get("ok", True):
            detail = str(meta.get("error") or "neznámá chyba")
            failed_banners.append(f"<li><strong>{esc(label)}:</strong> {esc(detail)}</li>")

    source_error_banner = (
        "<div class='source-error-banner' role='alert' style='background:#fef2f2;border:1px solid #fca5a5;color:#991b1b;padding:12px 16px;border-radius:10px;margin-bottom:16px'>"
        "<strong>Zdroj nedostupný — zobrazená data jsou neúplná:</strong>"
        f"<ul style='margin:6px 0 0 18px;padding:0'>{''.join(failed_banners)}</ul>"
        "</div>"
        if failed_banners
        else ""
    )

    timer_by_unit = {r.get("unit", ""): r for r in host_timers}
    active_host_cnt = sum(1 for r in host_timers if r.get("active") == "active")
    active_routines_cnt, total_routines_cnt, routines = summarize_paperclip_routines(raw_routines)

    host_ok = bool(src_host_sys.get("ok", True)) and bool(src_host_cron.get("ok", True))
    containers_ok = bool(src_containers.get("ok", True))
    paperclip_ok = bool(src_paperclip.get("ok", True))
    portals_ok = bool(src_portals.get("ok", True))

    if not src_host_sys.get("ok", True):
        kpi_host_html = (
            "<div class='kpi kpi-err' style='border-color:#fca5a5;background:#fef2f2'>"
            "<span>Systémové úlohy (polarita-hq)</span>"
            "<strong style='color:#991b1b'>N/A</strong>"
            "<div class='sub' style='color:#991b1b'>Chyba načtení zdroje</div></div>"
        )
    elif not src_host_cron.get("ok", True):
        kpi_host_html = (
            "<div class='kpi kpi-err' style='border-color:#fcd34d;background:#fffbeb'>"
            "<span>Systémové úlohy (polarita-hq)</span>"
            f"<strong style='color:#92400e'>{active_host_cnt} / {len(host_timers)}</strong>"
            "<div class='sub' style='color:#92400e'>Chyba načtení cronu</div></div>"
        )
    else:
        kpi_host_html = (
            "<div class='kpi' style='border-color:#86efac;background:#f0fdf4'>"
            "<span>Systémové úlohy (polarita-hq)</span>"
            f"<strong style='color:#166534'>{active_host_cnt} / {len(host_timers)}</strong></div>"
        )

    if not containers_ok and containers_scanned == 0:
        kpi_ct_html = (
            "<div class='kpi kpi-err' style='border-color:#fca5a5;background:#fef2f2'>"
            "<span>Kontejnerové úlohy (Incus)</span>"
            "<strong style='color:#991b1b'>N/A</strong>"
            "<div class='sub' style='color:#991b1b'>Chyba načtení zdroje</div></div>"
        )
    elif not containers_ok:
        kpi_ct_html = (
            "<div class='kpi kpi-err' style='border-color:#fcd34d;background:#fffbeb'>"
            f"<span>Kontejnerové úlohy ({containers_scanned} běžících CT)</span>"
            f"<strong style='color:#92400e'>{len(container_timers)}</strong>"
            "<div class='sub' style='color:#92400e'>Částečná chyba načtení</div></div>"
        )
    else:
        kpi_ct_html = (
            f"<div class='kpi'><span>Kontejnerové úlohy ({containers_scanned} běžících CT)</span>"
            f"<strong>{len(container_timers)}</strong></div>"
        )

    if not paperclip_ok:
        kpi_pc_html = (
            "<div class='kpi kpi-err' style='border-color:#fca5a5;background:#fef2f2'>"
            "<span>ai hlídky Paperclip</span>"
            "<strong style='color:#991b1b'>N/A</strong>"
            "<div class='sub' style='color:#991b1b'>Chyba načtení db_paperclip</div></div>"
        )
    else:
        kpi_pc_html = (
            "<div class='kpi' style='border-color:#93c5fd;background:#eff6ff'>"
            "<span>ai hlídky Paperclip</span>"
            f"<strong style='color:#1d4ed8'>{active_routines_cnt} / {total_routines_cnt}</strong></div>"
        )

    if not portals_ok:
        kpi_wp_html = (
            "<div class='kpi kpi-err' style='border-color:#fca5a5;background:#fef2f2'>"
            "<span>Sledované externí weby</span>"
            "<strong style='color:#991b1b'>N/A</strong>"
            "<div class='sub' style='color:#991b1b'>Chyba načtení úložiště</div></div>"
        )
    else:
        kpi_wp_html = f"<div class='kpi'><span>Sledované externí weby</span><strong>{len(watched_portals)}</strong></div>"

    def _badge(val: str) -> str:
        low = val.lower()
        if low in ("active", "success", "true", "cron"):
            return f"<span class='badge' style='background:#dcfce7;color:#166534'>{esc(val)}</span>"
        if low in ("inactive", "false", "dead", "paused", "disabled"):
            return f"<span class='badge' style='background:#e2e8f0;color:#334155'>{esc(val)}</span>"
        if low in ("failed", "exit-code", "timeout", "error"):
            return f"<span class='badge' style='background:#fee2e2;color:#991b1b'>{esc(val)}</span>"
        return f"<span class='badge' style='background:#fef3c7;color:#92400e'>{esc(val)}</span>"

    host_empty_msg = (
        f"<tr><td colspan='5' style='color:#991b1b;font-weight:600'>Chyba načtení systémových úloh: {esc(str(src_host_sys.get('error') or src_host_cron.get('error') or 'Zdroj nedostupný'))}</td></tr>"
        if not host_ok
        else "<tr><td colspan='5'>Žádné aktivní systemd časovače nebyly načteny.</td></tr>"
    )
    host_rows_html = "".join(
        f"<tr>"
        f"<td><strong><code>{esc(r['unit'])}</code></strong><div class='sub'>{esc(r['desc'])}</div></td>"
        f"<td><code>{esc(r['schedule'])}</code></td>"
        f"<td>{_badge(r['active'])} {_badge(r['result'])}</td>"
        f"<td><code>{esc(r['next_run'])}</code></td>"
        f"<td><code>{esc(r['last_run'])}</code></td>"
        f"</tr>"
        for r in host_timers
    ) or host_empty_msg

    ct_empty_msg = (
        f"<tr><td colspan='5' style='color:#991b1b;font-weight:600'>Chyba načtení kontejnerových úloh: {esc(str(src_containers.get('error') or 'Zdroj nedostupný'))}</td></tr>"
        if not containers_ok
        else "<tr><td colspan='5'>Žádné kontejnerové časovače ani cron úlohy nebyly načteny.</td></tr>"
    )
    container_rows_html = "".join(
        f"<tr>"
        f"<td><code>{esc(r['host'])}</code></td>"
        f"<td><strong><code>{esc(r['unit'])}</code></strong><div class='sub'>{esc(r['desc'])}</div></td>"
        f"<td><code>{esc(r['schedule'])}</code></td>"
        f"<td><code>{esc(r['next_run'])}</code></td>"
        f"<td><code>{esc(r['last_run'])}</code></td>"
        f"</tr>"
        for r in container_timers
    ) or ct_empty_msg

    routine_empty_msg = (
        f"<tr><td colspan='5' style='color:#991b1b;font-weight:600'>Chyba načtení hlídek Paperclip: {esc(str(src_paperclip.get('error') or 'Zdroj nedostupný'))}</td></tr>"
        if not paperclip_ok
        else "<tr><td colspan='5'>Žádné pravidelné hlídky Paperclip nebyly nalezeny.</td></tr>"
    )
    routine_rows_html = "".join(
        f"<tr>"
        f"<td><strong>{esc(r['title'])}</strong></td>"
        f"<td><code>{esc(r['cron'])}</code></td>"
        f"<td><code>{esc(r.get('next_run') or '—')}</code></td>"
        f"<td><code>{esc(r.get('last_run') or '—')}</code></td>"
        f"<td>{_badge(r['status'])} {_badge(r['enabled'])}</td>"
        f"</tr>"
        for r in routines
    ) or routine_empty_msg

    def _live_portal_status(w: dict[str, str]) -> str:
        url_l = str(w.get("url") or "").lower()
        mode_l = str(w.get("mode") or "")
        if "ticr.eu" in url_l and isinstance(ticr_receipt, dict):
            t_when = str(ticr_receipt.get("datum_kontroly") or ticr_receipt.get("cas_utc") or "—")
            t_sets = ticr_receipt.get("pocet_sad", "—")
            t_state = str(ticr_receipt.get("stav_zmeny") or "—")
            return f"{_badge('success' if ticr_receipt.get('ok') else 'failed')}<div class='sub'>{esc(t_when)} · sad: {esc(str(t_sets))} · {esc(t_state)}</div>"
        m_unit = re.search(r"(polarita-[a-z0-9_-]+\.timer)", mode_l)
        if m_unit and m_unit.group(1) in timer_by_unit:
            t = timer_by_unit[m_unit.group(1)]
            return f"{_badge(t['result'])}<div class='sub'>poslední: {esc(t['last_run'])}</div>"
        return "<span class='badge' style='background:#eff6ff;color:#1e3a8a'>řízená hlídka</span>"

    portal_colspan = 5 if profile.get("is_executive") else 4
    portal_empty_msg = (
        f"<tr><td colspan='{portal_colspan}' style='color:#991b1b;font-weight:600'>Chyba načtení sledovaných webů: {esc(str(src_portals.get('error') or 'Zdroj nedostupný'))}</td></tr>"
        if not portals_ok
        else f"<tr><td colspan='{portal_colspan}'>Seznam sledovaných webů je prázdný.</td></tr>"
    )
    is_last_watched_portal = len(watched_portals) == 1

    def _delete_portal_confirm_msg(w: dict[str, Any]) -> str:
        name = str(w.get("name") or "")
        url = str(w.get("url") or "")
        if is_last_watched_portal:
            return f"Opravdu odebrat poslední sledovaný web „{name}“ ({url})? Seznam sledovaných webů zůstane prázdný."
        return f"Opravdu odebrat sledovaný web „{name}“ ({url})?"

    portal_rows_html = "".join(
        f"<tr>"
        f"<td><a href='{esc(w['url'])}' target='_blank' rel='noopener noreferrer'><strong>{esc(w['name'])}</strong></a>"
        f"<div class='sub'>{esc(w.get('scope') or '')}</div></td>"
        f"<td>{esc(w.get('owner') or '—')}</td>"
        f"<td><code>{esc(w.get('cadence') or '—')}</code></td>"
        f"<td>{_live_portal_status(w)}<div class='sub'>{esc(w.get('mode') or '')}</div></td>"
        + (
            f"<td><form method='post' action='{esc(del_portal_url)}' "
            f"data-confirm='{esc(_delete_portal_confirm_msg(w))}'>"
            f"<input type='hidden' name='url' value='{esc(w['url'])}'>"
            f"<button class='btn btn-sec' style='padding:4px 9px;font-size:12px' type='submit'>Odebrat</button></form></td>"
            if profile.get("is_executive")
            else ""
        )
        + "</tr>"
        for w in watched_portals
    ) or portal_empty_msg

    flash_banner = (
        f"<div style='background:#dcfce7;border:1px solid #86efac;color:#166534;padding:10px 14px;border-radius:10px;margin-bottom:16px;font-weight:600'>{esc(flash)}</div>"
        if flash
        else ""
    )

    restore_defaults_html = (
        f"""
        <form method="post" action="{esc(restore_portals_url)}" style="margin-top:10px" data-confirm="Obnovit výchozí kanonický seznam sledovaných webů?">
          <button class="btn btn-sec" type="submit">Obnovit výchozí seznam ({len(WATCHED_EXTERNAL_PORTALS)} portálů)</button>
        </form>"""
        if profile.get("is_executive") and not watched_portals
        else ""
    )

    add_form_html = (
        f"""
        {restore_defaults_html}
        <details style="margin-top:14px;border:1px solid var(--line);border-radius:10px;padding:12px 14px;background:#f8fafc">
          <summary style="cursor:pointer;font-weight:700;color:var(--ink)">+ Přidat nový sledovaný web / úřední portál</summary>
          <form method="post" action="{esc(add_portal_url)}" style="display:grid;grid-template-columns:repeat(auto-fit,minmax(200px,1fr));gap:10px;margin-top:12px">
            <input name="name" required maxlength="120" placeholder="Název portálu (např. ERÚ — cenová rozhodnutí)" style="padding:8px;border:1px solid var(--line);border-radius:8px">
            <input name="url" type="url" required maxlength="240" placeholder="https://..." style="padding:8px;border:1px solid var(--line);border-radius:8px">
            <input name="owner" required maxlength="80" placeholder="Vlastník (např. 3501 / 3404)" style="padding:8px;border:1px solid var(--line);border-radius:8px">
            <input name="cadence" required maxlength="60" placeholder="Frekvence (např. Měsíčně)" style="padding:8px;border:1px solid var(--line);border-radius:8px">
            <input name="mode" maxlength="80" placeholder="Režim (např. Řízená hlídka)" value="Řízená hlídka" style="padding:8px;border:1px solid var(--line);border-radius:8px">
            <input name="scope" required maxlength="240" placeholder="Co přesně hlídáme" style="padding:8px;border:1px solid var(--line);border-radius:8px">
            <div style="grid-column:1 / -1"><button class="btn" type="submit">Uložit do živého seznamu sledovaných webů</button></div>
          </form>
        </details>"""
        if profile.get("is_executive")
        else ""
    )

    return f"""<!doctype html>
<html lang="cs">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Plánovač úloh &amp; sledované weby · Polarita s.r.o.</title>
<style>
  :root{{--bg:#f4f6f9;--card:#fff;--ink:#132030;--muted:#526173;--pri:#0b5fff;--line:#dce3ec;--r:12px}}
  *{{box-sizing:border-box}}
  body{{margin:0;font-family:system-ui,-apple-system,"Segoe UI",Roboto,sans-serif;background:var(--bg);color:var(--ink);line-height:1.5}}
  header{{background:#0f1d33;color:#fff;padding:14px 22px;display:flex;justify-content:space-between;align-items:center;flex-wrap:wrap;gap:10px}}
  header a{{color:#dbeafe;text-decoration:none;font-size:14px}}
  main{{max-width:1160px;margin:24px auto;padding:0 16px 40px}}
  .card{{background:var(--card);border:1px solid var(--line);border-radius:var(--r);padding:20px;margin-bottom:18px;box-shadow:0 1px 3px rgba(15,29,51,.05);overflow-x:auto}}
  .grid{{display:grid;grid-template-columns:repeat(auto-fit,minmax(200px,1fr));gap:12px;margin-bottom:18px}}
  .kpi{{background:#fff;border:1px solid var(--line);border-radius:10px;padding:14px 16px}}
  .kpi span{{display:block;font-size:12px;font-weight:700;text-transform:uppercase;color:var(--muted)}}
  .kpi strong{{font-size:24px}}
  .badge{{display:inline-block;padding:2px 9px;border-radius:999px;font-size:11.5px;font-weight:700}}
  .btn{{display:inline-block;padding:8px 14px;border-radius:8px;background:var(--pri);color:#fff;text-decoration:none;font-weight:600;font-size:14px;border:0;cursor:pointer}}
  .btn-sec{{background:#e2e8f0;color:var(--ink)}}
  table{{width:100%;border-collapse:collapse;font-size:13.5px}}
  th,td{{text-align:left;padding:9px 10px;border-bottom:1px solid var(--line);vertical-align:top}}
  th{{background:#f8fafc;color:var(--muted);font-size:11.5px;text-transform:uppercase;letter-spacing:.3px}}
  code{{background:#eef2f7;padding:2px 6px;border-radius:5px;font-size:12px}}
  .sub{{font-size:12.5px;color:var(--muted);margin-top:3px}}
  h2{{margin:0 0 10px;font-size:18px}}
  a{{color:var(--pri);text-decoration:none}}
  a:hover{{text-decoration:underline}}
</style>
<script src="{esc(planovac_js_url)}" defer></script>
</head>
<body data-refresh-url="{esc(self_url)}">
<header>
  <div><strong>Polarita s.r.o.</strong> · Živý plánovač pravidelných úloh &amp; sledované externí weby</div>
  <div style="display:flex;gap:14px;align-items:center">
    <a href="{esc(back_url)}">← Zpět do Kokpitu</a>
  </div>
</header>
<main>
  {flash_banner}
  {source_error_banner}
  <div class="grid">
    {kpi_host_html}
    {kpi_ct_html}
    {kpi_pc_html}
    {kpi_wp_html}
  </div>

  <div class="card">
    <div style="display:flex;justify-content:space-between;align-items:center;flex-wrap:wrap;gap:10px;margin-bottom:12px">
      <div>
        <h1 style="margin:0;font-size:20px">1. Sledované externí weby, úřední portály a aktualizace</h1>
        <div class="sub">Vždy živý stav načtený přímo ze serveru ({esc(refreshed)}) · automatická obnova každých 60 s. Nově přidané úlohy v systemd, cronu, kontejnerech i Paperclipu se zde objeví automaticky.</div>
      </div>
      <div style="display:flex;gap:8px">
        <a class="btn" href="{esc(self_url)}">Načíst živý stav teď</a>
        <a class="btn btn-sec" href="{esc(back_url)}">Zpět do Kokpitu</a>
      </div>
    </div>
    <table>
      <thead><tr><th>Portál / zdroj a rozsah kontroly</th><th>Vlastník</th><th>Frekvence</th><th>Živý stav / režim</th>{"<th>Akce</th>" if profile.get("is_executive") else ""}</tr></thead>
      <tbody>{portal_rows_html}</tbody>
    </table>
    {add_form_html}
  </div>

  <div class="card">
    <h2>2. Pravidelné systémové úlohy (systemd timers + cron · polarita-hq)</h2>
    <div class="sub">Živý výpis načítaný přímo z <code>systemctl list-timers --full</code>, <code>/etc/crontab</code>, <code>/etc/cron.d/*</code>, <code>/etc/cron.{{hourly,daily,weekly,monthly}}/*</code> a <code>/var/spool/cron/crontabs/*</code>.</div>
    <table style="margin-top:10px">
      <thead><tr><th>Úloha a popis</th><th>Plán / interval</th><th>Stav / poslední výsledek</th><th>Příští běh</th><th>Poslední běh</th></tr></thead>
      <tbody>{host_rows_html}</tbody>
    </table>
  </div>

  <div class="card">
    <h2>3. Pravidelné úlohy napříč všemi běžícími kontejnery ({containers_scanned} CT prohledáno živě)</h2>
    <div class="sub">Automaticky prohledává systemd časovače (<code>/etc</code>, <code>/usr/lib</code>, <code>/lib</code>) i cron úlohy všech běžících Incus kontejnerů.</div>
    <table style="margin-top:10px">
      <thead><tr><th>Kontejner</th><th>Úloha a popis</th><th>Plán</th><th>Příští běh</th><th>Poslední běh</th></tr></thead>
      <tbody>{container_rows_html}</tbody>
    </table>
  </div>

  <div class="card">
    <h2>4. Pravidelné hlídky ai kolegů (Paperclip cron rutiny · živě z PostgreSQL)</h2>
    <table>
      <thead><tr><th>Název hlídky</th><th>Cron plán</th><th>Příští běh</th><th>Poslední běh</th><th>Stav / aktivní</th></tr></thead>
      <tbody>{routine_rows_html}</tbody>
    </table>
  </div>
</main>
<script src="{esc(p)}/chybnik-widget.js" data-api-base="{esc(p)}/api/chyby" data-app="planovac" data-release="Polarita-5.7" defer></script>
</body>
</html>"""


# =============================================================================
# HTTP Handler
# =============================================================================
class UnixHTTPConnection(HTTPConnection):
    def __init__(self, socket_path: str, timeout: float = 30.0) -> None:
        super().__init__("localhost", timeout=timeout)
        self._socket_path = socket_path

    def connect(self) -> None:
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.settimeout(self.timeout)
        sock.connect(self._socket_path)
        self.sock = sock


def is_portal_subapp_path(raw_path: str) -> bool:
    return (
        raw_path == "/konfigurator"
        or raw_path == "/spisy"
        or raw_path.startswith("/spisy/")
        or raw_path == "/lhutnik"
        or raw_path.startswith("/lhutnik/")
        or raw_path == "/web"
        or raw_path.startswith("/web/")
        or raw_path == "/lhutnik-test"
        or raw_path.startswith("/lhutnik-test/")
        or raw_path == "/web-test"
        or raw_path.startswith("/web-test/")
        or raw_path.startswith("/akademie-test/doklady/")
    )


def map_clean_to_internal_path(raw_path: str) -> str:
    if raw_path == "/spisy":
        return "/lhutnik-test/spisy"
    if raw_path.startswith("/spisy/"):
        return "/lhutnik-test" + raw_path
    if raw_path == "/lhutnik":
        return "/lhutnik-test/"
    if raw_path.startswith("/lhutnik/"):
        return "/lhutnik-test/" + raw_path[len("/lhutnik/"):]
    if raw_path == "/web":
        return "/web-test/"
    if raw_path.startswith("/web/"):
        return "/web-test/" + raw_path[len("/web/"):]
    return raw_path


def clean_subapp_urls(text: str) -> str:
    return (
        text.replace("/lhutnik-test/spisy", "/spisy")
        .replace("/lhutnik-test/", "/lhutnik/")
        .replace("/web-test/", "/web/")
    )


class ProfilHandler(BaseHTTPRequestHandler):
    def log_message(self, fmt: str, *args: Any) -> None:
        # Nikdy nelogovat URL tokeny do access logu!
        path_only = urlparse(self.path).path
        safe_path = re.sub(r"/(pozvanka|provision)/[^/]+", r"/\1/[REDACTED]", path_only)
        print(f"[profil] {self.command} {safe_path}", flush=True)

    def send_html(self, body: str, status: int = 200) -> None:
        raw = body.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Cache-Control", "no-store, private")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Content-Security-Policy", "default-src 'self'; style-src 'unsafe-inline'; img-src 'self' data: blob:; connect-src 'self' wss://generativelanguage.googleapis.com; media-src 'self' blob:; worker-src 'self' blob:; frame-ancestors 'none'")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def send_xml(self, body: str, status: int = 200) -> None:
        raw = body.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/xml; charset=utf-8")
        self.send_header("Cache-Control", "no-store, private")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def send_json(self, obj: Any, status: int = 200) -> None:
        raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def current_profile(self) -> dict[str, Any]:
        # Identitu čteme výhradně z důvěryhodných hlaviček oauth2-proxy (HAProxy je předem strippuje zvenčí!)
        email = (self.headers.get("X-Forwarded-Email") or "").strip()
        user = (self.headers.get("X-Forwarded-User") or "").strip()
        ident = email or user
        if not ident:
            raise PermissionError("Chybí ověřená identita z Keycloak SSO.")
        return fetch_kc_profile(ident)

    def host_context(self) -> tuple[str, str]:
        """Vrátí (origin, prefix) dle X-Forwarded-Host: firma.polarita.cz má čistý kořen '', reditelstvi má '/muj-profil'."""
        xfh = (self.headers.get("X-Forwarded-Host") or self.headers.get("Host") or "").split(",")[0].strip().lower().split(":")[0]
        if xfh == "firma.polarita.cz":
            return ("https://firma.polarita.cz", "")
        return (PORTAL_ORIGIN.rstrip("/"), "/muj-profil")

    def normalize_route(self, raw_path: str) -> str:
        """Sjednotí cesty s prefixem `/muj-profil/...` i bez něj (`/telefon`, `/vaclav-sercl-1001`)."""
        p = raw_path.rstrip("/") or "/"
        if p == "/muj-profil":
            return "/"
        if p.startswith("/muj-profil/"):
            return p[len("/muj-profil"):]
        return p

    def proxy_portal_sock(self, method: str, profile: dict[str, Any], raw_target: str, body: bytes | None = None) -> None:
        """Předá požadavek na interní moduly (/spisy, /lhutnik/, /konfigurator, /web/) přes soukromý socket s ověřenou identitou."""
        if not profile.get("is_executive"):
            self.send_html("<h1>Přístup odepřen</h1><p>Tento modul je dostupný pouze vedení společnosti.</p>", status=403)
            return
        parsed_t = urlparse(raw_target)
        # Staré adresy s `-test` u GET čistě přesměrujeme na ostré URL bez `-test`
        if method in ("GET", "HEAD") and (parsed_t.path.startswith("/lhutnik-test") or parsed_t.path.startswith("/web-test")):
            clean_loc = clean_subapp_urls(parsed_t.path)
            if clean_loc == "/lhutnik-test":
                clean_loc = "/lhutnik/"
            elif clean_loc == "/web-test":
                clean_loc = "/web/"
            if parsed_t.query:
                clean_loc += f"?{parsed_t.query}"
            self.send_response(301)
            self.send_header("Location", clean_loc)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return

        internal_path = map_clean_to_internal_path(parsed_t.path)
        internal_target = internal_path + (f"?{parsed_t.query}" if parsed_t.query else "")

        conn = UnixHTTPConnection(PORTAL_SOCK, timeout=30.0)
        hdrs = {
            "Host": "firma.polarita.cz",
            "X-Forwarded-Proto": "https",
            "X-Forwarded-Host": "firma.polarita.cz",
            "X-Forwarded-User": profile["uid"],
            "X-Forwarded-Email": profile["email"],
        }
        ct = self.headers.get("Content-Type")
        if ct:
            hdrs["Content-Type"] = ct
        accept = self.headers.get("Accept")
        if accept:
            hdrs["Accept"] = accept
        try:
            conn.request(method, internal_target, body=body, headers=hdrs)
            resp = conn.getresponse()
            data = resp.read()
            resp_ct = (resp.getheader("Content-Type") or "").lower()
            if "text/html" in resp_ct and data:
                data = clean_subapp_urls(data.decode("utf-8", errors="replace")).encode("utf-8")
            self.send_response(resp.status)
            skip = {"transfer-encoding", "connection", "keep-alive", "content-length"}
            own_slug = user_slug(profile)
            for k, v in resp.getheaders():
                kl = k.lower()
                if kl in skip:
                    continue
                if kl == "location":
                    if v in ("/", "/prehled"):
                        v = f"/{own_slug}"
                    else:
                        v = clean_subapp_urls(v)
                self.send_header(k, v)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            if method != "HEAD":
                self.wfile.write(data)
        finally:
            conn.close()

    def do_HEAD(self) -> None:
        parsed = urlparse(self.path)
        if is_portal_subapp_path(parsed.path):
            try:
                profile = self.current_profile()
                target = parsed.path + (f"?{parsed.query}" if parsed.query else "")
                self.proxy_portal_sock("HEAD", profile, target)
            except PermissionError:
                self.send_response(403)
                self.end_headers()
            except Exception:
                self.send_response(502)
                self.end_headers()
            return
        self.send_response(405)
        self.end_headers()

    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        origin, prefix = self.host_context()
        path = self.normalize_route(parsed.path)

        if path == "/health":
            self.send_json({"ok": polarita_vlna34_portal is not None, "service": "polarita-muj-profil", "vlna34_portal_loaded": polarita_vlna34_portal is not None, "vlna34_routes_count": len(polarita_vlna34_portal._GET_ROUTES) if polarita_vlna34_portal is not None else 0})
            return

        if path == "/dilna/stitek/overit":
            qs_map = parse_qs(parsed.query, keep_blank_values=True)
            fmt = (qs_map.get("format") or [""])[0].strip().lower()
            accept = str(self.headers.get("Accept") or "").lower()
            want_json = fmt == "json" or "application/json" in accept
            target = "/dilna/stitek/overit" + (f"?{parsed.query}" if parsed.query else "")
            try:
                st_code, payload = polarita_dilensky_terminal.handle_public_label_verify(_LABEL_VERIFY_STORE, target)
            except Exception:
                st_code = 503
                payload = {
                    "stav": "NEDOSTUPNE",
                    "valid": False,
                    "error_code": "REGISTR_DOCASNE_NEDOSTUPNY",
                    "verejna_zprava": "Evidence štítků je dočasně nedostupná. Zkuste ověření zopakovat později.",
                }
            if want_json:
                self.send_json(payload, status=st_code)
            else:
                self.send_html(polarita_dilensky_terminal.render_label_verify_html(st_code, payload), status=st_code)
            return

        if path == "/brand/polarita-logo.jpg":
            if BRAND_LOGO_FILE.is_file():
                raw = BRAND_LOGO_FILE.read_bytes()
                self.send_response(200)
                self.send_header("Content-Type", "image/jpeg")
                self.send_header("Cache-Control", "public, max-age=3600")
                self.send_header("X-Content-Type-Options", "nosniff")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)
            else:
                self.send_json({"error": "Logo nebylo nalezeno."}, status=404)
            return

        if path in ("/kokpit-hlas.js", "/kokpit-hlas-worklet.js"):
            try:
                self.current_profile()
                js_path = HLAS_JS_FILE if path == "/kokpit-hlas.js" else HLAS_WORKLET_FILE
                raw = js_path.read_bytes()
                self.send_response(200)
                self.send_header("Content-Type", "text/javascript; charset=utf-8")
                self.send_header("Cache-Control", "no-store, private")
                self.send_header("X-Content-Type-Options", "nosniff")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)
            except PermissionError as exc:
                self.send_json({"error": str(exc)}, status=403)
            except Exception as exc:
                self.send_json({"error": str(exc)}, status=500)
            return

        if path == "/kokpit-cmdk.js":
            try:
                self.current_profile()
                raw = CMDK_JS_FILE.read_bytes()
                self.send_response(200)
                self.send_header("Content-Type", "text/javascript; charset=utf-8")
                self.send_header("Cache-Control", "no-store, private")
                self.send_header("X-Content-Type-Options", "nosniff")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)
            except PermissionError as exc:
                self.send_json({"error": str(exc)}, status=403)
            except Exception as exc:
                self.send_json({"error": str(exc)}, status=500)
            return

        if path == "/planovac.js":
            try:
                profile = self.current_profile()
                if not _can_access_planovac(profile):
                    self.send_json({"error": "Plánovač úloh je dostupný pouze vedení a oddělení IT."}, status=403)
                    return
                raw = PLANOVAC_JS.encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "text/javascript; charset=utf-8")
                self.send_header("Cache-Control", "no-store, private")
                self.send_header("X-Content-Type-Options", "nosniff")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)
            except PermissionError as exc:
                self.send_json({"error": str(exc)}, status=403)
            except Exception as exc:
                self.send_json({"error": str(exc)}, status=500)
            return

        if path == "/chybnik-widget.js":
            try:
                self.current_profile()
                js_path = CHYBNIK_JS_FILE if CHYBNIK_JS_FILE.is_file() else (Path(__file__).resolve().parent / "chybnik-widget.js")
                raw = js_path.read_bytes()
                self.send_response(200)
                self.send_header("Content-Type", "text/javascript; charset=utf-8")
                self.send_header("Cache-Control", "no-store, private")
                self.send_header("X-Content-Type-Options", "nosniff")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)
            except PermissionError as exc:
                self.send_json({"error": str(exc)}, status=403)
            except Exception as exc:
                _record_backend_500(exc, path)
                self.send_json({"error": str(exc)}, status=500)
            return

        if path == "/chyby":
            try:
                profile = self.current_profile()
                qs = parse_qs(parsed.query)
                flash_msg = (qs.get("flash") or [""])[0][:200]
                init_db()
                with DB_LOCK:
                    con = sqlite3.connect(DB_PATH)
                    try:
                        body_html = chybnik.render_chybnik_html(
                            con,
                            prefix=prefix,
                            can_resolve=_can_access_planovac(profile),
                            release_tag=chybnik.ChybnikConfig.from_env().release,
                            flash=flash_msg,
                        )
                    finally:
                        con.close()
                self.send_html(body_html, status=200)
            except PermissionError as exc:
                self.send_html(f"<h1>Přístup odepřen</h1><p>{html.escape(str(exc))}</p>", status=403)
            except Exception as exc:
                _record_backend_500(exc, path)
                self.send_html(f"<h1>Chyba načtení hlášení chyb</h1><p>{html.escape(str(exc))}</p>", status=500)
            return

        if path == "/api/chyby":
            try:
                self.current_profile()
                init_db()
                with DB_LOCK:
                    con = sqlite3.connect(DB_PATH)
                    try:
                        items = chybnik.list_issues(con)
                    finally:
                        con.close()
                self.send_json({"ok": True, "issues": items}, status=200)
            except PermissionError as exc:
                self.send_json({"ok": False, "error": str(exc)}, status=403)
            except Exception as exc:
                _record_backend_500(exc, path)
                self.send_json({"ok": False, "error": str(exc)}, status=500)
            return

        m_att = re.fullmatch(r"/api/chyby/priloha/([1-9][0-9]*)", path)
        if m_att:
            try:
                self.current_profile()
                init_db()
                with DB_LOCK:
                    con = sqlite3.connect(DB_PATH)
                    try:
                        att = chybnik.get_attachment(con, int(m_att.group(1)))
                    finally:
                        con.close()
                if att is None:
                    self.send_json({"ok": False, "error": "Příloha nebyla nalezena."}, status=404)
                    return
                mime, raw_img = att
                if mime not in chybnik.ALLOWED_SCREENSHOT_MIMES:
                    self.send_json({"ok": False, "error": "Nepodporovaný typ přílohy."}, status=400)
                    return
                self.send_response(200)
                self.send_header("Content-Type", mime)
                self.send_header("Cache-Control", "no-store, private")
                self.send_header("X-Content-Type-Options", "nosniff")
                self.send_header("Content-Length", str(len(raw_img)))
                self.end_headers()
                self.wfile.write(raw_img)
            except PermissionError as exc:
                self.send_json({"ok": False, "error": str(exc)}, status=403)
            except Exception as exc:
                _record_backend_500(exc, path)
                self.send_json({"ok": False, "error": str(exc)}, status=500)
            return

        if path == "/api/hledat":
            try:
                profile = self.current_profile()
                qs = parse_qs(parsed.query)
                q = (qs.get("q") or [""])[0]
                lim = (qs.get("limit") or ["20"])[0]
                offices = ",".join(profile.get("offices") or [])
                is_exec = "1" if profile.get("is_executive") else "0"
                params = urlencode({"q": q, "offices": offices, "exec": is_exec, "limit": lim})
                st, data = metadata_api_json(f"/api/hledat?{params}")
                self.send_json(data, status=st)
            except PermissionError as exc:
                self.send_json({"error": str(exc)}, status=403)
            except Exception as exc:
                self.send_json({"error": f"Vyhledávání je dočasně nedostupné: {exc}"}, status=503)
            return

        if path == "/bom-ce":
            path = "/bom"

        if polarita_vlna34_portal is not None:
            if polarita_vlna34_portal.handles_get(path):
                try:
                    try:
                        profile = self.current_profile()
                    except PermissionError:
                        if path in ("/jednoklik/potvrdit", "/teren/offline", "/teren/manifest.webmanifest", "/teren/sw.js"):
                            profile = {"uid": "public", "email": "", "full_name": "Veřejný přístup", "employee_id": "", "offices": [], "groups": [], "is_executive": False, "is_partner": False}
                        else:
                            raise
                    query = parse_qs(parsed.query)
                    st, ct, body_bytes = polarita_vlna34_portal.dispatch_get(path, query, profile, prefix=prefix)
                    self.send_response(st)
                    self.send_header("Content-Type", ct)
                    for hk, hv in polarita_vlna34_portal.response_headers(path, ct).items():
                        self.send_header(hk, hv)
                    self.send_header("Content-Length", str(len(body_bytes)))
                    self.end_headers()
                    self.wfile.write(body_bytes)
                except PermissionError as exc:
                    self.send_html(f"<h1>Přístup odepřen</h1><p>{html.escape(str(exc))}</p>", status=403)
                except Exception as exc:
                    self.send_html(f"<h1>Chyba modulu Vlny 3+4</h1><p>{html.escape(str(exc))}</p>", status=500)
                return

        if path == "/api/kpi":
            try:
                profile = self.current_profile()
                offices = ",".join(profile.get("offices") or [])
                is_exec = "1" if profile.get("is_executive") else "0"
                st, data = metadata_api_json(f"/api/kpi?offices={offices}&exec={is_exec}")
                self.send_json(data, status=st)
            except PermissionError as exc:
                self.send_json({"error": str(exc)}, status=403)
            except Exception as exc:
                self.send_json({"error": f"KPI jsou dočasně nedostupné: {exc}"}, status=503)
            return

        if path == "/prehled":
            try:
                profile = self.current_profile()
                slug = user_slug(profile)
                target = f"{prefix}/{slug}" if prefix else f"/{slug}"
                self.send_response(302)
                self.send_header("Location", target)
                self.send_header("Cache-Control", "no-store, private")
                self.send_header("Content-Length", "0")
                self.end_headers()
            except PermissionError as exc:
                self.send_html(f"<h1>Přístup odepřen</h1><p>{html.escape(str(exc))}</p>", status=403)
            except Exception as exc:
                self.send_html(f"<h1>Chyba identity</h1><p>{html.escape(str(exc))}</p>", status=500)
            return

        if is_portal_subapp_path(parsed.path):
            try:
                profile = self.current_profile()
                target = parsed.path + (f"?{parsed.query}" if parsed.query else "")
                self.proxy_portal_sock("GET", profile, target)
            except PermissionError as exc:
                self.send_html(f"<h1>Přístup odepřen</h1><p>{html.escape(str(exc))}</p>", status=403)
            except Exception as exc:
                self.send_html(f"<h1>Chyba načtení firemního modulu</h1><p>{html.escape(str(exc))}</p>", status=502)
            return

        if path == "/dohled":
            try:
                profile = self.current_profile()
                if not (profile["is_executive"] or "17" in profile["offices"]):
                    self.send_html("<h1>Přístup odepřen</h1><p>Stav firemních služeb je dostupný vedení a IT.</p>", status=403)
                    return
                self.send_html(render_dohled_page(profile, prefix=prefix), status=200)
            except PermissionError as exc:
                self.send_html(f"<h1>Přístup odepřen</h1><p>{html.escape(str(exc))}</p>", status=403)
            except Exception as exc:
                self.send_html(f"<h1>Chyba načtení dohledu Checkmk</h1><p>{html.escape(str(exc))}</p>", status=500)
            return

        if path == "/planovac":
            try:
                profile = self.current_profile()
                if not _can_access_planovac(profile):
                    self.send_html("<h1>Přístup odepřen</h1><p>Plánovač pravidelných úloh je dostupný vedení a IT.</p>", status=403)
                    return
                q_params = parse_qs(parsed.query)
                force_reload = (q_params.get("obnovit") or ["0"])[0] in ("1", "true", "yes")
                self.send_html(render_planovac_page(profile, prefix=prefix, force=force_reload), status=200)
            except PermissionError as exc:
                self.send_html(f"<h1>Přístup odepřen</h1><p>{html.escape(str(exc))}</p>", status=403)
            except Exception as exc:
                self.send_html(f"<h1>Chyba načtení plánovače úloh</h1><p>{html.escape(str(exc))}</p>", status=500)
            return

        if path in ("/telefon/seznam", "/telefon"):
            try:
                profile = self.current_profile()
                self.send_html(render_phone_directory_page(profile), status=200)
            except PermissionError as exc:
                self.send_html(f"<h1>Přístup odepřen</h1><p>{html.escape(str(exc))}</p>", status=403)
            except Exception as exc:
                self.send_html(f"<h1>Chyba načtení telefonního seznamu</h1><p>{html.escape(str(exc))}</p>", status=500)
            return

        if path in ("/telefon/seznam.pdf", "/telefon.pdf"):
            try:
                profile = self.current_profile()
            except PermissionError as exc:
                self.send_html(f"<h1>Přístup odepřen</h1><p>{html.escape(str(exc))}</p>", status=403)
                return
            raw: bytes | None = None
            try:
                import weasyprint  # type: ignore

                live_html = render_phone_directory_page(profile)
                raw = weasyprint.HTML(string=live_html).write_pdf()
            except Exception:
                pdf_path = Path("/usr/local/lib/polarita-portal/FIREMNI-TELEFONNI-SEZNAM-POLARITA.pdf")
                if pdf_path.is_file():
                    raw = pdf_path.read_bytes()
            if not raw:
                self.send_html("<h1>Telefonní seznam PDF není zatím vygenerován</h1>", status=404)
                return
            self.send_response(200)
            self.send_header("Content-Type", "application/pdf")
            self.send_header("Content-Disposition", 'inline; filename="FIREMNI-TELEFONNI-SEZNAM-POLARITA.pdf"')
            self.send_header("Cache-Control", "no-store, private")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)
            return

        # 1. Jednorázové vydání Linphone XML (bez OIDC cookie, jen token + Tailscale VPN, burn-after-read)
        m_prov = re.fullmatch(r"/telefon/provision/([A-Za-z0-9_-]{32,})\.xml", path)
        if m_prov:
            xml = consume_sip_qr_token(m_prov.group(1))
            if not xml:
                self.send_html(f"<h1>Neplatný nebo již použitý jednorázový odkaz</h1><p>Vygenerujte si nový QR kód na stránce <a href='{prefix or '/'}'>osobního profilu</a>.</p>", status=410)
                return
            self.send_xml(xml, status=200)
            return

        # 2. Uvítací stránka nástupní pozvánky (bez OIDC cookie, jen 48h token + Tailscale VPN)
        m_inv = re.fullmatch(r"/pozvanka/([A-Za-z0-9_-]{32,})", path)
        if m_inv:
            tok = m_inv.group(1)
            now = int(time.time())
            with DB_LOCK:
                con = sqlite3.connect(DB_PATH)
                try:
                    row = con.execute(
                        "SELECT employee_id, email, full_name, employment_type, office_label, expires_at FROM onboarding_invites WHERE token = ?",
                        (tok,),
                    ).fetchone()
                    if row and now <= row[5]:
                        con.execute("UPDATE onboarding_invites SET opened_at = ? WHERE token = ? AND opened_at IS NULL", (now, tok))
                        con.commit()
                finally:
                    con.close()
            if not row or now > row[5]:
                self.send_html("<h1>Pozvánka vypršela nebo neexistuje</h1><p>Požádejte vedení Polarita s.r.o. o vystavení nové pozvánky.</p>", status=410)
                return
            invite = {
                "employee_id": row[0],
                "email": row[1],
                "full_name": row[2],
                "employment_type": row[3],
                "office_label": row[4],
                "expires_at": row[5],
            }
            self.send_html(render_invite_landing(invite), status=200)
            return

        # 3. Chráněný jednotný rozcestník -> přesměrování na osobní URL /<jmeno-prijmeni>-<cislo>
        if path == "/":
            try:
                profile = self.current_profile()
                slug = user_slug(profile)
                target = f"{prefix}/{slug}" if prefix else f"/{slug}"
                self.send_response(302)
                self.send_header("Location", target)
                self.send_header("Cache-Control", "no-store, private")
                self.send_header("Content-Length", "0")
                self.end_headers()
            except PermissionError as exc:
                self.send_html(f"<h1>Přístup odepřen</h1><p>{html.escape(str(exc))}</p>", status=403)
            except Exception as exc:
                self.send_html(f"<h1>Chyba načtení profilu</h1><p>{html.escape(str(exc))}</p>", status=500)
            return

        # 4. Osobní personalizovaná stránka /<jmeno-prijmeni>-<cislo> (i /muj-profil/<jmeno-prijmeni>-<cislo>)
        m_slug = re.fullmatch(r"/([a-z0-9]+(?:-[a-z0-9]+)*-[1-9][0-9]{3})", path)
        if m_slug:
            try:
                profile = self.current_profile()
                own_slug = user_slug(profile)
                if m_slug.group(1) != own_slug:
                    own_url = f"{prefix}/{own_slug}" if prefix else f"/{own_slug}"
                    self.send_html(
                        f"<h1>Přístup odepřen</h1><p>Nemáte oprávnění zobrazit profil jiné osoby. "
                        f"<a href='{html.escape(own_url)}'>Přejít na můj vlastní profil (/{html.escape(own_slug)})</a>.</p>",
                        status=403,
                    )
                    return
                self.send_html(render_profile_page(profile, prefix=prefix), status=200)
            except PermissionError as exc:
                self.send_html(f"<h1>Přístup odepřen</h1><p>{html.escape(str(exc))}</p>", status=403)
            except Exception as exc:
                self.send_html(f"<h1>Chyba načtení profilu</h1><p>{html.escape(str(exc))}</p>", status=500)
            return

        self.send_html("<h1>404 Nenalezeno</h1>", status=404)

    def do_POST(self) -> None:
        parsed = urlparse(self.path)
        origin, prefix = self.host_context()
        path = self.normalize_route(parsed.path)

        allowed_origins = {
            PORTAL_ORIGIN.rstrip("/").lower(),
            "https://firma.polarita.cz",
            origin.rstrip("/").lower(),
        }
        origin_hdr = (self.headers.get("Origin") or "").strip().rstrip("/")
        referer_hdr = (self.headers.get("Referer") or "").strip()
        referer_origin = ""
        if referer_hdr:
            rp = urlparse(referer_hdr)
            if rp.scheme and rp.netloc:
                referer_origin = f"{rp.scheme.lower()}://{rp.netloc.lower()}".rstrip("/")
        if origin_hdr:
            if origin_hdr.lower() not in allowed_origins:
                self.send_html("<h1>Neplatný původ požadavku (CSRF)</h1>", status=403)
                return
        elif referer_origin:
            if referer_origin not in allowed_origins:
                self.send_html("<h1>Neplatný původ požadavku (CSRF)</h1>", status=403)
                return
        elif path != "/jednoklik/potvrdit":
            self.send_html("<h1>Chybí ověřený původ požadavku (CSRF)</h1>", status=403)
            return

        try:
            profile = self.current_profile()
        except PermissionError as exc:
            if path == "/jednoklik/potvrdit":
                profile = {
                    "uid": "public",
                    "email": "",
                    "full_name": "Veřejný přístup",
                    "employee_id": "",
                    "offices": [],
                    "groups": [],
                    "is_executive": False,
                    "is_partner": False,
                }
            else:
                self.send_html(f"<h1>Přístup odepřen</h1><p>{html.escape(str(exc))}</p>", status=403)
                return
        except Exception as exc:
            self.send_html(f"<h1>Chyba identity</h1><p>{html.escape(str(exc))}</p>", status=500)
            return

        if is_portal_subapp_path(parsed.path):
            try:
                clen = int(self.headers.get("Content-Length") or "0")
                raw_bytes = self.rfile.read(min(clen, 4 * 1024 * 1024)) if clen > 0 else b""
                target = parsed.path + (f"?{parsed.query}" if parsed.query else "")
                self.proxy_portal_sock("POST", profile, target, body=raw_bytes)
            except Exception as exc:
                self.send_html(f"<h1>Chyba odeslání do firemního modulu</h1><p>{html.escape(str(exc))}</p>", status=502)
            return

        if polarita_vlna34_portal is not None:
            if polarita_vlna34_portal.handles_post(path):
                try:
                    clen = int(self.headers.get("Content-Length") or "0")
                    raw_bytes = self.rfile.read(min(max(clen, 0), 2 * 1024 * 1024)) if clen > 0 else b""
                    req_ct = self.headers.get("Content-Type") or "application/x-www-form-urlencoded"
                    client_ip = (self.headers.get("X-Forwarded-For") or (self.client_address[0] if self.client_address else "127.0.0.1")).split(",")[0].strip()
                    st, ct, body_bytes = polarita_vlna34_portal.dispatch_post(
                        path, raw_bytes, req_ct, profile, prefix=prefix, client_ip=client_ip
                    )
                    self.send_response(st)
                    self.send_header("Content-Type", ct)
                    for hk, hv in polarita_vlna34_portal.response_headers(path, ct).items():
                        self.send_header(hk, hv)
                    self.send_header("Content-Length", str(len(body_bytes)))
                    self.end_headers()
                    self.wfile.write(body_bytes)
                except PermissionError as exc:
                    self.send_html(f"<h1>Přístup odepřen</h1><p>{html.escape(str(exc))}</p>", status=403)
                except Exception as exc:
                    self.send_html(f"<h1>Chyba modulu Vlny 3+4</h1><p>{html.escape(str(exc))}</p>", status=500)
                return

        if path in ("/api/chyby/hlaseni", "/api/chyby/automaticky", "/api/chyby/vyresit"):
            req_id = secrets.token_hex(8)
            reporter = f"{profile.get('full_name') or ''} ({profile.get('employee_id') or '?'})".strip()
            try:
                clen = int(self.headers.get("Content-Length") or "0")
                max_bytes = 2_600_000 if path == "/api/chyby/hlaseni" else 131_072
                if clen < 0 or clen > max_bytes:
                    self.send_json({"ok": False, "error": "Požadavek překračuje povolenou velikost."}, status=413)
                    return
                raw_bytes = self.rfile.read(clen) if clen > 0 else b"{}"
                ctype = (self.headers.get("Content-Type") or "").lower()

                if path == "/api/chyby/vyresit":
                    if not _can_access_planovac(profile):
                        self.send_json({"ok": False, "error": "Uzavírání chyb je dostupné pouze vedení a oddělení IT."}, status=403)
                        return
                    if "application/json" in ctype:
                        body = json.loads(raw_bytes.decode("utf-8", errors="replace") or "{}")
                    else:
                        parsed_form = parse_qs(raw_bytes.decode("utf-8", errors="replace"))
                        body = {k: v[0] for k, v in parsed_form.items()}
                    issue_id_raw = body.get("issue_id")
                    if not str(issue_id_raw or "").isdigit():
                        raise ValueError("Chybí platné číslo chyby (issue_id).")
                    init_db()
                    with DB_LOCK:
                        con = sqlite3.connect(DB_PATH)
                        try:
                            res = chybnik.resolve_issue(
                                con,
                                int(issue_id_raw),
                                fix_commit_url=str(body.get("fix_commit_url") or ""),
                                retest_result=str(body.get("retest_result") or ""),
                                resolved_by=reporter,
                            )
                        finally:
                            con.close()
                    if "application/json" in ctype:
                        self.send_json(res, status=200)
                    else:
                        target_chyby = f"{prefix}/chyby?flash=" + urlencode({"v": f"Chyba #{res['issue_id']} byla označena jako vyřešená."})[2:]
                        self.send_response(303)
                        self.send_header("Location", target_chyby)
                        self.send_header("Content-Length", "0")
                        self.end_headers()
                    return

                rl_key = profile.get("email") or profile.get("employee_id") or "anon"
                if path == "/api/chyby/automaticky":
                    if not _allow_chybnik_auto_event(str(rl_key), limit=10, window_s=60.0, bucket="auto"):
                        self.send_json({"ok": False, "error": "Příliš mnoho automatických hlášení v krátkém čase."}, status=429)
                        return
                elif path == "/api/chyby/hlaseni":
                    if not _allow_chybnik_auto_event(str(rl_key), limit=15, window_s=60.0, bucket="manual"):
                        self.send_json({"ok": False, "error": "Příliš mnoho ručních hlášení v krátkém čase."}, status=429)
                        return

                body = json.loads(raw_bytes.decode("utf-8", errors="replace") or "{}")
                source_kind = "auto_frontend" if path == "/api/chyby/automaticky" else "manual"
                init_db()
                with DB_LOCK:
                    con = sqlite3.connect(DB_PATH)
                    try:
                        res = chybnik.record_report(
                            con,
                            body,
                            source_kind=source_kind,
                            reporter_label=reporter,
                            request_id=req_id,
                            async_paperclip=True,
                        )
                    finally:
                        con.close()
                self.send_json(res, status=200 if res.get("deduplicated") else 201)
            except ValueError as exc:
                self.send_json({"ok": False, "error": str(exc)}, status=400)
            except LookupError as exc:
                self.send_json({"ok": False, "error": str(exc)}, status=404)
            except Exception as exc:
                _record_backend_500(exc, path, reporter=reporter)
                self.send_json({"ok": False, "error": str(exc)}, status=500)
            return

        if path in ("/api/hlas/token", "/api/hlas/tool"):
            try:
                if kokpit_hlas is None:
                    self.send_json({"ok": False, "error": "Hlasový modul není načten.", "code": "ERROR"}, status=503)
                    return
                clen = int(self.headers.get("Content-Length") or "0")
                raw_json = self.rfile.read(min(max(clen, 0), 65536)).decode("utf-8", errors="replace")
                body = json.loads(raw_json) if raw_json.strip() else {}
                if not isinstance(body, dict):
                    self.send_json({"ok": False, "error": "Očekáván JSON objekt."}, status=400)
                    return
                user_ctx = {
                    "offices": list(profile.get("offices") or []),
                    "is_exec": bool(profile.get("is_executive")),
                    "user_name": str(profile.get("full_name") or profile.get("email") or ""),
                    "employee_id": str(profile.get("employee_id") or ""),
                }
                persona = str(body.get("persona") or "3602").strip()
                if path == "/api/hlas/token":
                    res = kokpit_hlas.mint_ephemeral_token(persona, user_ctx)
                    self.send_json(res, status=200 if res.get("ok") else 403)
                else:
                    tool_name = str(body.get("name") or "").strip()
                    tool_args = body.get("args") or {}
                    res = kokpit_hlas.execute_voice_tool(persona, tool_name, tool_args, user_ctx)
                    status_code = 200 if res.get("ok") else (403 if res.get("code") in ("FORBIDDEN", "KANAL_R_FORBIDDEN") else 400)
                    self.send_json(res, status=status_code)
            except PermissionError as exc:
                self.send_json({"ok": False, "error": str(exc), "code": "FORBIDDEN"}, status=403)
            except Exception as exc:
                self.send_json({"ok": False, "error": str(exc), "code": "ERROR"}, status=502)
            return

        clen = int(self.headers.get("Content-Length") or "0")
        raw_body = self.rfile.read(min(clen, 16384)).decode("utf-8", errors="replace")
        form = {k: v[0] for k, v in parse_qs(raw_body).items()}

        try:
            if path == "/souhlas-hovory":
                save_consent(profile["employee_id"], profile["email"])
                self.send_html(render_profile_page(profile, prefix=prefix, flash="Seznámení s nahráváním firemních hovorů bylo zapsáno. Nyní si můžete vygenerovat jednorázový QR kód pro Linphone.", open_section="phone"))
                return

            if path == "/telefon/qr":
                if not get_consent(profile["employee_id"]):
                    self.send_html(render_profile_page(profile, prefix=prefix, flash="Nejprve potvrďte seznámení s nahráváním firemních hovorů.", open_section="phone"), status=400)
                    return
                tok, _ = create_sip_qr_token(profile)
                url = f"{origin}{prefix}/telefon/provision/{tok}.xml"
                svg = qr_svg(url)
                self.send_html(render_profile_page(profile, prefix=prefix, qr_url=url, qr_svg_html=svg, open_section="phone"))
                return

            if path == "/telefon/pin":
                ext_info = ensure_sip_extension(profile["employee_id"], profile["full_name"], rotate=False)
                pin = load_sip_store().get("vm_1000_pin", ext_info["vm_pin"]) if profile["employee_id"] == "1001" else ext_info["vm_pin"]
                self.send_html(render_profile_page(profile, prefix=prefix, show_vm_pin=pin, open_section="phone"))
                return

            if path == "/telefon/rotovat":
                ensure_sip_extension(profile["employee_id"], profile["full_name"], rotate=True)
                now = int(time.time())
                with DB_LOCK:
                    con = sqlite3.connect(DB_PATH)
                    try:
                        con.execute("UPDATE sip_qr_tokens SET used_at = ? WHERE employee_id = ? AND used_at IS NULL", (now, profile["employee_id"]))
                        con.commit()
                    finally:
                        con.close()
                audit_log({"event": "sip_password_rotated", "employee_id": profile["employee_id"], "email": profile["email"]})
                self.send_html(render_profile_page(profile, prefix=prefix, flash="SIP heslo vaší klapky bylo okamžitě otočeno v Asterisku a staré QR odkazy byly zneplatněny. Pro nové zařízení vygenerujte čerstvý QR kód.", open_section="phone"))
                return

            if path == "/planovac/web-pridat":
                if not profile["is_executive"]:
                    self.send_html("<h1>Přístup odepřen</h1><p>Upravovat seznam sledovaných webů může pouze jednatel.</p>", status=403)
                    return
                w_name = (form.get("name") or "").strip()[:120]
                w_url = (form.get("url") or "").strip()[:240]
                w_owner = (form.get("owner") or "").strip()[:80]
                w_cadence = (form.get("cadence") or "").strip()[:60]
                w_mode = (form.get("mode") or "Řízená hlídka").strip()[:80]
                w_scope = (form.get("scope") or "").strip()[:240]
                if not w_name or not re.match(r"^https?://", w_url) or not w_owner or not w_cadence or not w_scope:
                    raise ValueError("Vyplňte název, platnou URL (https://...), vlastníka, frekvenci i rozsah kontroly.")
                current = [item for item in load_watched_external_portals() if item.get("url") != w_url]
                current.append({
                    "name": w_name,
                    "url": w_url,
                    "owner": w_owner,
                    "cadence": w_cadence,
                    "mode": w_mode,
                    "scope": w_scope,
                })
                save_watched_external_portals(current)
                audit_log({"event": "planovac_portal_added", "email": profile["email"], "url": w_url, "name": w_name})
                self.send_html(render_planovac_page(profile, prefix=prefix, force=True, flash=f"Sledovaný web „{w_name}“ byl přidán do živého seznamu."))
                return

            if path == "/planovac/web-smazat":
                if not profile["is_executive"]:
                    self.send_html("<h1>Přístup odepřen</h1><p>Upravovat seznam sledovaných webů může pouze jednatel.</p>", status=403)
                    return
                w_url = (form.get("url") or "").strip()
                current = load_watched_external_portals()
                remaining = [item for item in current if item.get("url") != w_url]
                save_watched_external_portals(remaining)
                audit_log({"event": "planovac_portal_removed", "email": profile["email"], "url": w_url})
                self.send_html(render_planovac_page(profile, prefix=prefix, force=True, flash="Sledovaný web byl odebrán ze seznamu."))
                return

            if path == "/planovac/web-obnovit":
                if not profile["is_executive"]:
                    self.send_html("<h1>Přístup odepřen</h1><p>Upravovat seznam sledovaných webů může pouze jednatel.</p>", status=403)
                    return
                seeded = [dict(item) for item in WATCHED_EXTERNAL_PORTALS]
                save_watched_external_portals(seeded)
                audit_log({"event": "planovac_portals_restored", "email": profile["email"], "count": len(seeded)})
                self.send_html(render_planovac_page(profile, prefix=prefix, force=True, flash=f"Výchozí seznam {len(seeded)} sledovaných webů byl obnoven."))
                return

            if path == "/vedeni/ukol":
                if not profile["is_executive"]:
                    self.send_html("<h1>Přístup odepřen</h1><p>Zadávat pokyny přes Kokpit jednatele může pouze vedení společnosti.</p>", status=403)
                    return
                assignee = (form.get("assignee") or "3101").strip()
                title = (form.get("title") or "").strip()
                description = (form.get("description") or "").strip()
                priority = (form.get("priority") or "medium").strip().lower()
                if not title or not description:
                    raise ValueError("Zadejte název i popis pokynu.")
                info = create_paperclip_directive(assignee, title, description, priority, created_by=profile["email"])
                self.send_html(render_profile_page(profile, prefix=prefix, directive_info=info))
                return

            if path == "/vedeni/prijmout":
                if not profile["is_executive"]:
                    self.send_html("<h1>Přístup odepřen</h1><p>Přijímat zaměstnance a partnery může pouze vedení společnosti.</p>", status=403)
                    return
                jmeno = (form.get("jmeno") or "").strip()
                prijmeni = (form.get("prijmeni") or "").strip()
                cislo = (form.get("cislo") or "").strip()
                typ = (form.get("typ") or "EMP").strip()
                kancelar = (form.get("kancelar") or "14-elektro-revize").strip()
                pobocka = (form.get("pobocka") or "CZ-101").strip().upper()
                custom_email = (form.get("email") or "").strip().lower()

                if not jmeno or not prijmeni or len(jmeno) > 60 or len(prijmeni) > 60:
                    raise ValueError("Zadejte platné jméno a příjmení.")
                if not re.fullmatch(r"[1-9][0-9]{3}", cislo) or cislo == "1001":
                    raise ValueError("Osobní číslo musí být 4místné (1002–1099 pro EMP, 5001–5499 pro BRI, 5501–5999 pro SUB).")
                num = int(cislo)
                if not ((1002 <= num <= 2999) or (5001 <= num <= 5999)):
                    raise ValueError(
                        "Číslo spadá do rezervovaného bloku (3xxx ai zaměstnanci, 6xxx zařízení, 7xxx kanceláře, 8xxx porady, 9xxx servis/záznamníky). "
                        "Pro lidi použijte 1002–1099 (EMP) nebo 5001–5999 (BRI/SUB)."
                    )
                if typ not in ("EMP", "BRI", "SUB"):
                    raise ValueError("Neplatný typ spolupráce (povoleno EMP, BRI, SUB).")
                if kancelar not in ALLOWED_OFFICES:
                    raise ValueError("Neplatná kancelář.")
                if not re.fullmatch(r"[A-Z]{2}-[1-9][0-9]{2}", pobocka):
                    raise ValueError("Kód pobočky musí mít tvar např. CZ-101.")
                if custom_email and not re.fullmatch(r"[a-z0-9._%+-]+@[a-z0-9.-]+\.[a-z]{2,}", custom_email):
                    raise ValueError("Neplatný formát e-mailové adresy.")

                cmd = [
                    "/usr/bin/python3", str(NOVY_ZAM_SCRIPT), "nastup",
                    "--cislo", cislo,
                    "--jmeno", jmeno,
                    "--prijmeni", prijmeni,
                    "--kancelar", kancelar,
                    "--pobocka", pobocka,
                    "--typ", typ,
                ]
                if custom_email:
                    cmd.extend(["--email", custom_email])
                res = subprocess.run(cmd, text=True, capture_output=True, timeout=60)
                if res.returncode != 0:
                    raise RuntimeError(f"Chyba založení účtu: {(res.stderr or res.stdout)[:400]}")

                m_tok = re.search(r"/pozvanka/([A-Za-z0-9_-]+)", res.stdout)
                m_email = re.search(r"Firemní email:\s*(\S+)", res.stdout)
                created_email = m_email.group(1) if m_email else custom_email
                target = fetch_kc_profile(created_email) if created_email else {"full_name": f"{jmeno} {prijmeni}", "employee_id": cislo, "employment_type": typ, "email": created_email}
                inv_url = f"{origin}{prefix}/pozvanka/{m_tok.group(1)}" if m_tok else f"{origin}{prefix or '/'}"
                info = build_invite_texts(target, inv_url)
                audit_log({"event": "executive_onboarded_user", "by": profile["email"], "employee_id": cislo, "email": target["email"], "type": typ, "office": kancelar})
                self.send_html(render_profile_page(
                    profile,
                    prefix=prefix,
                    flash=f"Účet {typ}-{cislo} ({jmeno} {prijmeni}) byl úspěšně založen v Keycloaku, Zulipu i Asterisku. Níže je připravená pozvánka.",
                    invite_info=info,
                    open_section="exec",
                ))
                return

            if path == "/vedeni/odchod":
                if not profile["is_executive"]:
                    self.send_html("<h1>Přístup odepřen</h1><p>Deaktivovat účty může pouze vedení společnosti.</p>", status=403)
                    return
                target_email = (form.get("email") or "").strip().lower()
                if not target_email or target_email == profile["email"].lower():
                    raise ValueError("Nelze deaktivovat vlastní účet jednatele.")
                target = fetch_kc_profile(target_email)
                if target["employee_id"] == "1001":
                    raise ValueError("Účet STAT-1001 nelze deaktivovat z webového formuláře.")
                res = subprocess.run(
                    ["/usr/bin/python3", str(NOVY_ZAM_SCRIPT), "odchod", "--email", target_email],
                    text=True, capture_output=True, timeout=60,
                )
                if res.returncode != 0:
                    raise RuntimeError(f"Chyba deaktivace účtu: {(res.stderr or res.stdout)[:400]}")
                audit_log({"event": "executive_offboarded_user", "by": profile["email"], "employee_id": target["employee_id"], "email": target_email})
                self.send_html(render_profile_page(
                    profile,
                    prefix=prefix,
                    flash=f"Účet {target['full_name']} ({target_email}, klapka {target['employee_id']}) byl bezpečně deaktivován v Keycloaku, Zulipu i Asterisku a všechny aktivní relace i tokeny byly zneplatněny.",
                    open_section="exec",
                ))
                return

            if path == "/pozvanka/vytvorit":
                if not profile["is_executive"]:
                    self.send_html("<h1>Přístup odepřen</h1><p>Vystavovat pozvánky může pouze vedení společnosti.</p>", status=403)
                    return
                target_email = (form.get("email") or "").strip()
                target = fetch_kc_profile(target_email)
                ensure_sip_extension(target["employee_id"], target["full_name"], rotate=False)
                tok, _ = create_onboarding_invite(target, created_by=profile["email"])
                inv_url = f"{origin}{prefix}/pozvanka/{tok}"
                info = build_invite_texts(target, inv_url)
                self.send_html(render_profile_page(profile, prefix=prefix, invite_info=info, open_section="exec"))
                return

            self.send_html("<h1>404 Nenalezeno</h1>", status=404)
        except Exception as exc:
            self.send_html(f"<h1>Chyba akce</h1><p>{html.escape(str(exc))}</p>", status=500)


def main() -> None:
    init_db()
    threading.Thread(target=_metrics_bg_loop, daemon=True).start()
    srv = ThreadingHTTPServer((LISTEN_HOST, LISTEN_PORT), ProfilHandler)
    print(f"[polarita-muj-profil] Naslouchám na http://{LISTEN_HOST}:{LISTEN_PORT}", flush=True)
    srv.serve_forever()


if __name__ == "__main__":
    main()
