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
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import re
import secrets
import sqlite3
import string
import subprocess
import threading
import time
from typing import Any
from urllib.parse import parse_qs, urlencode, urlparse

LISTEN_HOST = os.environ.get("POLARITA_PROFIL_HOST", "127.0.0.1")
LISTEN_PORT = int(os.environ.get("POLARITA_PROFIL_PORT", "18203"))
PORTAL_ORIGIN = os.environ.get("POLARITA_PORTAL_ORIGIN", "https://reditelstvi.polarita.cz")
AUTH_ORIGIN = os.environ.get("POLARITA_AUTH_ORIGIN", "https://auth.polarita.cz")
TAILNET_HOST = os.environ.get("POLARITA_TAILNET_HOST", "localhost")
KC_HOST = os.environ.get("POLARITA_KC_HOST", "10.239.32.11")
KC_PORT = int(os.environ.get("POLARITA_KC_PORT", "8080"))
REALM = "polarita"
IAM_CLIENT = "polarita-iam-sprava"
ASTERISK_CT = "asterisk-test"
TS_IP = "100.111.119.111"

STATE_DIR = Path(os.environ.get("POLARITA_PROFIL_STATE", "/var/lib/polarita-muj-profil"))
DB_PATH = STATE_DIR / "state.db"
AUDIT_PATH = STATE_DIR / "audit.jsonl"
SIP_CRED_FILE = Path("/etc/polarita/asterisk/sip-creds.cred")
IAM_CRED_FILE = Path("/etc/polarita/iam-proxy/polarita-iam-sprava.cred")

DB_LOCK = threading.Lock()
AUDIT_LOCK = threading.Lock()
SIP_LOCK = threading.Lock()

# Katalog aplikací dostupných zaměstnancům dle kanceláře / typu
APPS_CATALOG: dict[str, dict[str, str]] = {
    "reditelstvi": {"title": "Ředitelství (přehled jednatele)", "url": f"{PORTAL_ORIGIN}/prehled", "desc": "Hlavní manažerský rozcestník a schvalování Decisions"},
    "zulip": {"title": "Týmový chat (Zulip)", "url": f"https://{TAILNET_HOST}:8444/", "desc": "Firemní komunikace podle kanceláří a spisů"},
    "paperclip": {"title": "Řízení firmy (Paperclip)", "url": f"https://{TAILNET_HOST}:8445/", "desc": "Úkoly, schvalování a spolupráce s 20 ai kolegy"},
    "vault": {"title": "Znalostní paměť (Vault)", "url": f"https://{TAILNET_HOST}:8446/pamet/", "desc": "Metodiky, normy, šablony a provozní postupy"},
    "vikunja": {"title": "Úkolovník (Vikunja)", "url": f"https://{TAILNET_HOST}:8447/", "desc": "Osobní i týmové úkoly a termíny"},
    "paperless": {"title": "Archiv dokumentů (Paperless)", "url": f"https://{TAILNET_HOST}:8448/", "desc": "Faktury, smlouvy, protokoly a doklady"},
    "umami": {"title": "Webová analytika (Umami)", "url": f"https://{TAILNET_HOST}:8449/", "desc": "Návštěvnost a konverze firemních webů"},
    "medusa": {"title": "E-shop administrace (MedusaJS)", "url": f"https://{TAILNET_HOST}:8450/app/", "desc": "Objednávky, katalog a ceníky e-shopu"},
    "moodle": {"title": "Akademie Polarita (Moodle)", "url": f"https://{TAILNET_HOST}:8451/my/", "desc": "Školení BOZP, odborné kurzy a zkoušky"},
    "chatwoot": {"title": "Zákaznická podpora (Chatwoot)", "url": f"https://{TAILNET_HOST}:8453/", "desc": "Dotazy zákazníků a příchozí požadavky"},
    "traccar": {"title": "GPS flotila (Traccar)", "url": f"https://{TAILNET_HOST}:8454/", "desc": "Sledování firemních vozidel a kniha jízd"},
    "gitea": {"title": "Firemní Git (Gitea)", "url": f"https://{TAILNET_HOST}/git/user/oauth2/keycloak", "desc": "Zdrojové kódy, konfigurace a dokumentace"},
    "hesla": {"title": "Správce hesel (Vaultwarden)", "url": f"{PORTAL_ORIGIN}/hesla/", "desc": "Trezor pro běžná hesla k externím portálům"},
}

OFFICE_UI_APPS: dict[str, list[str]] = {
    "11": ["reditelstvi", "paperclip", "zulip", "vikunja", "vault", "paperless", "moodle", "chatwoot", "medusa", "umami", "traccar", "gitea", "hesla"],
    "12": ["zulip", "vikunja", "vault", "umami", "moodle", "hesla"],
    "13": ["zulip", "vikunja", "vault", "medusa", "chatwoot", "moodle", "hesla"],
    "14": ["zulip", "vikunja", "vault", "paperless", "traccar", "moodle", "hesla"],
    "15": ["zulip", "vikunja", "vault", "paperless", "moodle", "hesla"],
    "16": ["zulip", "vikunja", "vault", "paperless", "chatwoot", "moodle", "hesla"],
    "17": ["zulip", "vikunja", "vault", "gitea", "moodle", "hesla"],
    "18": ["zulip", "vikunja", "vault", "moodle", "traccar", "hesla"],
}


# =============================================================================
# Čistý pure-Python QR Code SVG generátor (Byte mode, ECC M)
# Podporuje verze 1–10 (až 213 bajtů), 0 externích závislostí, 0 CDN.
# =============================================================================
_QR_SPEC_M: dict[int, tuple[int, int, int, int, int, list[int]]] = {
    # ver: (total_cw, ec_cw_per_blk, g1_blks, g1_data, g2_blks, align_centers)
    1: (26, 10, 1, 16, 0, []),
    2: (44, 16, 1, 28, 0, [6, 18]),
    3: (70, 26, 1, 44, 0, [6, 22]),
    4: (100, 18, 2, 32, 0, [6, 26]),
    5: (134, 24, 2, 43, 0, [6, 30]),
    6: (172, 16, 4, 27, 0, [6, 34]),
    7: (196, 18, 4, 31, 0, [6, 22, 38]),
    8: (242, 22, 2, 38, 2, [6, 24, 42]),
    9: (292, 22, 3, 36, 2, [6, 26, 46]),
    10: (346, 26, 4, 43, 1, [6, 28, 50]),
}

_GF_EXP = [0] * 512
_GF_LOG = [0] * 256
_x = 1
for _i in range(255):
    _GF_EXP[_i] = _x
    _GF_LOG[_x] = _i
    _x <<= 1
    if _x & 0x100:
        _x ^= 0x11D
for _i in range(255, 512):
    _GF_EXP[_i] = _GF_EXP[_i - 255]


def _gf_mul(a: int, b: int) -> int:
    if a == 0 or b == 0:
        return 0
    return _GF_EXP[_GF_LOG[a] + _GF_LOG[b]]


def _rs_gen_poly(deg: int) -> list[int]:
    poly = [1]
    for i in range(deg):
        nxt = [0] * (len(poly) + 1)
        factor = _GF_EXP[i]
        for j, coeff in enumerate(poly):
            nxt[j] ^= coeff
            nxt[j + 1] ^= _gf_mul(coeff, factor)
        poly = nxt
    return poly


def _rs_encode(data: list[int], ec_len: int) -> list[int]:
    gen = _rs_gen_poly(ec_len)
    rem = list(data) + [0] * ec_len
    for i in range(len(data)):
        coef = rem[i]
        if coef != 0:
            for j in range(1, len(gen)):
                rem[i + j] ^= _gf_mul(gen[j], coef)
    return rem[len(data):]


def _bch_format(data5: int) -> int:
    d = data5 << 10
    g = 0b10100110111
    for i in range(4, -1, -1):
        if d & (1 << (i + 10)):
            d ^= g << i
    return ((data5 << 10) | d) ^ 0b101010000010010


def _bch_version(ver: int) -> int:
    d = ver << 12
    g = 0b1111100100101
    for i in range(5, -1, -1):
        if d & (1 << (i + 12)):
            d ^= g << i
    return (ver << 12) | d


def make_qr_matrix(text: str) -> list[list[bool]]:
    raw = text.encode("utf-8")
    ver = None
    for v, (tot, ec_per, g1b, g1d, g2b, _) in _QR_SPEC_M.items():
        cap_data_cw = g1b * g1d + g2b * (g1d + 1)
        cc_bits = 8 if v <= 9 else 16
        if 4 + cc_bits + len(raw) * 8 <= cap_data_cw * 8:
            ver = v
            break
    if ver is None:
        raise ValueError("Text je pro QR kód v1–10 příliš dlouhý.")

    tot, ec_per, g1b, g1d, g2b, aligns = _QR_SPEC_M[ver]
    cap_data_cw = g1b * g1d + g2b * (g1d + 1)
    cc_bits = 8 if ver <= 9 else 16

    bits: list[int] = []
    def push(val: int, nbits: int) -> None:
        for b in range(nbits - 1, -1, -1):
            bits.append((val >> b) & 1)

    push(0b0100, 4)  # Byte mode
    push(len(raw), cc_bits)
    for byte in raw:
        push(byte, 8)
    term = min(4, cap_data_cw * 8 - len(bits))
    push(0, term)
    while len(bits) % 8 != 0:
        bits.append(0)
    data_cw = [sum(bits[i + k] << (7 - k) for k in range(8)) for i in range(0, len(bits), 8)]
    pad_bytes = (0xEC, 0x11)
    pi = 0
    while len(data_cw) < cap_data_cw:
        data_cw.append(pad_bytes[pi % 2])
        pi += 1

    # Rozdělení na bloky + Reed-Solomon ECC
    blocks: list[list[int]] = []
    ec_blocks: list[list[int]] = []
    idx = 0
    for _ in range(g1b):
        blk = data_cw[idx : idx + g1d]
        idx += g1d
        blocks.append(blk)
        ec_blocks.append(_rs_encode(blk, ec_per))
    for _ in range(g2b):
        blk = data_cw[idx : idx + g1d + 1]
        idx += g1d + 1
        blocks.append(blk)
        ec_blocks.append(_rs_encode(blk, ec_per))

    interleaved: list[int] = []
    max_d = max(len(b) for b in blocks)
    for i in range(max_d):
        for blk in blocks:
            if i < len(blk):
                interleaved.append(blk[i])
    for i in range(ec_per):
        for eb in ec_blocks:
            interleaved.append(eb[i])

    out_bits: list[int] = []
    for cw in interleaved:
        for k in range(7, -1, -1):
            out_bits.append((cw >> k) & 1)

    size = 17 + 4 * ver
    grid: list[list[bool | None]] = [[None] * size for _ in range(size)]
    is_func = [[False] * size for _ in range(size)]

    def set_func(r: int, c: int, val: bool) -> None:
        grid[r][c] = val
        is_func[r][c] = True

    # Finder patterns + separators
    for fr, fc in ((0, 0), (0, size - 7), (size - 7, 0)):
        for dr in range(-1, 8):
            for dc in range(-1, 8):
                r, c = fr + dr, fc + dc
                if 0 <= r < size and 0 <= c < size:
                    in_outer = 0 <= dr <= 6 and 0 <= dc <= 6
                    on_border = dr in (0, 6) or dc in (0, 6)
                    in_center = 2 <= dr <= 4 and 2 <= dc <= 4
                    set_func(r, c, in_outer and (on_border or in_center))

    # Timing patterns
    for i in range(8, size - 8):
        set_func(6, i, i % 2 == 0)
        set_func(i, 6, i % 2 == 0)

    # Alignment patterns
    for r0 in aligns:
        for c0 in aligns:
            if is_func[r0][c0]:
                continue
            for dr in range(-2, 3):
                for dc in range(-2, 3):
                    set_func(r0 + dr, c0 + dc, max(abs(dr), abs(dc)) != 1)

    # Reserve format info + dark module
    for i in range(9):
        if i != 6:
            set_func(8, i, False)
            set_func(i, 8, False)
    for i in range(8):
        set_func(8, size - 1 - i, False)
        set_func(size - 1 - i, 8, False)
    set_func(size - 8, 8, True)

    # Version info (v >= 7)
    if ver >= 7:
        vbits = _bch_version(ver)
        for i in range(18):
            bit = bool((vbits >> i) & 1)
            a, b = i // 3, size - 11 + (i % 3)
            set_func(a, b, bit)
            set_func(b, a, bit)

    # Umístění datových bitů (zig-zag zdola/shora)
    bi = 0
    up = True
    col = size - 1
    while col > 0:
        if col == 6:
            col -= 1
        rows = range(size - 1, -1, -1) if up else range(size)
        for r in rows:
            for dc in (0, -1):
                c = col + dc
                if not is_func[r][c]:
                    val = bool(out_bits[bi]) if bi < len(out_bits) else False
                    bi += 1
                    grid[r][c] = val
        up = not up
        col -= 2

    # Výběr nejlepší masky (0–7) dle penalty
    mask_fns = [
        lambda r, c: (r + c) % 2 == 0,
        lambda r, c: r % 2 == 0,
        lambda r, c: c % 3 == 0,
        lambda r, c: (r + c) % 3 == 0,
        lambda r, c: ((r // 2) + (c // 3)) % 2 == 0,
        lambda r, c: ((r * c) % 2) + ((r * c) % 3) == 0,
        lambda r, c: (((r * c) % 2) + ((r * c) % 3)) % 2 == 0,
        lambda r, c: (((r + c) % 2) + ((r * c) % 3)) % 2 == 0,
    ]

    best_grid: list[list[bool]] | None = None
    best_pen = 10**9
    for m_idx, mfn in enumerate(mask_fns):
        cand = [
            [bool(grid[r][c]) ^ (not is_func[r][c] and mfn(r, c)) for c in range(size)]
            for r in range(size)
        ]
        # Zápis format info (ECC M = 00)
        finfo = _bch_format((0b00 << 3) | m_idx)
        coords1 = [(8, 0), (8, 1), (8, 2), (8, 3), (8, 4), (8, 5), (8, 7), (8, 8), (7, 8), (5, 8), (4, 8), (3, 8), (2, 8), (1, 8), (0, 8)]
        coords2 = [(size - 1 - i, 8) for i in range(7)] + [(8, size - 8 + i) for i in range(8)]
        for i in range(15):
            bit = bool((finfo >> (14 - i)) & 1)
            r1, c1 = coords1[i]
            r2, c2 = coords2[i]
            cand[r1][c1] = bit
            cand[r2][c2] = bit

        # Jednoduché skóre penalty (řádky, sloupce, 2x2 bloky, vyvážení)
        pen = 0
        dark = 0
        for r in range(size):
            run_len = 1
            for c in range(size):
                if cand[r][c]:
                    dark += 1
                if c > 0:
                    if cand[r][c] == cand[r][c - 1]:
                        run_len += 1
                    else:
                        if run_len >= 5:
                            pen += 3 + (run_len - 5)
                        run_len = 1
            if run_len >= 5:
                pen += 3 + (run_len - 5)
        for c in range(size):
            run_len = 1
            for r in range(1, size):
                if cand[r][c] == cand[r - 1][c]:
                    run_len += 1
                else:
                    if run_len >= 5:
                        pen += 3 + (run_len - 5)
                    run_len = 1
            if run_len >= 5:
                pen += 3 + (run_len - 5)
        for r in range(size - 1):
            for c in range(size - 1):
                if cand[r][c] == cand[r][c + 1] == cand[r + 1][c] == cand[r + 1][c + 1]:
                    pen += 3
        pen += abs(dark * 20 - size * size * 10) // (size * size) * 10
        if pen < best_pen:
            best_pen = pen
            best_grid = cand

    assert best_grid is not None
    return best_grid


def qr_svg(text: str, box: int = 6, border: int = 4) -> str:
    mat = make_qr_matrix(text)
    n = len(mat)
    dim = (n + 2 * border) * box
    rects = []
    for r, row in enumerate(mat):
        for c, val in enumerate(row):
            if val:
                rects.append(f'<rect x="{(c + border) * box}" y="{(r + border) * box}" width="{box}" height="{box}"/>')
    return (
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {dim} {dim}" width="{dim}" height="{dim}" '
        f'role="img" aria-label="QR kód" style="max-width:260px;height:auto;background:#fff;border-radius:10px;border:1px solid #d7e0ea">'
        f'<rect width="100%" height="100%" fill="#ffffff"/>'
        f'<g fill="#0f172a">{"".join(rects)}</g></svg>'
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
            con.commit()
        finally:
            con.close()


# =============================================================================
# Keycloak Admin REST klient (přímé čtení z 10.239.32.11:8080)
# =============================================================================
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


def kc_token() -> str:
    sec = get_iam_secret()
    conn = HTTPConnection(KC_HOST, KC_PORT, timeout=15)
    body = urlencode({"grant_type": "client_credentials", "client_id": IAM_CLIENT, "client_secret": sec}).encode("utf-8")
    try:
        conn.request(
            "POST",
            f"/identita/realms/{REALM}/protocol/openid-connect/token",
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


def kc_api(tok: str, method: str, path: str, data: Any = None) -> Any:
    conn = HTTPConnection(KC_HOST, KC_PORT, timeout=15)
    hdrs = {"Authorization": f"Bearer {tok}"}
    body = None
    if data is not None:
        hdrs["Content-Type"] = "application/json"
        body = json.dumps(data, ensure_ascii=False).encode("utf-8")
    try:
        conn.request(method, f"/identita/admin/realms/{REALM}{path}", body=body, headers=hdrs)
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
    """Najde nejbližší neobsazené 4místné osobní číslo (bere v potaz i deaktivované účty kvůli auditu)."""
    tok = kc_token()
    users = kc_api(tok, "GET", "/users?max=500") or []
    used = {1001}
    for u in users:
        attrs = u.get("attributes") or {}
        raw = (attrs.get("employee_id") or [""])[0].strip()
        if re.fullmatch(r"[1-9][0-9]{3}", raw):
            used.add(int(raw))
    return str(max(used) + 1)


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
        "local_net=10.239.32.0/24",
        "local_net=127.0.0.0/8",
        f"external_media_address={TS_IP}",
        f"external_signaling_address={TS_IP}",
        "",
        "[transport-tcp]",
        "type=transport",
        "protocol=tcp",
        "bind=0.0.0.0:5060",
        "local_net=10.239.32.0/24",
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
        f"1000 => {data.get('vm_1000_pin', '000000')},Recepce Polarita 16002",
    ]

    for ext, info in sorted((data.get("extensions") or {}).items()):
        if not re.fullmatch(r"[1-9][0-9]{3}", ext):
            continue
        cid = ascii_callerid(info.get("name", f"Linka {ext}"))
        mboxes = f"{ext}@polarita,1000@polarita" if ext == "1001" else f"{ext}@polarita"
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

    # Diagnostická klapka 1099
    if data.get("sip_1099_password"):
        lines.extend([
            "[1099](polarita-ep)",
            "auth=1099-auth",
            "aors=1099",
            'callerid="Polarita Dohled" <1099>',
            "",
            "[1099-auth]",
            "type=auth",
            "auth_type=userpass",
            "username=1099",
            f"password={data['sip_1099_password']}",
            "",
            "[1099](polarita-aor)",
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
    token = secrets.token_urlsafe(32)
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
    domain = urlparse(PORTAL_ORIGIN).hostname or "reditelstvi.polarita.cz"
    cid = html.escape(ascii_callerid(full_name), quote=True)
    pw = html.escape(ext_info["password"], quote=True)
    ext = html.escape(emp_id, quote=True)

    audit_log({"event": "sip_qr_consumed", "employee_id": emp_id, "email": email})
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<config xmlns="http://www.linphone.org/xsds/lpconfig.xsd">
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
"""


def visible_apps_for(profile: dict[str, Any]) -> list[str]:
    if profile["is_partner"]:
        return ["moodle"]
    if profile["is_executive"]:
        return OFFICE_UI_APPS["11"]
    seen: list[str] = []
    for off in profile["offices"]:
        for k in OFFICE_UI_APPS.get(off, []):
            if k not in seen:
                seen.append(k)
    if not seen:
        seen = ["zulip", "vikunja", "moodle", "hesla"]
    return seen


def render_profile_page(
    profile: dict[str, Any],
    *,
    flash: str = "",
    qr_url: str = "",
    qr_svg_html: str = "",
    invite_info: dict[str, str] | None = None,
    show_vm_pin: str = "",
) -> str:
    esc = html.escape
    emp_id = profile["employee_id"] or "—"
    consent_ts = get_consent(emp_id) if emp_id != "—" else None
    app_keys = visible_apps_for(profile)
    app_tiles = "".join(
        f'<a class="app-tile" href="{esc(APPS_CATALOG[k]["url"])}" target="_blank" rel="noopener">'
        f'<strong>{esc(APPS_CATALOG[k]["title"])}</strong><span>{esc(APPS_CATALOG[k]["desc"])}</span></a>'
        for k in app_keys if k in APPS_CATALOG
    )

    flash_html = f'<div class="alert alert-ok">{esc(flash)}</div>' if flash else ""
    webauthn_badge = (
        '<span class="badge badge-ok">YubiKey / Passkey aktivní</span>'
        if profile["has_webauthn"]
        else '<span class="badge badge-warn">Doporučeno přidat Passkey / YubiKey</span>'
    )

    # Sekce Telefon (Linphone QR)
    if not re.fullmatch(r"[1-9][0-9]{3}", emp_id):
        phone_section = '<p>Váš účet zatím nemá přidělené 4místné osobní číslo (klapku). Kontaktujte jednatele.</p>'
    elif not consent_ts:
        phone_section = f"""
        <div class="alert alert-warn">
          Před prvním vygenerováním jednorázového QR kódu pro firemní telefon potvrďte seznámení s tím, že vnější a recepční hovory na lince <code>1000</code> jsou nahrávány a přepisovány dle provozního řádu Polarita s.r.o. (vnitřní hovory a kanál zaměstnance nikdy nepodléhají emoční analýze).
        </div>
        <form method="post" action="/muj-profil/souhlas-hovory">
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
                2. Otevřete aplikaci <strong>Linphone</strong> → <em>Načíst vzdálenou konfiguraci (Fetch Remote Configuration)</em> → <strong>Naskenovat QR kód</strong>.<br>
                3. Po 1 stažení se odkaz automaticky zničí (<em>burn-after-read</em>). Potom zkuste vytočit <code>9000</code> (echo test).</p>
                <p style="font-size:12px">Záložní odkaz pro ruční vložení v Linphonu:<br><code>{esc(qr_url)}</code></p>
              </div>
            </div>
            """
        vm_block = f'<div class="alert">PIN vaší hlasové schránky (<code>9001</code>): <code>{esc(show_vm_pin)}</code></div>' if show_vm_pin else ""
        phone_section = f"""
        <p>Vaše přidělená linka je <strong><code>{esc(emp_id)}</code></strong> (seznámení potvrzeno {esc(consent_ts[:10])}). Hlavní recepce firmy: <code>1000</code> · diktát: <code>16002</code> · echo test: <code>9000</code> · hlasová schránka: <code>9001</code>.</p>
        {qr_block}
        {vm_block}
        <div class="row">
          <form method="post" action="/muj-profil/telefon/qr"><button class="btn" type="submit">Vygenerovat jednorázový QR kód pro Linphone</button></form>
          <form method="post" action="/muj-profil/telefon/pin"><button class="btn btn-sec" type="submit">Zobrazit PIN schránky</button></form>
          <form method="post" action="/muj-profil/telefon/rotovat" onsubmit="return confirm('Opravdu otočit SIP heslo? Starý telefon přestane volat, dokud nenaskenujete nový QR kód.');">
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
            <form method="post" action="/muj-profil/vedeni/odchod" class="row" onsubmit="return confirm('Opravdu okamžitě deaktivovat vybranou osobu a zneplatnit všechny její přístupy?');">
              <select name="email" style="max-width:440px">{leaver_opts}</select>
              <button class="btn btn-danger" type="submit">Deaktivovat účet a odebrat přístupy</button>
            </form>
            """
        exec_section = f"""
        <div class="card">
          <h2>5. Přijmout nového zaměstnance nebo partnera (jen vedení)</h2>
          <p>Jedním kliknutím založí centrální účet v Keycloaku (s povinným Passkey/YubiKey), účet v Zulipu (u zaměstnanců), aktivní telefonní klapku v Asterisku a rovnou vygeneruje 48h nástupní pozvánku do E-mailu i SMS.</p>
          <form method="post" action="/muj-profil/vedeni/prijmout">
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
              <div><label for="email_custom">Vlastní e-mail (nepovinné — jinak jmeno.prijmeni@polarita.cz)</label><input id="email_custom" name="email" type="email" placeholder="ponechte prázdné pro firemní"></div>
            </div>
            <button class="btn" type="submit">Přijmout a vystavit pozvánku (Keycloak + Zulip + Asterisk + QR)</button>
          </form>

          <hr class="sep">
          <h3 style="margin:0 0 8px;font-size:15px">Znovu vystavit 48h pozvánku existující osobě</h3>
          <form method="post" action="/muj-profil/pozvanka/vytvorit" class="row">
            <select name="email" style="max-width:440px">{opts}</select>
            <button class="btn btn-sec" type="submit">Vystavit pozvánku (E-mail + SMS)</button>
          </form>
          {inv_block}
          {leaver_block}
        </div>
        """

    groups_text = ", ".join(profile["groups"]) if profile["groups"] else "—"
    return f"""<!doctype html>
<html lang="cs">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width,initial-scale=1">
  <title>Můj profil a nastavení · Polarita s.r.o.</title>
  <style>{CSS}</style>
</head>
<body>
  <div class="wrap">
    <div class="top">
      <div>
        <div class="brand">Polarita s.r.o. · Osobní profil a nastavení</div>
        <p style="margin:2px 0 0;font-size:13px">Jednotné samoobslužné nastavení po přihlášení přes Keycloak SSO</p>
      </div>
      <div class="row" style="margin:0">
        {('<a class="btn btn-sec" href="/prehled">Ředitelství</a>' if profile["is_executive"] else '')}
        <a class="btn btn-sec" href="/muj-profil/oauth2/sign_out?rd=/odhlaseno">Odhlásit se</a>
      </div>
    </div>

    {flash_html}

    <div class="card">
      <h1>{esc(profile['full_name'])} <span class="badge">{esc(profile['employment_type'])}-{esc(emp_id)}</span></h1>
      <dl class="kv" style="margin-top:12px">
        <dt>Firemní e-mail</dt><dd>{esc(profile['email'])}</dd>
        <dt>Osobní číslo / klapka</dt><dd><code>{esc(emp_id)}</code></dd>
        <dt>Pobočka</dt><dd>{esc(profile['branch_id'])}</dd>
        <dt>Kancelář / role IAM</dt><dd>{esc(groups_text)}</dd>
        <dt>Zabezpečení účtu</dt><dd>{webauthn_badge}</dd>
      </dl>
    </div>

    <div class="card">
      <h2>1. Centrální identita a zabezpečení (Keycloak SSO)</h2>
      <p>Jediným firemním účtem se bez dalšího hesla přihlašujete do všech svých povolených aplikací. Zde si můžete kdykoliv přidat nebo spravovat svůj <strong>Passkey / YubiKey</strong> nebo zkontrolovat aktivní relace.</p>
      <a class="btn" href="{esc(AUTH_ORIGIN)}/identita/realms/{REALM}/account/" target="_blank" rel="noopener">Otevřít správu mého účtu v Keycloaku</a>
    </div>

    <div class="card">
      <h2>2. Firemní telefon (Linphone — nastavení 1 QR kódem)</h2>
      {phone_section}
    </div>

    <div class="card">
      <h2>3. Moje firemní aplikace (podle vaší role)</h2>
      <p>Všechny níže uvedené systémy používají vaše jednotné přihlášení Polarita — žádné samostatné heslo nepotřebujete.</p>
      <div class="apps">{app_tiles}</div>
    </div>

    <div class="card">
      <h2>4. Firemní pošta a správce hesel</h2>
      <dl class="kv">
        <dt>E-mailová adresa</dt><dd><code>{esc(profile['email'])}</code> (připravováno pro <code>Stalwart Mail</code> / Thunderbird)</dd>
        <dt>Vzdálený přístup (VPN)</dt><dd><strong>Tailscale</strong> — musí být zapnutý pro přístup k interním aplikacím a telefonu</dd>
        <dt>Správce běžných hesel</dt><dd><a href="{esc(PORTAL_ORIGIN)}/hesla/" target="_blank" rel="noopener">Otevřít firemní Vaultwarden</a></dd>
      </dl>
    </div>

    {exec_section}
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


# =============================================================================
# HTTP Handler
# =============================================================================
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
        self.send_header("Content-Security-Policy", "default-src 'self'; style-src 'unsafe-inline'; img-src 'self' data:; frame-ancestors 'none'")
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

    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        path = parsed.path.rstrip("/") or "/"

        if path == "/muj-profil/health":
            self.send_json({"ok": True, "service": "polarita-muj-profil"})
            return

        # 1. Jednorázové vydání Linphone XML (bez OIDC cookie, jen 256bit token + Tailscale VPN, burn-after-read)
        m_prov = re.fullmatch(r"/muj-profil/telefon/provision/([A-Za-z0-9_-]{32,})\.xml", path)
        if m_prov:
            xml = consume_sip_qr_token(m_prov.group(1))
            if not xml:
                self.send_html("<h1>Neplatný nebo již použitý jednorázový odkaz</h1><p>Vygenerujte si nový QR kód na stránce <a href='/muj-profil'>/muj-profil</a>.</p>", status=410)
                return
            self.send_xml(xml, status=200)
            return

        # 2. Uvítací stránka nástupní pozvánky (bez OIDC cookie, jen 48h token + Tailscale VPN)
        m_inv = re.fullmatch(r"/muj-profil/pozvanka/([A-Za-z0-9_-]{32,})", path)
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

        # 3. Chráněná hlavní stránka osobního profilu (/muj-profil)
        if path in ("/", "/muj-profil"):
            try:
                profile = self.current_profile()
                self.send_html(render_profile_page(profile), status=200)
            except PermissionError as exc:
                self.send_html(f"<h1>Přístup odepřen</h1><p>{html.escape(str(exc))}</p>", status=403)
            except Exception as exc:
                self.send_html(f"<h1>Chyba načtení profilu</h1><p>{html.escape(str(exc))}</p>", status=500)
            return

        self.send_html("<h1>404 Nenalezeno</h1>", status=404)

    def do_POST(self) -> None:
        parsed = urlparse(self.path)
        path = parsed.path.rstrip("/") or "/"
        clen = int(self.headers.get("Content-Length") or "0")
        raw_body = self.rfile.read(min(clen, 16384)).decode("utf-8", errors="replace")
        form = {k: v[0] for k, v in parse_qs(raw_body).items()}

        try:
            profile = self.current_profile()
        except PermissionError as exc:
            self.send_html(f"<h1>Přístup odepřen</h1><p>{html.escape(str(exc))}</p>", status=403)
            return
        except Exception as exc:
            self.send_html(f"<h1>Chyba identity</h1><p>{html.escape(str(exc))}</p>", status=500)
            return

        try:
            if path == "/muj-profil/souhlas-hovory":
                save_consent(profile["employee_id"], profile["email"])
                self.send_html(render_profile_page(profile, flash="Seznámení s nahráváním firemních hovorů bylo zapsáno. Nyní si můžete vygenerovat jednorázový QR kód pro Linphone."))
                return

            if path == "/muj-profil/telefon/qr":
                if not get_consent(profile["employee_id"]):
                    self.send_html(render_profile_page(profile, flash="Nejprve potvrďte seznámení s nahráváním firemních hovorů."), status=400)
                    return
                tok, _ = create_sip_qr_token(profile)
                url = f"{PORTAL_ORIGIN}/muj-profil/telefon/provision/{tok}.xml"
                svg = qr_svg(url)
                self.send_html(render_profile_page(profile, qr_url=url, qr_svg_html=svg))
                return

            if path == "/muj-profil/telefon/pin":
                ext_info = ensure_sip_extension(profile["employee_id"], profile["full_name"], rotate=False)
                pin = load_sip_store().get("vm_1000_pin", ext_info["vm_pin"]) if profile["employee_id"] == "1001" else ext_info["vm_pin"]
                self.send_html(render_profile_page(profile, show_vm_pin=pin))
                return

            if path == "/muj-profil/telefon/rotovat":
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
                self.send_html(render_profile_page(profile, flash="SIP heslo vaší klapky bylo okamžitě otočeno v Asterisku a staré QR odkazy byly zneplatněny. Pro nové zařízení vygenerujte čerstvý QR kód."))
                return

            if path == "/muj-profil/vedeni/prijmout":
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
                    raise ValueError("Osobní číslo musí být 4místné (1002–9999).")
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

                m_url = re.search(r"https://reditelstvi\.polarita\.cz/muj-profil/pozvanka/[A-Za-z0-9_-]+", res.stdout)
                m_email = re.search(r"Firemní email:\s*(\S+)", res.stdout)
                created_email = m_email.group(1) if m_email else custom_email
                target = fetch_kc_profile(created_email) if created_email else {"full_name": f"{jmeno} {prijmeni}", "employee_id": cislo, "employment_type": typ, "email": created_email}
                inv_url = m_url.group(0) if m_url else f"{PORTAL_ORIGIN}/muj-profil"
                info = build_invite_texts(target, inv_url)
                audit_log({"event": "executive_onboarded_user", "by": profile["email"], "employee_id": cislo, "email": target["email"], "type": typ, "office": kancelar})
                self.send_html(render_profile_page(
                    profile,
                    flash=f"Účet {typ}-{cislo} ({jmeno} {prijmeni}) byl úspěšně založen v Keycloaku, Zulipu i Asterisku. Níže je připravená pozvánka.",
                    invite_info=info,
                ))
                return

            if path == "/muj-profil/vedeni/odchod":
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
                    flash=f"Účet {target['full_name']} ({target_email}, klapka {target['employee_id']}) byl bezpečně deaktivován v Keycloaku, Zulipu i Asterisku a všechny aktivní relace i tokeny byly zneplatněny.",
                ))
                return

            if path == "/muj-profil/pozvanka/vytvorit":
                if not profile["is_executive"]:
                    self.send_html("<h1>Přístup odepřen</h1><p>Vystavovat pozvánky může pouze vedení společnosti.</p>", status=403)
                    return
                target_email = (form.get("email") or "").strip()
                target = fetch_kc_profile(target_email)
                ensure_sip_extension(target["employee_id"], target["full_name"], rotate=False)
                tok, _ = create_onboarding_invite(target, created_by=profile["email"])
                inv_url = f"{PORTAL_ORIGIN}/muj-profil/pozvanka/{tok}"
                info = build_invite_texts(target, inv_url)
                self.send_html(render_profile_page(profile, invite_info=info))
                return

            self.send_html("<h1>404 Nenalezeno</h1>", status=404)
        except Exception as exc:
            self.send_html(f"<h1>Chyba akce</h1><p>{html.escape(str(exc))}</p>", status=500)


def main() -> None:
    init_db()
    srv = ThreadingHTTPServer((LISTEN_HOST, LISTEN_PORT), ProfilHandler)
    print(f"[polarita-muj-profil] Naslouchám na http://{LISTEN_HOST}:{LISTEN_PORT}", flush=True)
    srv.serve_forever()


if __name__ == "__main__":
    main()
