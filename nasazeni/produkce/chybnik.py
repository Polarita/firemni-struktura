#!/usr/bin/env python3
"""Samohostovaný sběr chyb, vizuální hlášení a synchronizace s Gitea Issues / Paperclipem.

Tři pilíře bez externího SaaS:
1. Vizuální widget „Nahlásit chybu“ (popis, výběr prvku, snímek obrazovky, očištěná konzole a síť, náhled před odesláním).
2. Automatické zachycení a seskupení výjimek ze serveru i webu (vč. volitelného předání do GlitchTip/Sentry DSN).
3. Jediný vývojářský úkol v Gitea Issues + volitelné předání do Paperclipu s deduplikací podle otisku (fingerprint).
"""
from __future__ import annotations

import base64
from dataclasses import dataclass
import datetime as dt
import hashlib
import html
import ipaddress
import json
import os
from pathlib import Path
import re
import sqlite3
import ssl
import subprocess
import threading
import traceback
from typing import Any, Callable
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit
from urllib.request import Request, urlopen

MAX_SCREENSHOT_BYTES = 1_572_864  # 1,5 MiB
MAX_CONSOLE_ENTRIES = 30
MAX_NETWORK_ENTRIES = 30
MAX_TITLE_CHARS = 180
MAX_DESC_CHARS = 4000
MAX_SELECTOR_CHARS = 240
MAX_MESSAGE_CHARS = 1000
MAX_STACK_CHARS = 4000
VALID_SEVERITIES = ("nizka", "stredni", "vysoka", "kriticka")
ALLOWED_SCREENSHOT_MIMES = {
    "image/png": b"\x89PNG\r\n\x1a\n",
    "image/jpeg": b"\xff\xd8\xff",
    "image/webp": b"RIFF",
}

_SENSITIVE_QUERY_KEYS = frozenset({
    "token", "access_token", "refresh_token", "id_token", "code", "state",
    "password", "heslo", "passwd", "pwd", "secret", "api_key", "apikey", "key",
    "auth", "authorization", "session", "session_token", "sig", "signature",
    "cookie", "email", "e-mail", "tel", "telefon", "phone", "rc", "rodne_cislo",
    "iban", "hmac", "nonce",
})

_SCRUB_PATTERNS: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z0-9 ]*PRIVATE KEY-----"), "[CENZUROVANO_KLIC]"),
    (re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{6,}\b"), "[CENZUROVANO_JWT]"),
    (re.compile(r"(?i)\b(Bearer|Basic)\s+[A-Za-z0-9._~+/=-]{6,}"), r"\1 [CENZUROVANO_TOKEN]"),
    (re.compile(r"(?i)(__(?:Secure|Host)-[A-Za-z0-9._-]+|polzulip[a-z0-9_]*|pol_medusa_sid|MoodleSession[A-Za-z0-9_]*|i_like_gitea|_chatwoot_session)=[^;\s&\"']+"), r"\1=[CENZUROVANO]"),
    (re.compile(r"(?i)(\b(?:cookie|set-cookie)\s*:\s*)([^\r\n]+)"), r"\1[CENZUROVANO]"),
    (re.compile(r"(?i)(\b(?:password|heslo|passwd|pwd|secret|token|api[_-]?key|authorization|session(?:_token)?|csrf[_-]?token|cookie|set-cookie)\b\s*[:=]\s*['\"]?)([^'\"\s,;}{&]+)"), r"\1[CENZUROVANO]"),
    (re.compile(r"\b[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}\b"), "[CENZUROVANO_EMAIL]"),
    (re.compile(r"(?:\+420|00420)\s*(?:\d{3}\s*){3}"), "[CENZUROVANO_TEL]"),
    (re.compile(r"\b\d{6}/\d{3,4}\b"), "[CENZUROVANO_RC]"),
    (re.compile(r"\b[A-Z]{2}\d{2}(?:\s?[0-9A-Z]{4}){2,6}\b"), "[CENZUROVANO_IBAN]"),
]

_FP_HEX_LONG_RE = re.compile(r"\b[0-9a-fA-F]{16,}\b")
_FP_UUID_RE = re.compile(r"\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\b")
_FP_ISO_RE = re.compile(r"\b\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2})?\b")
_FP_NUM_RE = re.compile(r"\b\d+\b")
_FP_SPACE_RE = re.compile(r"\s+")
_SAFE_URL_RE = re.compile(r"^https?://[^\s<>\"']{1,500}$")
_SAFE_SHA_RE = re.compile(r"^[0-9a-fA-F]{7,40}$")


def utc_now_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def scrub_text(value: Any, max_len: int = 2000) -> str:
    """Odstraní tajemství, tokeny, cookies a osobní údaje z libovolného textu."""
    if value is None:
        return ""
    text = str(value)
    for pat, repl in _SCRUB_PATTERNS:
        text = pat.sub(repl, text)
    text = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]", "", text)
    if len(text) > max_len:
        text = text[:max_len] + "…"
    return text.strip()


def scrub_url(raw_url: Any, max_len: int = 512) -> str:
    """Očistí URL o přihlašovací údaje v authority a citlivé query parametry."""
    if raw_url is None:
        return ""
    s = str(raw_url).strip()
    if not s:
        return ""
    try:
        parts = urlsplit(s)
        netloc = parts.netloc
        if "@" in netloc:
            netloc = netloc.split("@", 1)[1]
        cleaned_qs = []
        for k, v in parse_qsl(parts.query, keep_blank_values=True):
            if k.lower() in _SENSITIVE_QUERY_KEYS:
                cleaned_qs.append((k, "[CENZUROVANO]"))
            else:
                cleaned_qs.append((k, scrub_text(v, max_len=120)))
        rebuilt = urlunsplit((parts.scheme, netloc, parts.path, urlencode(cleaned_qs, doseq=True), ""))
        return scrub_text(rebuilt, max_len=max_len)
    except Exception:
        return scrub_text(s, max_len=max_len)


def scrub_console_entries(entries: Any) -> list[dict[str, str]]:
    """Očistí a omezí záznamy z konzole prohlížeče."""
    if not isinstance(entries, list):
        return []
    cleaned: list[dict[str, str]] = []
    for item in entries[-MAX_CONSOLE_ENTRIES:]:
        if not isinstance(item, dict):
            continue
        level = str(item.get("level") or "error").strip().lower()[:16]
        if level not in ("error", "warn", "info", "log"):
            level = "error"
        msg = scrub_text(item.get("message") or item.get("msg") or "", max_len=500)
        ts = scrub_text(item.get("ts") or item.get("time") or "", max_len=40)
        if msg:
            cleaned.append({"ts": ts, "level": level, "message": msg})
    return cleaned


def scrub_network_entries(entries: Any) -> list[dict[str, Any]]:
    """Očistí a omezí metadata síťových chyb (bez hlaviček a bez těl požadavků)."""
    if not isinstance(entries, list):
        return []
    cleaned: list[dict[str, Any]] = []
    for item in entries[-MAX_NETWORK_ENTRIES:]:
        if not isinstance(item, dict):
            continue
        method = re.sub(r"[^A-Z]", "", str(item.get("method") or "GET").upper())[:12] or "GET"
        url = scrub_url(item.get("url") or "")
        try:
            status = int(item.get("status") or 0)
        except (TypeError, ValueError):
            status = 0
        try:
            duration_ms = max(0, min(int(item.get("duration_ms") or 0), 600_000))
        except (TypeError, ValueError):
            duration_ms = 0
        ts = scrub_text(item.get("ts") or "", max_len=40)
        if url:
            cleaned.append({
                "ts": ts,
                "method": method,
                "url": url,
                "status": status,
                "duration_ms": duration_ms,
            })
    return cleaned


def validate_screenshot_data_url(raw_data: Any) -> tuple[str | None, bytes | None, str | None]:
    """Ověří volitelný data:image/(png|jpeg|webp);base64 snímek včetně binární hlavičky."""
    if raw_data is None or str(raw_data).strip() == "":
        return None, None, None
    text = str(raw_data).strip()
    m = re.fullmatch(r"data:(image/(?:png|jpeg|webp));base64,([A-Za-z0-9+/=\r\n]+)", text)
    if not m:
        raise ValueError("Nepodporovaný formát snímku obrazovky (povoleno pouze PNG, JPEG nebo WebP).")
    mime = m.group(1).lower()
    b64_payload = re.sub(r"\s+", "", m.group(2))
    # Rychlý předběžný limit před alokací velkého bufferu
    if len(b64_payload) > (MAX_SCREENSHOT_BYTES * 4 // 3) + 16:
        raise ValueError("Snímek obrazovky překračuje limit 1,5 MiB.")
    try:
        raw_bytes = base64.b64decode(b64_payload, validate=True)
    except Exception as exc:
        raise ValueError("Neplatné kódování base64 snímku obrazovky.") from exc
    if len(raw_bytes) < 16 or len(raw_bytes) > MAX_SCREENSHOT_BYTES:
        raise ValueError("Neplatná velikost snímku obrazovky (povoleno 16 B až 1,5 MiB).")
    magic = ALLOWED_SCREENSHOT_MIMES[mime]
    if not raw_bytes.startswith(magic):
        raise ValueError("Obsah souboru neodpovídá deklarovanému typu obrázku.")
    if mime == "image/webp" and raw_bytes[8:12] != b"WEBP":
        raise ValueError("Neplatná hlavička WebP snímku obrazovky.")
    digest = hashlib.sha256(raw_bytes).hexdigest()
    return mime, raw_bytes, digest


def compute_fingerprint(
    *,
    app: str,
    source_group: str,
    error_type: str,
    location: str,
    message: str,
) -> str:
    """Vytvoří stabilní 16znakový otisk chyby pro seskupování stejných výskytů."""
    norm_msg = scrub_text(message, max_len=300)
    norm_msg = _FP_UUID_RE.sub("<uuid>", norm_msg)
    norm_msg = _FP_ISO_RE.sub("<cas>", norm_msg)
    norm_msg = _FP_HEX_LONG_RE.sub("<hex>", norm_msg)
    norm_msg = _FP_NUM_RE.sub("<n>", norm_msg)
    norm_msg = _FP_SPACE_RE.sub(" ", norm_msg).strip().lower()

    clean_loc_url = scrub_url(location, max_len=200)
    try:
        lp = urlsplit(clean_loc_url)
        norm_loc = urlunsplit((lp.scheme, lp.netloc, lp.path, "", "")) if (lp.scheme or lp.netloc) else lp.path
    except Exception:
        norm_loc = clean_loc_url.split("?", 1)[0].split("#", 1)[0]
    norm_loc = _FP_UUID_RE.sub("<uuid>", norm_loc)
    norm_loc = _FP_NUM_RE.sub("<n>", norm_loc).lower()

    parts = [
        (app or "portal").strip().lower()[:40],
        (source_group or "manual").strip().lower()[:24],
        (error_type or "chyba").strip().lower()[:80],
        norm_loc,
        norm_msg,
    ]
    return hashlib.sha256("|".join(parts).encode("utf-8")).hexdigest()[:16]


@dataclass
class ChybnikConfig:
    gitea_api_url: str = ""
    gitea_owner: str = ""
    gitea_repo: str = ""
    gitea_user: str = ""
    gitea_cred_name: str = "gitea-sprava"
    gitea_token_file: str = ""
    gitea_ca_file: str = ""
    release: str = "Polarita-5.7"
    paperclip_dispatch_cmd: str = ""
    paperclip_company_id: str = ""
    paperclip_agent_id: str = ""
    sentry_dsn: str = ""

    @classmethod
    def from_env(cls) -> "ChybnikConfig":
        return cls(
            gitea_api_url=os.environ.get("CHYBNIK_GITEA_URL", "").strip().rstrip("/"),
            gitea_owner=os.environ.get("CHYBNIK_GITEA_OWNER", "").strip(),
            gitea_repo=os.environ.get("CHYBNIK_GITEA_REPO", "").strip(),
            gitea_user=os.environ.get("CHYBNIK_GITEA_USER", "").strip(),
            gitea_cred_name=os.environ.get("CHYBNIK_GITEA_CRED_NAME", "gitea-sprava").strip(),
            gitea_token_file=os.environ.get("CHYBNIK_GITEA_TOKEN_FILE", "").strip(),
            gitea_ca_file=os.environ.get("CHYBNIK_GITEA_CA_FILE", "").strip(),
            release=os.environ.get("CHYBNIK_RELEASE", "Polarita-5.7").strip() or "Polarita-5.7",
            paperclip_dispatch_cmd=os.environ.get("CHYBNIK_PAPERCLIP_DISPATCH_CMD", "").strip(),
            paperclip_company_id=os.environ.get("CHYBNIK_PAPERCLIP_COMPANY_ID", "").strip(),
            paperclip_agent_id=os.environ.get("CHYBNIK_PAPERCLIP_AGENT_ID", "").strip(),
            sentry_dsn=os.environ.get("CHYBNIK_SENTRY_DSN", "").strip(),
        )

    def read_gitea_secret(self) -> str:
        cred_dir = os.environ.get("CREDENTIALS_DIRECTORY", "").strip()
        if cred_dir and self.gitea_cred_name:
            cred_path = Path(cred_dir) / self.gitea_cred_name
            if cred_path.is_file():
                val = cred_path.read_text(encoding="utf-8").strip()
                if val:
                    return val
        if self.gitea_token_file:
            tf = Path(self.gitea_token_file)
            if tf.is_file():
                val = tf.read_text(encoding="utf-8").strip()
                if val:
                    return val
        return ""


def init_schema(con: sqlite3.Connection) -> None:
    """Idempotentně založí tabulky a indexy pro sběr chyb v SQLite."""
    con.execute(
        """
        CREATE TABLE IF NOT EXISTS chybnik_issues (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            fingerprint TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'open',
            source_group TEXT NOT NULL DEFAULT 'manual',
            app TEXT NOT NULL DEFAULT 'portal',
            release_tag TEXT NOT NULL DEFAULT 'Polarita-5.7',
            severity TEXT NOT NULL DEFAULT 'stredni',
            title TEXT NOT NULL,
            description TEXT NOT NULL DEFAULT '',
            error_type TEXT NOT NULL DEFAULT '',
            location TEXT NOT NULL DEFAULT '',
            request_id TEXT NOT NULL DEFAULT '',
            occurrences INTEGER NOT NULL DEFAULT 1,
            first_seen_utc TEXT NOT NULL,
            last_seen_utc TEXT NOT NULL,
            gitea_issue_number INTEGER,
            gitea_issue_url TEXT NOT NULL DEFAULT '',
            gitea_sync_status TEXT NOT NULL DEFAULT 'pending',
            paperclip_task_id TEXT NOT NULL DEFAULT '',
            fix_commit_url TEXT NOT NULL DEFAULT '',
            retest_result TEXT NOT NULL DEFAULT '',
            resolved_at_utc TEXT NOT NULL DEFAULT '',
            resolved_by TEXT NOT NULL DEFAULT ''
        )
        """
    )
    con.execute(
        """
        CREATE INDEX IF NOT EXISTS idx_chybnik_issues_fp_status
        ON chybnik_issues (fingerprint, status)
        """
    )
    con.execute(
        """
        CREATE TABLE IF NOT EXISTS chybnik_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            issue_id INTEGER NOT NULL,
            source_kind TEXT NOT NULL,
            created_utc TEXT NOT NULL,
            reporter_label TEXT NOT NULL DEFAULT '',
            url TEXT NOT NULL DEFAULT '',
            selector TEXT NOT NULL DEFAULT '',
            request_id TEXT NOT NULL DEFAULT '',
            message TEXT NOT NULL DEFAULT '',
            stack_trace TEXT NOT NULL DEFAULT '',
            console_json TEXT NOT NULL DEFAULT '[]',
            network_json TEXT NOT NULL DEFAULT '[]',
            app_state_json TEXT NOT NULL DEFAULT '{}',
            FOREIGN KEY (issue_id) REFERENCES chybnik_issues (id)
        )
        """
    )
    con.execute(
        """
        CREATE TABLE IF NOT EXISTS chybnik_attachments (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            event_id INTEGER NOT NULL,
            mime_type TEXT NOT NULL,
            size_bytes INTEGER NOT NULL,
            sha256 TEXT NOT NULL,
            content BLOB NOT NULL,
            created_utc TEXT NOT NULL,
            FOREIGN KEY (event_id) REFERENCES chybnik_events (id)
        )
        """
    )
    con.commit()


def _gitea_request(
    cfg: ChybnikConfig,
    method: str,
    rel_path: str,
    payload: dict[str, Any] | None = None,
    timeout: float = 20.0,
) -> dict[str, Any]:
    if not (cfg.gitea_api_url and cfg.gitea_owner and cfg.gitea_repo):
        raise RuntimeError("Gitea není nakonfigurována.")
    secret = cfg.read_gitea_secret()
    if not secret:
        raise RuntimeError("Chybí Gitea přístupový údaj v chráněném úložišti.")

    target = f"{cfg.gitea_api_url}{rel_path}"
    headers = {
        "Accept": "application/json",
        "Content-Type": "application/json",
    }
    if cfg.gitea_user:
        raw_basic = base64.b64encode(f"{cfg.gitea_user}:{secret}".encode("utf-8")).decode("ascii")
        headers["Authorization"] = f"Basic {raw_basic}"
    else:
        headers["Authorization"] = f"token {secret}"

    body = json.dumps(payload, ensure_ascii=False).encode("utf-8") if payload is not None else None
    ctx = None
    if target.startswith("https://") and cfg.gitea_ca_file:
        ctx = ssl.create_default_context(cafile=cfg.gitea_ca_file)
    req = Request(target, data=body, headers=headers, method=method)
    with urlopen(req, timeout=timeout, context=ctx) as resp:
        raw = resp.read().decode("utf-8", errors="replace")
        return json.loads(raw) if raw.strip() else {}


def _format_gitea_body(
    *,
    issue_id: int,
    fingerprint: str,
    app: str,
    release_tag: str,
    severity: str,
    source_kind: str,
    reporter_label: str,
    description: str,
    url: str,
    selector: str,
    request_id: str,
    message: str,
    stack_trace: str,
    console_entries: list[dict[str, str]],
    network_entries: list[dict[str, Any]],
    has_screenshot: bool,
) -> str:
    lines = [
        f"## Hlášení chyby #{issue_id} (`{fingerprint}`)",
        "",
        f"- **Aplikace:** `{app}` · **Verze:** `{release_tag}`",
        f"- **Závažnost:** `{severity}` · **Zdroj:** `{source_kind}`",
        f"- **Nahlásil:** {reporter_label or 'systém'}",
        f"- **URL:** `{url or '-'}`",
        f"- **Request ID:** `{request_id or '-'}`",
    ]
    if selector:
        lines.append(f"- **Vybraný prvek:** `{selector}`")
    if has_screenshot:
        lines.append("- **Snímek obrazovky:** přiložen bezpečně v portálu `/chyby`")
    if description:
        lines += ["", "### Popis", description]
    if message:
        lines += ["", "### Zpráva výjimky", "```text", message, "```"]
    if stack_trace:
        lines += ["", "### Zásobník volání", "```text", stack_trace, "```"]
    if console_entries:
        lines += ["", "### Očištěná konzole"]
        for item in console_entries[-10:]:
            lines.append(f"- `[{item['level']}]` {item['message']}")
    if network_entries:
        lines += ["", "### Neúspěšné síťové požadavky"]
        for item in network_entries[-10:]:
            lines.append(f"- `{item['method']} {item['url']}` -> `HTTP {item['status']}` ({item['duration_ms']} ms)")
    return "\n".join(lines)


def _sync_to_gitea(
    cfg: ChybnikConfig,
    *,
    is_new_issue: bool,
    existing_gitea_num: int | None,
    issue_id: int,
    fingerprint: str,
    title: str,
    body_md: str,
    occurrences: int,
    requester: Callable[..., dict[str, Any]] | None = None,
) -> tuple[str, int | None, str, str]:
    call = requester or (lambda method, path, payload=None: _gitea_request(cfg, method, path, payload))
    repo_prefix = f"/repos/{cfg.gitea_owner}/{cfg.gitea_repo}"
    try:
        if is_new_issue or not existing_gitea_num:
            res = call("POST", f"{repo_prefix}/issues", {
                "title": f"[{fingerprint}] {title}"[:240],
                "body": body_md,
            })
            num = int(res["number"])
            url = str(res.get("html_url") or "")
            return "synced", num, url, "created"
        comment_body = (
            f"### Opakovaný výskyt chyby #{issue_id} (celkem `{occurrences}×`, otisk `{fingerprint}`)\n\n"
            + body_md
        )
        call("POST", f"{repo_prefix}/issues/{existing_gitea_num}/comments", {"body": comment_body})
        return "synced", existing_gitea_num, "", "commented"
    except (HTTPError, URLError, TimeoutError, ValueError, RuntimeError, OSError):
        return "pending", existing_gitea_num, "", "failed"


def _dispatch_to_paperclip(
    cfg: ChybnikConfig,
    payload: dict[str, Any],
    dispatcher: Callable[[dict[str, Any]], str | None] | None = None,
) -> str:
    if dispatcher is not None:
        try:
            task_id = dispatcher(payload)
            return str(task_id or "").strip()[:120]
        except Exception:
            return ""
    if not cfg.paperclip_dispatch_cmd:
        return ""
    try:
        out = subprocess.check_output(
            [cfg.paperclip_dispatch_cmd],
            input=json.dumps(payload, ensure_ascii=False),
            text=True,
            timeout=10,
        ).strip()
        if out.startswith("{"):
            parsed = json.loads(out)
            return str(parsed.get("id") or parsed.get("task_id") or "").strip()[:120]
        return out[:120]
    except Exception:
        return ""


def _forward_sentry_optional(cfg: ChybnikConfig, summary: dict[str, Any]) -> None:
    """Volitelně odešle očištěnou událost do kompatibilního Sentry/GlitchTip DSN (nikdy nesmí shodit volajícího)."""
    dsn = cfg.sentry_dsn
    if not dsn:
        return
    try:
        u = urlsplit(dsn)
        if u.scheme not in ("http", "https") or not u.hostname or not u.username:
            return
        host_ip = u.hostname
        if ipaddress.ip_address(host_ip) and False:  # no-op check
            pass
        project_id = u.path.strip("/").split("/")[-1]
        if not project_id.isdigit():
            return
        store_url = f"{u.scheme}://{u.hostname}" + (f":{u.port}" if u.port else "") + f"/api/{project_id}/store/"
        event = {
            "event_id": hashlib.sha256(f"{summary['issue_id']}:{summary['last_seen_utc']}".encode()).hexdigest()[:32],
            "platform": "python",
            "level": "error",
            "release": summary["release_tag"],
            "message": summary["title"],
            "fingerprint": [summary["fingerprint"]],
            "tags": {"app": summary["app"], "severity": summary["severity"]},
        }
        req = Request(
            store_url,
            data=json.dumps(event, ensure_ascii=False).encode("utf-8"),
            headers={
                "Content-Type": "application/json",
                "X-Sentry-Auth": f"Sentry sentry_version=7, sentry_key={u.username}",
            },
            method="POST",
        )
        urlopen(req, timeout=3).close()
    except Exception:
        return


def record_report(
    con: sqlite3.Connection,
    payload: dict[str, Any],
    *,
    source_kind: str = "manual",
    reporter_label: str = "",
    request_id: str = "",
    cfg: ChybnikConfig | None = None,
    gitea_requester: Callable[..., dict[str, Any]] | None = None,
    paperclip_dispatcher: Callable[[dict[str, Any]], str | None] | None = None,
    async_paperclip: bool = False,
) -> dict[str, Any]:
    """Ověří, očistí, seskupí podle otisku a uloží hlášení chyby do SQLite, Gitea Issues a volitelně Paperclipu."""
    if not isinstance(payload, dict):
        raise ValueError("Neplatné tělo hlášení chyby.")

    cfg = cfg or ChybnikConfig.from_env()
    title = scrub_text(payload.get("title") or "", max_len=MAX_TITLE_CHARS)
    if len(title) < 3:
        raise ValueError("Název chyby musí obsahovat alespoň 3 znaky.")

    severity = str(payload.get("severity") or "stredni").strip().lower()
    if severity not in VALID_SEVERITIES:
        raise ValueError("Neplatná závažnost chyby (povoleno: nizka, stredni, vysoka, kriticka).")

    app = re.sub(r"[^a-zA-Z0-9._-]", "", str(payload.get("app") or "portal").strip())[:40] or "portal"
    release_tag = scrub_text(payload.get("release") or cfg.release, max_len=40) or cfg.release
    description = scrub_text(payload.get("description") or "", max_len=MAX_DESC_CHARS)
    error_type = scrub_text(payload.get("error_type") or source_kind, max_len=80)
    url = scrub_url(payload.get("url") or "")
    selector = scrub_text(payload.get("selector") or "", max_len=MAX_SELECTOR_CHARS)
    message = scrub_text(payload.get("message") or title, max_len=MAX_MESSAGE_CHARS)
    stack_trace = scrub_text(payload.get("stack_trace") or payload.get("stack") or "", max_len=MAX_STACK_CHARS)

    include_flags = payload.get("include") if isinstance(payload.get("include"), dict) else {}
    use_console = include_flags.get("console", True) is not False
    use_network = include_flags.get("network", True) is not False
    use_selector = include_flags.get("selector", True) is not False
    use_screenshot = include_flags.get("screenshot", True) is not False

    if not use_selector:
        selector = ""
    console_entries = scrub_console_entries(payload.get("console")) if use_console else []
    network_entries = scrub_network_entries(payload.get("network")) if use_network else []
    raw_state = payload.get("app_state") if isinstance(payload.get("app_state"), dict) else {}
    safe_state = {
        scrub_text(k, max_len=40): scrub_text(v, max_len=160)
        for k, v in list(raw_state.items())[:12]
    }

    shot_mime, shot_bytes, shot_sha = (None, None, None)
    if use_screenshot:
        shot_mime, shot_bytes, shot_sha = validate_screenshot_data_url(payload.get("screenshot"))

    source_group = "auto" if source_kind.startswith("auto_") else "manual"
    fp = compute_fingerprint(
        app=app,
        source_group=source_group,
        error_type=error_type,
        location=url,
        message=message,
    )

    now_utc = utc_now_iso()
    clean_reporter = scrub_text(reporter_label, max_len=120)
    clean_req_id = scrub_text(request_id, max_len=64)

    existing = con.execute(
        """
        SELECT id, occurrences, gitea_issue_number, gitea_issue_url, gitea_sync_status, paperclip_task_id
        FROM chybnik_issues
        WHERE fingerprint = ? AND status = 'open'
        ORDER BY id DESC
        LIMIT 1
        """,
        (fp,),
    ).fetchone()

    is_new_issue = existing is None
    if existing is None:
        cur = con.execute(
            """
            INSERT INTO chybnik_issues (
                fingerprint, status, source_group, app, release_tag, severity,
                title, description, error_type, location, request_id,
                occurrences, first_seen_utc, last_seen_utc, gitea_sync_status
            ) VALUES (?, 'open', ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?, 'pending')
            """,
            (fp, source_group, app, release_tag, severity, title, description, error_type, url, clean_req_id, now_utc, now_utc),
        )
        issue_id = int(cur.lastrowid)
        occurrences = 1
        existing_gitea_num = None
        existing_gitea_url = ""
        paperclip_task_id = ""
    else:
        issue_id = int(existing[0])
        occurrences = int(existing[1]) + 1
        existing_gitea_num = existing[2]
        existing_gitea_url = str(existing[3] or "")
        paperclip_task_id = str(existing[5] or "")
        con.execute(
            """
            UPDATE chybnik_issues
            SET occurrences = ?, last_seen_utc = ?, request_id = CASE WHEN ? <> '' THEN ? ELSE request_id END
            WHERE id = ?
            """,
            (occurrences, now_utc, clean_req_id, clean_req_id, issue_id),
        )

    ev_cur = con.execute(
        """
        INSERT INTO chybnik_events (
            issue_id, source_kind, created_utc, reporter_label, url, selector,
            request_id, message, stack_trace, console_json, network_json, app_state_json
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            issue_id,
            source_kind[:32],
            now_utc,
            clean_reporter,
            url,
            selector,
            clean_req_id,
            message,
            stack_trace,
            json.dumps(console_entries, ensure_ascii=False),
            json.dumps(network_entries, ensure_ascii=False),
            json.dumps(safe_state, ensure_ascii=False),
        ),
    )
    event_id = int(ev_cur.lastrowid)

    attachment_id = None
    if shot_bytes is not None and shot_mime is not None and shot_sha is not None:
        att_cur = con.execute(
            """
            INSERT INTO chybnik_attachments (event_id, mime_type, size_bytes, sha256, content, created_utc)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (event_id, shot_mime, len(shot_bytes), shot_sha, sqlite3.Binary(shot_bytes), now_utc),
        )
        attachment_id = int(att_cur.lastrowid)

    con.commit()

    body_md = _format_gitea_body(
        issue_id=issue_id,
        fingerprint=fp,
        app=app,
        release_tag=release_tag,
        severity=severity,
        source_kind=source_kind,
        reporter_label=clean_reporter,
        description=description,
        url=url,
        selector=selector,
        request_id=clean_req_id,
        message=message,
        stack_trace=stack_trace,
        console_entries=console_entries,
        network_entries=network_entries,
        has_screenshot=attachment_id is not None,
    )
    sync_status, gitea_num, gitea_url, gitea_action = _sync_to_gitea(
        cfg,
        is_new_issue=is_new_issue,
        existing_gitea_num=existing_gitea_num,
        issue_id=issue_id,
        fingerprint=fp,
        title=title,
        body_md=body_md,
        occurrences=occurrences,
        requester=gitea_requester,
    )
    final_gitea_url = gitea_url or existing_gitea_url
    con.execute(
        """
        UPDATE chybnik_issues
        SET gitea_sync_status = ?, gitea_issue_number = ?, gitea_issue_url = ?
        WHERE id = ?
        """,
        (sync_status, gitea_num, final_gitea_url, issue_id),
    )
    con.commit()

    if is_new_issue and (paperclip_dispatcher is not None or cfg.paperclip_dispatch_cmd):
        pc_payload = {
            "issue_id": issue_id,
            "fingerprint": fp,
            "title": title,
            "severity": severity,
            "app": app,
            "release_tag": release_tag,
            "gitea_issue_number": gitea_num,
            "gitea_issue_url": final_gitea_url,
            "company_id": cfg.paperclip_company_id,
            "agent_id": cfg.paperclip_agent_id,
        }
        if async_paperclip and paperclip_dispatcher is None:
            threading.Thread(
                target=_dispatch_to_paperclip,
                args=(cfg, pc_payload, None),
                daemon=True,
            ).start()
        else:
            paperclip_task_id = _dispatch_to_paperclip(cfg, pc_payload, dispatcher=paperclip_dispatcher)
            if paperclip_task_id:
                con.execute("UPDATE chybnik_issues SET paperclip_task_id = ? WHERE id = ?", (paperclip_task_id, issue_id))
                con.commit()

    summary = {
        "ok": True,
        "issue_id": issue_id,
        "event_id": event_id,
        "attachment_id": attachment_id,
        "fingerprint": fp,
        "status": "open",
        "deduplicated": not is_new_issue,
        "occurrences": occurrences,
        "gitea_issue_number": gitea_num,
        "gitea_issue_url": final_gitea_url,
        "gitea_sync_status": sync_status,
        "gitea_action": gitea_action,
        "paperclip_task_id": paperclip_task_id,
        "app": app,
        "release_tag": release_tag,
        "severity": severity,
        "title": title,
        "last_seen_utc": now_utc,
    }
    if cfg.sentry_dsn:
        threading.Thread(target=_forward_sentry_optional, args=(cfg, summary), daemon=True).start()
    return summary


def capture_backend_exception(
    con: sqlite3.Connection,
    exc: BaseException,
    *,
    app: str = "portal",
    url: str = "",
    request_id: str = "",
    reporter_label: str = "backend",
    cfg: ChybnikConfig | None = None,
    gitea_requester: Callable[..., dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Zachytí serverovou výjimku se zásobníkem volání a očistou citlivých údajů."""
    exc_type = type(exc).__name__
    msg = scrub_text(f"{exc_type}: {exc}", max_len=MAX_MESSAGE_CHARS)
    tb = "".join(traceback.format_exception(type(exc), exc, exc.__traceback__))
    return record_report(
        con,
        {
            "title": f"Výjimka serveru {exc_type}: {scrub_text(str(exc), max_len=100) or 'neznámá chyba'}",
            "severity": "vysoka",
            "app": app,
            "error_type": exc_type,
            "url": url,
            "message": msg,
            "stack_trace": tb,
        },
        source_kind="auto_backend",
        reporter_label=reporter_label,
        request_id=request_id,
        cfg=cfg,
        gitea_requester=gitea_requester,
        async_paperclip=True,
    )


def resolve_issue(
    con: sqlite3.Connection,
    issue_id: int,
    *,
    fix_commit_url: str,
    retest_result: str,
    resolved_by: str,
    cfg: ChybnikConfig | None = None,
    gitea_requester: Callable[..., dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Uzavře chybu s povinným výsledkem opakovaného testu a volitelným odkazem na opravu / commit."""
    cfg = cfg or ChybnikConfig.from_env()
    clean_retest = scrub_text(retest_result, max_len=500)
    if len(clean_retest) < 3:
        raise ValueError("Výsledek opakovaného testu je povinný.")

    clean_fix = (fix_commit_url or "").strip()
    if clean_fix and not (_SAFE_URL_RE.fullmatch(clean_fix) or _SAFE_SHA_RE.fullmatch(clean_fix)):
        raise ValueError("Odkaz na opravu musí být platné HTTP(S) URL nebo SHA commitu.")

    row = con.execute(
        "SELECT id, fingerprint, status, gitea_issue_number FROM chybnik_issues WHERE id = ?",
        (int(issue_id),),
    ).fetchone()
    if row is None:
        raise LookupError(f"Chyba #{issue_id} nebyla nalezena.")

    now_utc = utc_now_iso()
    clean_by = scrub_text(resolved_by, max_len=120)
    con.execute(
        """
        UPDATE chybnik_issues
        SET status = 'resolved', fix_commit_url = ?, retest_result = ?, resolved_at_utc = ?, resolved_by = ?
        WHERE id = ?
        """,
        (clean_fix, clean_retest, now_utc, clean_by, int(issue_id)),
    )
    con.commit()

    gitea_num = row[3]
    gitea_closed = False
    if gitea_num:
        call = gitea_requester or (lambda method, path, payload=None: _gitea_request(cfg, method, path, payload))
        repo_prefix = f"/repos/{cfg.gitea_owner}/{cfg.gitea_repo}"
        try:
            note = (
                f"### Chyba #{issue_id} označena jako vyřešená (`{row[1]}`)\n\n"
                f"- **Uzavřel:** {clean_by or 'systém'}\n"
                f"- **Oprava / commit:** `{clean_fix or '-'}`\n"
                f"- **Opakovaný test:** {clean_retest}\n"
            )
            call("POST", f"{repo_prefix}/issues/{gitea_num}/comments", {"body": note})
            call("PATCH", f"{repo_prefix}/issues/{gitea_num}", {"state": "closed"})
            gitea_closed = True
        except Exception:
            gitea_closed = False

    return {
        "ok": True,
        "issue_id": int(issue_id),
        "fingerprint": row[1],
        "status": "resolved",
        "fix_commit_url": clean_fix,
        "retest_result": clean_retest,
        "resolved_at_utc": now_utc,
        "gitea_closed": gitea_closed,
    }


def list_issues(con: sqlite3.Connection, *, limit: int = 100) -> list[dict[str, Any]]:
    """Vrátí živý seznam chyb ze SQLite vč. ID posledního přiloženého snímku."""
    rows = con.execute(
        """
        SELECT
            i.id, i.fingerprint, i.status, i.source_group, i.app, i.release_tag,
            i.severity, i.title, i.description, i.error_type, i.location,
            i.request_id, i.occurrences, i.first_seen_utc, i.last_seen_utc,
            i.gitea_issue_number, i.gitea_issue_url, i.gitea_sync_status,
            i.paperclip_task_id, i.fix_commit_url, i.retest_result,
            i.resolved_at_utc, i.resolved_by,
            (
                SELECT a.id FROM chybnik_attachments a
                JOIN chybnik_events e ON e.id = a.event_id
                WHERE e.issue_id = i.id
                ORDER BY a.id DESC LIMIT 1
            ) AS latest_attachment_id
        FROM chybnik_issues i
        ORDER BY CASE WHEN i.status = 'open' THEN 0 ELSE 1 END, i.last_seen_utc DESC, i.id DESC
        LIMIT ?
        """,
        (max(1, min(int(limit), 500)),),
    ).fetchall()
    result = []
    for r in rows:
        result.append({
            "id": r[0],
            "fingerprint": r[1],
            "status": r[2],
            "source_group": r[3],
            "app": r[4],
            "release_tag": r[5],
            "severity": r[6],
            "title": r[7],
            "description": r[8],
            "error_type": r[9],
            "location": r[10],
            "request_id": r[11],
            "occurrences": r[12],
            "first_seen_utc": r[13],
            "last_seen_utc": r[14],
            "gitea_issue_number": r[15],
            "gitea_issue_url": r[16],
            "gitea_sync_status": r[17],
            "paperclip_task_id": r[18],
            "fix_commit_url": r[19],
            "retest_result": r[20],
            "resolved_at_utc": r[21],
            "resolved_by": r[22],
            "latest_attachment_id": r[23],
        })
    return result


def get_attachment(con: sqlite3.Connection, attachment_id: int) -> tuple[str, bytes] | None:
    row = con.execute(
        "SELECT mime_type, content FROM chybnik_attachments WHERE id = ?",
        (int(attachment_id),),
    ).fetchone()
    if row is None:
        return None
    return str(row[0]), bytes(row[1])


def render_chybnik_html(
    con: sqlite3.Connection,
    *,
    prefix: str = "",
    can_resolve: bool = False,
    release_tag: str = "Polarita-5.7",
    flash: str = "",
) -> str:
    """Vykreslí živý přehled nahlášených a automaticky zachycených chyb."""
    p = prefix.rstrip("/")
    issues = list_issues(con, limit=150)
    open_cnt = sum(1 for it in issues if it["status"] == "open")
    resolved_cnt = sum(1 for it in issues if it["status"] == "resolved")
    total_occ = sum(int(it["occurrences"]) for it in issues)

    rows_html = []
    for it in issues:
        st_badge = (
            '<span class="badge b-open">Otevřeno</span>'
            if it["status"] == "open"
            else '<span class="badge b-ok">Vyřešeno</span>'
        )
        gitea_html = "—"
        if it["gitea_issue_number"]:
            if _SAFE_URL_RE.fullmatch(it["gitea_issue_url"] or ""):
                gitea_html = f'<a href="{html.escape(it["gitea_issue_url"], quote=True)}" target="_blank" rel="noopener noreferrer">Gitea #{int(it["gitea_issue_number"])}</a>'
            else:
                gitea_html = f'Gitea #{int(it["gitea_issue_number"])}'
        elif it["gitea_sync_status"] == "pending":
            gitea_html = '<span class="muted">čeká na synchronizaci</span>'

        att_html = ""
        if it["latest_attachment_id"]:
            att_url = f"{p}/api/chyby/priloha/{int(it['latest_attachment_id'])}"
            att_html = f' · <a href="{html.escape(att_url, quote=True)}" target="_blank" rel="noopener noreferrer">Snímek</a>'

        resolve_cell = "—"
        if it["status"] == "resolved":
            fix_raw = it["fix_commit_url"] or ""
            fix_disp = (
                f'<a href="{html.escape(fix_raw, quote=True)}" target="_blank" rel="noopener noreferrer">Oprava</a>'
                if _SAFE_URL_RE.fullmatch(fix_raw)
                else (f'<code>{html.escape(fix_raw)}</code>' if fix_raw else "—")
            )
            resolve_cell = f'{fix_disp}<div class="muted">{html.escape(it["retest_result"] or "")}</div>'
        elif can_resolve:
            resolve_cell = f"""
              <form method="post" action="{html.escape(p, quote=True)}/api/chyby/vyresit" class="resolve-form">
                <input type="hidden" name="issue_id" value="{int(it['id'])}">
                <input name="fix_commit_url" placeholder="URL / SHA opravy" style="width:130px">
                <input name="retest_result" placeholder="Výsledek retestu *" required style="width:150px">
                <button type="submit">Uzavřít</button>
              </form>
            """

        rows_html.append(
            f"<tr>"
            f"<td><strong>#{int(it['id'])}</strong><div class=\"muted\"><code>{html.escape(it['fingerprint'])}</code></div></td>"
            f"<td>{st_badge}<div class=\"muted\">{html.escape(it['severity'])} · {html.escape(it['source_group'])}</div></td>"
            f"<td><strong>{html.escape(it['title'])}</strong><div class=\"muted\">{html.escape(it['app'])} · {html.escape(it['release_tag'])} · <code>{html.escape(it['location'] or '-')}</code>{att_html}</div></td>"
            f"<td><strong>{int(it['occurrences'])}×</strong><div class=\"muted\">{html.escape(it['last_seen_utc'])}</div></td>"
            f"<td>{gitea_html}</td>"
            f"<td>{resolve_cell}</td>"
            f"</tr>"
        )

    table_body = "\n".join(rows_html) if rows_html else '<tr><td colspan="6" class="muted">Zatím nejsou evidovány žádné chyby.</td></tr>'
    flash_html = f'<div class="flash">{html.escape(flash)}</div>' if flash else ""
    back_href = f"{p}/" if p else "/"

    return f"""<!doctype html>
<html lang="cs">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Hlášení chyb · {html.escape(release_tag)}</title>
<style>
  body{{font-family:system-ui,-apple-system,Segoe UI,Roboto,sans-serif;background:#f8fafc;color:#0f172a;margin:0;padding:24px}}
  .wrap{{max-width:1240px;margin:0 auto}}
  .top{{display:flex;justify-content:space-between;align-items:center;gap:12px;flex-wrap:wrap;margin-bottom:18px}}
  .cards{{display:grid;grid-template-columns:repeat(auto-fit,minmax(180px,1fr));gap:12px;margin-bottom:18px}}
  .card{{background:#fff;border:1px solid #e2e8f0;border-radius:10px;padding:14px 16px}}
  .num{{font-size:24px;font-weight:700}}
  .muted{{font-size:12px;color:#64748b;margin-top:2px}}
  .btn{{display:inline-block;padding:8px 14px;border-radius:8px;border:1px solid #cbd5e1;background:#fff;color:#0f172a;text-decoration:none;font-weight:600;cursor:pointer}}
  .btn-p{{background:#1d4ed8;border-color:#1d4ed8;color:#fff}}
  table{{width:100%;border-collapse:collapse;background:#fff;border:1px solid #e2e8f0;border-radius:10px;overflow:hidden}}
  th,td{{padding:10px 12px;border-bottom:1px solid #e2e8f0;text-align:left;vertical-align:top;font-size:13px}}
  th{{background:#f1f5f9;font-size:12px;text-transform:uppercase;letter-spacing:.03em;color:#475569}}
  .badge{{display:inline-block;padding:2px 8px;border-radius:999px;font-size:11px;font-weight:700}}
  .b-open{{background:#fee2e2;color:#991b1b}}
  .b-ok{{background:#dcfce7;color:#166534}}
  .flash{{background:#eff6ff;border:1px solid #bfdbfe;color:#1e3a8a;padding:10px 14px;border-radius:8px;margin-bottom:14px}}
  .resolve-form{{display:flex;gap:4px;flex-wrap:wrap}}
  .resolve-form input{{font-size:12px;padding:4px 6px;border:1px solid #cbd5e1;border-radius:4px}}
  .resolve-form button{{font-size:12px;padding:4px 8px;border:0;border-radius:4px;background:#0f766e;color:#fff;cursor:pointer}}
</style>
</head>
<body>
<div class="wrap">
  <div class="top">
    <div>
      <h1 style="margin:0;font-size:22px">Hlášení chyb a výjimek</h1>
      <div class="muted">Jednotný self-hosted přehled · Gitea Issues + Paperclip · {html.escape(release_tag)}</div>
    </div>
    <div style="display:flex;gap:8px;flex-wrap:wrap">
      <button type="button" id="chybnik-open-btn" class="btn btn-p">Nahlásit chybu</button>
      <a class="btn" href="{html.escape(back_href, quote=True)}">Zpět na portál</a>
    </div>
  </div>
  {flash_html}
  <div class="cards">
    <div class="card"><div class="num">{open_cnt}</div><div class="muted">Otevřené chyby</div></div>
    <div class="card"><div class="num">{resolved_cnt}</div><div class="muted">Vyřešené chyby</div></div>
    <div class="card"><div class="num">{total_occ}</div><div class="muted">Celkem zachycených výskytů</div></div>
  </div>
  <table>
    <thead>
      <tr><th>ID / Otisk</th><th>Stav / Závažnost</th><th>Název a kontext</th><th>Výskyty</th><th>Gitea</th><th>Oprava / Retest</th></tr>
    </thead>
    <tbody>
      {table_body}
    </tbody>
  </table>
</div>
<script src="{html.escape(p, quote=True)}/chybnik-widget.js" data-api-base="{html.escape(p, quote=True)}/api/chyby" data-app="chybnik" data-release="{html.escape(release_tag, quote=True)}" defer></script>
</body>
</html>"""
