#!/usr/bin/env python3
"""M-23 · Samo-dokumentující E2E testy a živá příručka (Balíček S6 / Blok 18, Polarita-4.7).

Čistý Python 3.10+ stdlib bez externích závislostí.

Obsahuje dvě deterministické složky dle `balicky/S6-ziva-prirucka-e2e/`:
1. `ManualBuilderS6`:
   - Čte výhradně manifesty JSON a snímky obrazovky (PNG/SVG) z běhu Playwright
     nad 6 pokrytými procesy (`01-karta-spisu` až `06-podatelna-isds-czebox`).
   - Vynucuje tvrdé bezpečnostní brány před publikací (`scan_manifests_for_pii_and_secrets`,
     `validate_e2e_boundaries`): zákaz produkčních URL mimo `POLARITA_E2E_BASE_URL`,
     zákaz produkční ISDS schránky `w9bbdva` / `ws1.mojedatovaschranka.cz` (jen `czebox.cz`),
     sken PII (rodná čísla, e-maily mimo `@example.test`, telefony mimo syntetické řady)
     a tajemství — při nálezu publikaci ZASTAVÍ a založí incident pro `Decisions`.
   - `publish_live_manual`: generuje Markdown + platný PDF v1.4 (s commit SHA, datem
     a kapitolami) POUZE při 100 % úspěšném běhu na `main`; při neúspěšném testu nebo
     běhu PR (`event_name == "pull_request"`) NIKDY nepřepíše poslední platnou verzi.
2. `ThirtyMinUiLoopOrchestrator`:
   - Řízená 30minutová vývojová smyčka `Worker / Judge` nad `metadata-schema-kernel`:
     třídění (`3705`), `Worker` (`3701` v odděleném klonu `wt-worker` se snímky `před -> po`),
     `Judge` (`3704` + `AigisCode` v odděleném klonu `wt-judge` na modelu jiného výrobce).
   - Tvrdě odmítá a zahazuje změny při zásahu do zakázaných cest (`cad-urs-engine`,
     `db_hr_lide`, `Hard-Stop`, `Clean Room`, autorizace/tajemství), oslabení/přeskočení
     E2E asercí, překročení 30 minut, překročení 2 samo-oprav nebo rozchodu s `main`.
   - Čistý průchod založí položku do `Decisions` (`mutation_confirm=True`, `status="pending"`).
"""

import argparse
from dataclasses import dataclass, field
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import posixpath
import re
import shutil
import struct
import sys
import tempfile
import unicodedata
from typing import Any, Mapping, Sequence
from urllib.parse import urlsplit
import uuid
import zlib

VERSION = "3.35"
RELEASE_TAG = "Polarita-4.7"
DEFAULT_VAULT_DIR = Path("/srv/polarita/vault/07-IT-a-Architektura")

DEFAULT_TIMEBOX_MINUTES = 30.0
MAX_SELF_REPAIRS = 2

FORBIDDEN_ISDS_BOX = "w9bbdva"
FORBIDDEN_ISDS_ENDPOINT = "ws1.mojedatovaschranka.cz"
ALLOWED_ISDS_ENDPOINT = "czebox.cz"

AGENT_TRIAGE = "3705"
AGENT_WORKER = "3701"
AGENT_JUDGE = "3704"
APPROVER_HUMAN = "1001"

COVERED_PROCESSES: tuple[tuple[str, str], ...] = (
    ("01-karta-spisu", "360° Karta spisu — otevření spisu a práce s tlačítkem „Pracuj“"),
    ("02-portal-spolupracovniku", "Portál spolupracovníků (portal-spolupracovniku) — zakázka SUB"),
    ("03-elektro-wms", "Výdej materiálu z Elektro WMS (MAIN-101)"),
    ("04-stavebni-denik", "Zápis a podpis v Elektronickém stavebním deníku"),
    ("05-decisions-mutation-confirm", "Schválení mutation_confirm ve frontě Decisions"),
    ("06-podatelna-isds-czebox", "Podání datové zprávy ISDS v Podatelně (czebox.cz)"),
)
COVERED_PROCESS_IDS: tuple[str, ...] = tuple(pid for pid, _ in COVERED_PROCESSES)
COVERED_PROCESS_TITLES: dict[str, str] = dict(COVERED_PROCESSES)

# --- Bezpečnostní vzory PII, tajemství a hranic E2E ------------------------------------------

_RC_MONTH_PATTERN = r"(?:0[1-9]|1[0-2]|2[1-9]|3[0-2]|5[1-9]|6[0-2]|7[1-9]|8[0-2])"
_RC_SLASH_RE = re.compile(
    rf"(?<![A-Za-z0-9/])(\d{{2}}{_RC_MONTH_PATTERN}(?:0[1-9]|[12]\d|3[01]))/(\d{{3,4}})(?![A-Za-z0-9/])"
)
_RC_COMPACT_RE = re.compile(
    rf"(?<![A-Za-z0-9-])(\d{{2}}{_RC_MONTH_PATTERN}(?:0[1-9]|[12]\d|3[01])\d{{4}})(?![A-Za-z0-9-])"
)
_EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+-]+@([A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+)\b")
_PHONE_RE = re.compile(
    r"(?<!\d)(?:\+420[\s-]?\d{3}[\s-]?\d{3}[\s-]?\d{3}|\b[2-9]\d{2}[\s-]\d{3}[\s-]\d{3}\b|\b(?:60[1-8]|7[02379]\d)\d{6}\b)(?!\d)"
)

_SECRET_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("PRIVATE_KEY", re.compile(r"-----BEGIN " + r"(?:RSA |EC |OPENSSH )?PRIVATE KEY-----")),
    ("ANTHROPIC_KEY", re.compile(r"(?<![A-Za-z0-9_-])" + "sk-" + "ant-" + r"[A-Za-z0-9_-]{20,}")),
    ("OPENAI_KEY", re.compile(r"(?<![A-Za-z0-9_-])" + "sk" + r"-[A-Za-z0-9]{20,}")),
    ("AWS_ACCESS_KEY", re.compile(r"(?<![A-Za-z0-9_])" + "AK" + "IA" + r"[0-9A-Z]{16}(?![A-Za-z0-9])")),
    ("JWT_TOKEN", re.compile(r"(?<![A-Za-z0-9_-])" + "eyJ" + r"[A-Za-z0-9_-]{10,}\." + "eyJ" + r"[A-Za-z0-9_-]{10,}(?:\.[A-Za-z0-9_-]{10,})?")),
    ("GITHUB_TOKEN", re.compile(r"(?<![A-Za-z0-9_-])" + "ghp" + r"_[A-Za-z0-9]{20,}")),
    ("GITLAB_TOKEN", re.compile(r"(?<![A-Za-z0-9_-])" + "glpat" + r"-[A-Za-z0-9_-]{16,}")),
    ("GOOGLE_KEY", re.compile(r"(?<![A-Za-z0-9_-])" + "A" + "Iza" + r"[0-9A-Za-z_-]{20,}")),
    ("OPENBAO_TOKEN", re.compile(r"(?<![A-Za-z0-9_-])" + "hvs" + r"\.[A-Za-z0-9_-]{16,}")),
    ("BEARER_TOKEN", re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._-]{20,}")),
    (
        "LITERAL_CREDENTIAL",
        re.compile(
            r"(?i)\b(?:password|heslo|api_key|client_secret|private_token)\s*[:=]\s*['\"](?!\$\{)[^'\"]{6,}['\"]"
        ),
    ),
)

_PROD_URL_RE = re.compile(
    r"https?://(?:[a-z0-9-]+\.)*(?:polarita\.cz|mojedatovaschranka\.cz)\b",
    re.IGNORECASE,
)
_HTTP_URL_RE = re.compile(r"https?://[^\s'\"`<>)]+", re.IGNORECASE)

_ALLOWED_LOOP_SUBPATHS: tuple[re.Pattern[str], ...] = (
    re.compile(r"^[a-z0-9][a-z0-9_-]*/ui/forms/.+$"),
    re.compile(r"^[a-z0-9][a-z0-9_-]*/ui/lists/.+$"),
    re.compile(r"^[a-z0-9][a-z0-9_-]*/ui/i18n/cs/.+$"),
    re.compile(r"^[a-z0-9][a-z0-9_-]*/print/internal/.+$"),
    re.compile(r"^e2e/[a-z0-9][a-z0-9_-]*\.spec\.ts$"),
)

_FORBIDDEN_PATH_TOKENS: tuple[str, ...] = (
    "cad-urs-engine",
    "cad_urs_engine",
    "db_hr_lide",
    "db_gdpr_zkousky",
    "hard-stop",
    "hard_stop",
    "clean-room",
    "clean_room",
    "clean room",
    "schemata/",
    "migrations/",
    "openbao",
    "keycloak",
    "pyhanko",
    "jsignpdf",
    "autorizace",
    "auth/",
    "rbac",
    "acl",
    "secrets/",
    "comm-gateway",
    "isds-podatelna-bridge",
    "finance-uol-marze-engine",
    "cz-sk-registry-kernel",
    "dtm-cr",
    "vendor/",
    "eval-suite",
    "aigis",
    ".gitea/workflows",
    "krok.ts",
    "fronta-30min-smycka.md",
)

_FORBIDDEN_KEYWORDS_RE = re.compile(
    r"(?i)(?:cad-urs-engine|db_hr_lide|db_gdpr_zkousky|hard-stop|clean\s*room|"
    r"openbao|keycloak|pyhanko|jsignpdf|comm-gateway|isds-podatelna-bridge|"
    r"finance-uol-marze-engine|cz-sk-registry-kernel)"
)

_WEAKENED_ASSERTION_REMOVE_RE = re.compile(r"(?:\bexpect\s*\(|\bassert\w*\s*\(|\bkrok\s*\()")
_SKIP_ASSERTION_ADD_RE = re.compile(
    r"(?:\b(?:test|describe|it|suite)\.skip\b|\.fixme\b|\btest\.only\b|@unittest\.skip|skipIf)"
)


def _utc_iso(dt: datetime | None = None) -> str:
    now = dt or datetime.now(timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    return now.astimezone(timezone.utc).isoformat()


def _atomic_write_bytes(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    fd = os.open(tmp_path, os.O_CREAT | os.O_WRONLY | os.O_TRUNC, 0o644)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, path)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise


def _atomic_write_text(path: Path, text: str) -> None:
    _atomic_write_bytes(path, text.encode("utf-8"))


def _atomic_write_json(path: Path, payload: Mapping[str, Any]) -> None:
    raw = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
    _atomic_write_text(path, raw)


def _append_jsonl(path: Path, entry: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    line = json.dumps(entry, ensure_ascii=False) + "\n"
    with path.open("a", encoding="utf-8") as handle:
        handle.write(line)
        handle.flush()


def create_synthetic_png_bytes(width: int = 32, height: int = 20, rgb: tuple[int, int, int] = (24, 90, 157)) -> bytes:
    """Vytvoří minimální platný PNG obrázek v čistém Pythonu (stdlib zlib/struct)."""
    if width <= 0 or height <= 0:
        raise ValueError("Rozměry PNG musí být kladné.")
    r, g, b = rgb
    row = b"\x00" + bytes([r, g, b]) * width
    raw_scanlines = row * height
    compressed = zlib.compress(raw_scanlines, level=6)

    def _chunk(tag: bytes, payload: bytes) -> bytes:
        crc = zlib.crc32(tag + payload) & 0xFFFFFFFF
        return struct.pack(">I", len(payload)) + tag + payload + struct.pack(">I", crc)

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    return b"\x89PNG\r\n\x1a\n" + _chunk(b"IHDR", ihdr) + _chunk(b"IDAT", compressed) + _chunk(b"IEND", b"")


def create_synthetic_svg_bytes(title: str, subtitle: str = "TESTOVACÍ PROSTŘEDÍ · 0 PII") -> bytes:
    """Vytvoří platný syntetický SVG snímek bez osobních údajů."""
    esc = lambda s: (
        str(s)
        .replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace('"', "&quot;")
    )
    svg = (
        '<svg xmlns="http://www.w3.org/2000/svg" width="800" height="450" viewBox="0 0 800 450">\n'
        '  <rect width="800" height="450" fill="#f8fafc"/>\n'
        '  <rect x="0" y="0" width="800" height="48" fill="#0f172a"/>\n'
        f'  <text x="24" y="30" fill="#f8fafc" font-family="sans-serif" font-size="16">{esc(subtitle)}</text>\n'
        f'  <text x="24" y="110" fill="#0f172a" font-family="sans-serif" font-size="22">{esc(title)}</text>\n'
        '  <text x="24" y="150" fill="#334155" font-family="sans-serif" font-size="14">Polarita-4.7 · S6 E2E</text>\n'
        "</svg>\n"
    )
    return svg.encode("utf-8")


# --- Sken PII, tajemství a hranic E2E --------------------------------------------------------

def _is_synthetic_phone(raw_phone: str) -> bool:
    digits = re.sub(r"\D", "", raw_phone)
    # Syntetické testovací řady: +420 000 000 XXX, +420 999 000 XXX nebo 000 000 XXX
    return (
        digits.startswith("420000000")
        or digits.startswith("420999000")
        or digits.startswith("000000")
        or digits.startswith("999000")
    )


def _is_valid_compact_rc(digits: str) -> bool:
    if len(digits) != 10 or not digits.isdigit():
        return False
    return int(digits) % 11 == 0


def scan_text_for_pii_and_secrets(text: str, source_label: str = "input") -> list[dict[str, str]]:
    """Prohledá text na PII (rodná čísla, e-maily mimo @example.test, nesyntetické telefony) a tajemství."""
    findings: list[dict[str, str]] = []

    for match in _RC_SLASH_RE.finditer(text):
        findings.append({
            "code": "PII_RODNECISLO",
            "severity": "HIGH",
            "source": source_label,
            "detail": f"Nalezeno rodné číslo se lomítkem ({match.group(0)[:4]}***).",
        })

    for match in _RC_COMPACT_RE.finditer(text):
        if _is_valid_compact_rc(match.group(1)):
            findings.append({
                "code": "PII_RODNECISLO",
                "severity": "HIGH",
                "source": source_label,
                "detail": f"Nalezeno 10místné rodné číslo ({match.group(1)[:4]}***).",
            })

    for match in _EMAIL_RE.finditer(text):
        domain = match.group(1).lower()
        if domain != "example.test" and not domain.endswith(".example.test"):
            findings.append({
                "code": "PII_EMAIL",
                "severity": "HIGH",
                "source": source_label,
                "detail": f"E-mail mimo povolenou syntetickou doménu @example.test (doména: {domain}).",
            })

    for match in _PHONE_RE.finditer(text):
        raw_phone = match.group(0)
        if not _is_synthetic_phone(raw_phone):
            findings.append({
                "code": "PII_PHONE",
                "severity": "HIGH",
                "source": source_label,
                "detail": "Telefonní číslo mimo povolenou syntetickou řadu (+420 000 000 XXX).",
            })

    for rule_code, pattern in _SECRET_PATTERNS:
        if pattern.search(text):
            findings.append({
                "code": f"SECRET_{rule_code}",
                "severity": "HIGH",
                "source": source_label,
                "detail": f"Podezření na únik tajemství ({rule_code}).",
            })

    if FORBIDDEN_ISDS_BOX in text.lower():
        findings.append({
            "code": "FORBIDDEN_PROD_ISDS_BOX",
            "severity": "HIGH",
            "source": source_label,
            "detail": f"Nalezena zakázaná produkční datová schránka {FORBIDDEN_ISDS_BOX}.",
        })

    if FORBIDDEN_ISDS_ENDPOINT in text.lower():
        findings.append({
            "code": "FORBIDDEN_PROD_ISDS_ENDPOINT",
            "severity": "HIGH",
            "source": source_label,
            "detail": f"Nalezen zakázaný produkční ISDS endpoint {FORBIDDEN_ISDS_ENDPOINT}.",
        })

    return findings


def _extract_screenshot_text(screenshot_path: Path) -> str:
    """Extrahuje čitelný text z SVG nebo textových/ASCII metadat PNG (tEXt/iTXt/zTXt)."""
    raw = screenshot_path.read_bytes()
    suffix = screenshot_path.suffix.lower()
    if suffix == ".svg":
        return raw.decode("utf-8", errors="replace")
    if suffix == ".png":
        if not raw.startswith(b"\x89PNG\r\n\x1a\n"):
            return raw.decode("utf-8", errors="replace")
        chunks_text: list[str] = []
        pos = 8
        while pos + 12 <= len(raw):
            length = int.from_bytes(raw[pos : pos + 4], "big")
            ctype = raw[pos + 4 : pos + 8]
            data_start = pos + 8
            data_end = data_start + length
            if data_end + 4 > len(raw):
                break
            payload = raw[data_start:data_end]
            if ctype in (b"tEXt", b"iTXt"):
                chunks_text.append(payload.decode("utf-8", errors="replace"))
            elif ctype == b"zTXt":
                sep = payload.find(b"\x00")
                if sep != -1 and sep + 2 <= len(payload):
                    key = payload[:sep].decode("utf-8", errors="replace")
                    try:
                        val = zlib.decompress(payload[sep + 2 :]).decode("utf-8", errors="replace")
                    except zlib.error:
                        val = ""
                    chunks_text.append(f"{key}:{val}")
            pos = data_end + 4
        return "\n".join(chunks_text)
    return ""


def _is_allowed_test_url(url: str) -> bool:
    raw = str(url or "").strip()
    if not raw:
        return False
    try:
        parsed = urlsplit(raw)
    except ValueError:
        return False
    if parsed.scheme.lower() not in {"http", "https"}:
        return False
    if parsed.username is not None or parsed.password is not None or "@" in parsed.netloc:
        return False
    host = (parsed.hostname or "").strip().lower()
    if not host:
        return False
    if _PROD_URL_RE.search(f"{parsed.scheme}://{host}"):
        return False
    if host in {"localhost", "127.0.0.1", "::1", "czebox.cz"}:
        return True
    if host.endswith(".czebox.cz") or host == "example.test" or host.endswith(".example.test"):
        return True
    if host.endswith(".test.polarita.local"):
        return True
    return False


def validate_e2e_boundaries(
    *,
    base_url: str | None = None,
    e2e_specs: Mapping[str, str] | None = None,
    manifests: Sequence[Mapping[str, Any]] | None = None,
) -> list[dict[str, str]]:
    """Ověří bezpečnostní hranice E2E testů: jen POLARITA_E2E_BASE_URL, jen czebox.cz, 0 produkčních URL."""
    findings: list[dict[str, str]] = []

    if base_url is not None:
        cleaned = base_url.strip()
        if not cleaned:
            findings.append({
                "code": "MISSING_E2E_BASE_URL",
                "severity": "HIGH",
                "source": "POLARITA_E2E_BASE_URL",
                "detail": "Proměnná POLARITA_E2E_BASE_URL nesmí být prázdná.",
            })
        elif not _is_allowed_test_url(cleaned):
            findings.append({
                "code": "FORBIDDEN_PRODUCTION_URL",
                "severity": "HIGH",
                "source": "POLARITA_E2E_BASE_URL",
                "detail": f"Adresa '{cleaned}' není povolené syntetické testovací prostředí.",
            })

    if e2e_specs:
        for spec_name, content in sorted(e2e_specs.items()):
            if "POLARITA_E2E_BASE_URL" not in content:
                findings.append({
                    "code": "MISSING_ENV_BASE_URL_REF",
                    "severity": "HIGH",
                    "source": spec_name,
                    "detail": "Test nepoužívá proměnnou prostředí POLARITA_E2E_BASE_URL.",
                })
            for url_match in _HTTP_URL_RE.finditer(content):
                url = url_match.group(0)
                if not _is_allowed_test_url(url):
                    findings.append({
                        "code": "FORBIDDEN_PRODUCTION_URL",
                        "severity": "HIGH",
                        "source": spec_name,
                        "detail": f"Tvrdě zapsaná ne-testovací URL v testu: {url}",
                    })
            if FORBIDDEN_ISDS_BOX in content.lower():
                findings.append({
                    "code": "FORBIDDEN_PROD_ISDS_BOX",
                    "severity": "HIGH",
                    "source": spec_name,
                    "detail": f"Test odkazuje na produkční schránku {FORBIDDEN_ISDS_BOX}.",
                })
            if FORBIDDEN_ISDS_ENDPOINT in content.lower():
                findings.append({
                    "code": "FORBIDDEN_PROD_ISDS_ENDPOINT",
                    "severity": "HIGH",
                    "source": spec_name,
                    "detail": f"Test odkazuje na produkční endpoint {FORBIDDEN_ISDS_ENDPOINT}.",
                })
            if ("isds" in spec_name.lower() or "podatelna" in spec_name.lower()) and ALLOWED_ISDS_ENDPOINT not in content.lower():
                findings.append({
                    "code": "MISSING_CZEBOX_TEST_ENDPOINT",
                    "severity": "HIGH",
                    "source": spec_name,
                    "detail": f"ISDS test musí cílit výhradně na {ALLOWED_ISDS_ENDPOINT}.",
                })
            findings.extend(scan_text_for_pii_and_secrets(content, source_label=spec_name))

    if manifests:
        for manifest in manifests:
            chapter_id = str(manifest.get("chapterId") or "unknown")
            serialized = json.dumps(manifest, ensure_ascii=False)
            for url_match in _HTTP_URL_RE.finditer(serialized):
                if not _is_allowed_test_url(url_match.group(0)):
                    findings.append({
                        "code": "FORBIDDEN_PRODUCTION_URL",
                        "severity": "HIGH",
                        "source": f"manifest:{chapter_id}",
                        "detail": f"Zakázaná URL v manifestu: {url_match.group(0)}",
                    })
            if "isds" in chapter_id.lower() or "podatelna" in chapter_id.lower():
                if ALLOWED_ISDS_ENDPOINT not in serialized.lower():
                    findings.append({
                        "code": "MISSING_CZEBOX_TEST_ENDPOINT",
                        "severity": "HIGH",
                        "source": f"manifest:{chapter_id}",
                        "detail": f"Kapitola ISDS musí prokazatelně používat testovací {ALLOWED_ISDS_ENDPOINT}.",
                    })

    return findings


_E2E_ACTION_RE = re.compile(
    r"\.(?:click|fill|selectOption|check|uncheck|press|setInputFiles)\s*\("
)
_E2E_EXPECT_RE = re.compile(r"\bexpect\s*\(([^;\n]+)\)")
_E2E_HEADING_ONLY_RE = re.compile(r"getByRole\s*\(\s*['\"]heading['\"]")


def validate_e2e_spec_actions(e2e_specs: Mapping[str, str]) -> list[dict[str, str]]:
    """Ověří, že každá E2E specifikace provádí skutečnou pracovní akci a ověřuje výsledek, nejen nadpis."""
    findings: list[dict[str, str]] = []
    for spec_name, content in sorted(e2e_specs.items()):
        if not _E2E_ACTION_RE.search(content):
            findings.append({
                "code": "E2E_MISSING_USER_ACTION",
                "severity": "HIGH",
                "source": spec_name,
                "detail": "E2E specifikace neprovádí žádnou interaktivní akci (click/fill/selectOption/check).",
            })
        expect_exprs = [m.group(1) for m in _E2E_EXPECT_RE.finditer(content)]
        non_heading_expects = [expr for expr in expect_exprs if not _E2E_HEADING_ONLY_RE.search(expr)]
        if not non_heading_expects:
            findings.append({
                "code": "E2E_HEADING_ONLY_ASSERTIONS",
                "severity": "HIGH",
                "source": spec_name,
                "detail": "E2E specifikace ověřuje pouze nadpis stránky bez kontroly výsledného stavu po akci.",
            })
    return findings


def scan_manifests_for_pii_and_secrets(
    source_dir: Path | str,
    manifests: Sequence[Mapping[str, Any]] | None = None,
) -> list[dict[str, str]]:
    """Prohledá manifesty JSON a snímky obrazovky (PNG/SVG) na PII, tajemství a ISDS produkční údaje."""
    root = Path(source_dir)
    findings: list[dict[str, str]] = []

    loaded_manifests: list[tuple[str, Mapping[str, Any]]] = []
    if manifests is not None:
        for m in manifests:
            loaded_manifests.append((str(m.get("chapterId") or "manifest"), m))
    else:
        manifest_dir = root / "manifest"
        if manifest_dir.is_dir():
            for mf in sorted(manifest_dir.glob("*.json")):
                loaded_manifests.append((mf.name, json.loads(mf.read_text(encoding="utf-8"))))

    root_resolved = root.resolve()
    for label, manifest in loaded_manifests:
        raw_json = json.dumps(manifest, ensure_ascii=False)
        findings.extend(scan_text_for_pii_and_secrets(raw_json, source_label=f"manifest:{label}"))
        for step in manifest.get("steps") or []:
            rel_shot = str(step.get("screenshot") or "").strip()
            if not rel_shot:
                continue
            shot_path = (root / rel_shot).resolve()
            try:
                shot_path.relative_to(root_resolved)
            except ValueError:
                findings.append({
                    "code": "SCREENSHOT_PATH_TRAVERSAL",
                    "severity": "HIGH",
                    "source": f"manifest:{label}",
                    "detail": f"Snímek obrazovky '{rel_shot}' uniká mimo povolený adresář.",
                })
                continue
            if shot_path.is_file():
                extracted = _extract_screenshot_text(shot_path)
                if extracted:
                    findings.extend(scan_text_for_pii_and_secrets(extracted, source_label=f"screenshot:{rel_shot}"))

    return findings


# --- Generátor platného PDF v1.4 v čistém Pythonu --------------------------------------------

def _pdf_ascii_cz(text: str) -> str:
    """Převede text do deterministického ASCII pro Type1 Helvetica a escapuje PDF závorky."""
    normalized = unicodedata.normalize("NFKD", str(text))
    ascii_only = "".join(ch for ch in normalized if not unicodedata.combining(ch) and 32 <= ord(ch) <= 126)
    return ascii_only.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")


def _pdf_date_tag(iso_ts: str) -> str:
    cleaned = iso_ts.strip()
    if cleaned.endswith("Z"):
        cleaned = cleaned[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(cleaned)
    except ValueError:
        dt = datetime(2026, 12, 9, 0, 0, 0, tzinfo=timezone.utc)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    utc_dt = dt.astimezone(timezone.utc)
    return f"D:{utc_dt.strftime('%Y%m%d%H%M%S')}Z"


def _wrap_line(text: str, width: int = 88) -> list[str]:
    words = str(text).split()
    if not words:
        return [""]
    lines: list[str] = []
    current = words[0]
    for word in words[1:]:
        if len(current) + 1 + len(word) <= width:
            current += " " + word
        else:
            lines.append(current)
            current = word
    lines.append(current)
    return lines


def generate_live_manual_pdf_v14(
    *,
    chapters: Sequence[Mapping[str, Any]],
    commit_sha: str,
    generated_at: str,
) -> tuple[bytes, str]:
    """Vygeneruje platný deterministický PDF v1.4 dokument s commit SHA, datem a kapitolami."""
    lines: list[tuple[bool, str]] = [
        (True, f"Polarita s.r.o. - Ziva provozni prirucka ({RELEASE_TAG})"),
        (False, f"Commit: {commit_sha} | Datum vygenerovani: {generated_at}"),
        (False, f"Kapitol: {len(chapters)} | Zdroj: Playwright E2E manifesty (0 PII)"),
        (False, "Kanon distribuce: NAVRH - ke schvaleni 1001"),
    ]

    for idx, ch in enumerate(chapters, 1):
        lines.append((True, f"Kapitola {idx}: {ch.get('chapterTitle', ch.get('chapterId', ''))} [{ch.get('chapterId', '')}]"))
        for step in ch.get("steps") or []:
            step_prefix = f"  {step.get('order', 0)}. "
            wrapped = _wrap_line(f"{step_prefix}{step.get('caption', '')}", width=86)
            for w_line in wrapped:
                lines.append((False, w_line))
            lines.append((False, f"     Snimek: {step.get('screenshot', '')} | Cesta: {step.get('path', '')}"))

    max_lines_per_page = 46
    chunks = [lines[i : i + max_lines_per_page] for i in range(0, len(lines), max_lines_per_page)] or [[]]
    page_streams: list[bytes] = []
    for page_idx, chunk in enumerate(chunks, 1):
        ops: list[str] = [
            "BT",
            "/F2 12 Tf",
            "42 802 Td",
            f"({_pdf_ascii_cz(f'Polarita s.r.o. | Ziva prirucka S6 ({RELEASE_TAG}) | Commit {commit_sha[:12]} | Strana {page_idx}/{len(chunks)}')}) Tj",
            "0 -20 Td",
        ]
        for is_bold, raw_line in chunk:
            font = "/F2" if is_bold else "/F1"
            size = "10" if is_bold else "9"
            ops.append(f"{font} {size} Tf")
            ops.append(f"({_pdf_ascii_cz(raw_line)}) Tj")
            ops.append("0 -14 Td")
        ops.append("ET")
        page_streams.append(("\n".join(ops) + "\n").encode("ascii"))

    objects: list[bytes] = [
        b"1 0 obj\n<< /Type /Catalog /Pages 2 0 R >>\nendobj\n",
        b"",
        b"3 0 obj\n<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica /Encoding /WinAnsiEncoding >>\nendobj\n",
        b"4 0 obj\n<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica-Bold /Encoding /WinAnsiEncoding >>\nendobj\n",
        (
            f"5 0 obj\n"
            f"<< /Title ({_pdf_ascii_cz(f'Polarita Ziva prirucka S6 ({commit_sha})')}) "
            f"/Author ({_pdf_ascii_cz('Polarita s.r.o.')}) "
            f"/Subject ({_pdf_ascii_cz(f'Blok 18 S6 {RELEASE_TAG} Commit {commit_sha}')}) "
            f"/Producer ({_pdf_ascii_cz(f'ManualBuilderS6 {VERSION}')}) "
            f"/CreationDate ({_pdf_date_tag(generated_at)}) >>\n"
            f"endobj\n"
        ).encode("ascii"),
    ]

    page_obj_nums: list[int] = []
    next_obj_num = 6
    for stream_bytes in page_streams:
        page_num = next_obj_num
        content_num = next_obj_num + 1
        next_obj_num += 2
        page_obj_nums.append(page_num)
        objects.append(
            (
                f"{page_num} 0 obj\n"
                f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 595 842] "
                f"/Resources << /Font << /F1 3 0 R /F2 4 0 R >> >> "
                f"/Contents {content_num} 0 R >>\n"
                f"endobj\n"
            ).encode("ascii")
        )
        objects.append(
            f"{content_num} 0 obj\n<< /Length {len(stream_bytes)} >>\nstream\n".encode("ascii")
            + stream_bytes
            + b"endstream\nendobj\n"
        )

    kids = " ".join(f"{n} 0 R" for n in page_obj_nums)
    objects[1] = f"2 0 obj\n<< /Type /Pages /Kids [{kids}] /Count {len(page_obj_nums)} >>\nendobj\n".encode("ascii")

    out = bytearray(b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n")
    offsets: list[int] = [0]
    for obj in objects:
        offsets.append(len(out))
        out.extend(obj)

    xref_offset = len(out)
    total_objs = len(objects) + 1
    out.extend(f"xref\n0 {total_objs}\n".encode("ascii"))
    out.extend(b"0000000000 65535 f \n")
    for off in offsets[1:]:
        out.extend(f"{off:010d} 00000 n \n".encode("ascii"))
    out.extend(
        f"trailer\n<< /Size {total_objs} /Root 1 0 R /Info 5 0 R >>\nstartxref\n{xref_offset}\n%%EOF\n".encode("ascii")
    )
    pdf_bytes = bytes(out)
    return pdf_bytes, hashlib.sha256(pdf_bytes).hexdigest()


# --- Deterministický generátor živé příručky ManualBuilderS6 ----------------------------------

class ManualBuilderS6:
    """Deterministický generátor živé provozní příručky z E2E manifestů a screenshotů (S6)."""

    def __init__(self, required_processes: Sequence[str] = COVERED_PROCESS_IDS) -> None:
        self.required_processes = tuple(required_processes)

    def load_manifests(self, source_dir: Path | str) -> list[dict[str, Any]]:
        """Načte a deterministicky seřadí JSON manifesty z `<source_dir>/manifest/*.json`."""
        root = Path(source_dir)
        manifest_dir = root / "manifest"
        if not manifest_dir.is_dir():
            raise ValueError(f"Chybí složka manifestů: {manifest_dir}")

        manifests: list[dict[str, Any]] = []
        for path in sorted(manifest_dir.glob("*.json")):
            data = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(data, dict):
                raise ValueError(f"Neplatný manifest JSON: {path}")
            steps = sorted(data.get("steps") or [], key=lambda s: int(s.get("order", 0)))
            data["steps"] = steps
            manifests.append(data)

        order_index = {pid: idx for idx, pid in enumerate(self.required_processes)}
        manifests.sort(key=lambda m: (order_index.get(str(m.get("chapterId", "")), 999), str(m.get("chapterId", ""))))
        return manifests

    def validate_completeness(self, source_dir: Path | str, manifests: Sequence[Mapping[str, Any]]) -> list[dict[str, str]]:
        """Ověří, že všech 6 procesů má kapitolu, popisky kroků a existující soubory snímků (PNG/SVG)."""
        root = Path(source_dir)
        findings: list[dict[str, str]] = []
        by_id = {str(m.get("chapterId") or ""): m for m in manifests}

        for proc_id in self.required_processes:
            if proc_id not in by_id:
                findings.append({
                    "code": "MISSING_PROCESS_CHAPTER",
                    "severity": "HIGH",
                    "source": proc_id,
                    "detail": f"Chybí povinný E2E manifest pro proces '{proc_id}'.",
                })
                continue
            chapter = by_id[proc_id]
            steps = chapter.get("steps") or []
            if not steps:
                findings.append({
                    "code": "EMPTY_CHAPTER_STEPS",
                    "severity": "HIGH",
                    "source": proc_id,
                    "detail": f"Kapitola '{proc_id}' neobsahuje žádné popsané kroky.",
                })
                continue
            for step in steps:
                caption = str(step.get("caption") or "").strip()
                if not caption:
                    findings.append({
                        "code": "EMPTY_STEP_CAPTION",
                        "severity": "HIGH",
                        "source": proc_id,
                        "detail": f"Krok {step.get('order')} kapitoly '{proc_id}' nemá český popisek.",
                    })
                rel_shot = str(step.get("screenshot") or "").strip()
                shot_path = (root / rel_shot).resolve()
                try:
                    shot_path.relative_to(root.resolve())
                except ValueError:
                    findings.append({
                        "code": "SCREENSHOT_PATH_TRAVERSAL",
                        "severity": "HIGH",
                        "source": proc_id,
                        "detail": f"Neplatná cesta ke snímku mimo pracovní složku: {rel_shot}",
                    })
                    continue
                if not rel_shot or not shot_path.is_file() or shot_path.stat().st_size == 0:
                    findings.append({
                        "code": "MISSING_SCREENSHOT_FILE",
                        "severity": "HIGH",
                        "source": proc_id,
                        "detail": f"Chybí nebo je prázdný snímek obrazovky: {rel_shot}",
                    })
                elif shot_path.suffix.lower() not in {".png", ".svg"}:
                    findings.append({
                        "code": "UNSUPPORTED_SCREENSHOT_FORMAT",
                        "severity": "HIGH",
                        "source": proc_id,
                        "detail": f"Nepodporovaný formát snímku (povoleno PNG/SVG): {rel_shot}",
                    })
        return findings

    def render_markdown(
        self,
        *,
        chapters: Sequence[Mapping[str, Any]],
        commit_sha: str,
        generated_at: str,
        training_draft: bool = False,
    ) -> str:
        """Deterministicky sestaví Markdown příručky ze snímků a popisků manifestu (bez zásahu do textu)."""
        lines = [
            f"# Živá provozní příručka Polarita s.r.o. · {RELEASE_TAG}",
            "",
            f"- **Commit:** `{commit_sha}`",
            f"- **Datum vygenerování:** `{generated_at}`",
            f"- **Pokryté procesy:** {len(chapters)}",
        ]
        if training_draft:
            lines.append("- **Distribuční stav školící kopie:** `NÁVRH — ke schválení 1001`")
        lines.append("")

        for idx, ch in enumerate(chapters, 1):
            lines.append(f"## Kapitola {idx} · {ch.get('chapterTitle', ch.get('chapterId', ''))}")
            lines.append("")
            for step in ch.get("steps") or []:
                lines.append(f"{step.get('order', 0)}. {step.get('caption', '')}")
                lines.append("")
                lines.append(f"![{step.get('caption', '')}]({step.get('screenshot', '')})")
                lines.append("")

        return "\n".join(lines).rstrip() + "\n"

    def _build_security_incident(
        self,
        *,
        commit_sha: str,
        branch: str,
        findings: Sequence[Mapping[str, str]],
        decisions_dir: Path | None,
    ) -> dict[str, Any]:
        incident = {
            "decision_id": f"DEC-S6-INC-{uuid.uuid4().hex[:10].upper()}",
            "target": "decisions",
            "type": "S6_SECURITY_INCIDENT",
            "severity": "HIGH",
            "status": "pending",
            "mutation_confirm": True,
            "requires_human_approval": True,
            "approver": APPROVER_HUMAN,
            "channel": "#17-it-secops",
            "commit_sha": commit_sha,
            "branch": branch,
            "created_at": _utc_iso(),
            "summary": (
                f"Publikace živé příručky S6 pro commit {commit_sha[:12]} byla ZASTAVENA "
                f"bezpečnostní bránou ({len(findings)} nálezů)."
            ),
            "findings": [dict(f) for f in findings],
        }
        if decisions_dir is not None:
            decisions_dir.mkdir(parents=True, exist_ok=True)
            _atomic_write_json(decisions_dir / f"{incident['decision_id']}.json", incident)
            _append_jsonl(decisions_dir / "decisions_incidents.jsonl", incident)
        return incident

    def publish_live_manual(
        self,
        *,
        source_dir: Path | str,
        output_dir: Path | str,
        commit_sha: str,
        branch: str = "main",
        event_name: str = "push",
        tests_passed: bool = True,
        generated_at: str | None = None,
        base_url: str | None = None,
        e2e_specs: Mapping[str, str] | None = None,
        decisions_dir: Path | str | None = None,
    ) -> dict[str, Any]:
        """Publikuje Markdown + PDF v1.4 příručku POUZE při 100% úspěšném běhu na větvi main."""
        src = Path(source_dir)
        out = Path(output_dir)
        dec_dir = Path(decisions_dir) if decisions_dir is not None else None
        ts = generated_at or _utc_iso()

        if event_name == "pull_request":
            return {
                "published": False,
                "overwritten": False,
                "reason": "PULL_REQUEST_NO_PUBLISH",
                "branch": branch,
                "event_name": event_name,
                "commit_sha": commit_sha,
            }

        if branch != "main":
            return {
                "published": False,
                "overwritten": False,
                "reason": "NON_MAIN_BRANCH_NO_PUBLISH",
                "branch": branch,
                "event_name": event_name,
                "commit_sha": commit_sha,
            }

        if not tests_passed:
            return {
                "published": False,
                "overwritten": False,
                "reason": "E2E_TESTS_FAILED",
                "branch": branch,
                "event_name": event_name,
                "commit_sha": commit_sha,
            }

        manifests = self.load_manifests(src)
        findings: list[dict[str, str]] = []
        findings.extend(self.validate_completeness(src, manifests))
        findings.extend(validate_e2e_boundaries(base_url=base_url, e2e_specs=e2e_specs, manifests=manifests))
        findings.extend(scan_manifests_for_pii_and_secrets(src, manifests=manifests))

        if findings:
            incident = self._build_security_incident(
                commit_sha=commit_sha,
                branch=branch,
                findings=findings,
                decisions_dir=dec_dir,
            )
            return {
                "published": False,
                "overwritten": False,
                "reason": "SECURITY_GATE_BLOCKED",
                "branch": branch,
                "event_name": event_name,
                "commit_sha": commit_sha,
                "findings": findings,
                "incident": incident,
            }

        chapters = manifests
        markdown_text = self.render_markdown(chapters=chapters, commit_sha=commit_sha, generated_at=ts)
        training_md = self.render_markdown(
            chapters=chapters,
            commit_sha=commit_sha,
            generated_at=ts,
            training_draft=True,
        )
        pdf_bytes, pdf_sha256 = generate_live_manual_pdf_v14(
            chapters=chapters,
            commit_sha=commit_sha,
            generated_at=ts,
        )

        # Kontrola výsledného textu Markdownu na nulový únik PII/tajemství před zápisem.
        rendered_findings = scan_text_for_pii_and_secrets(markdown_text, source_label="rendered_markdown")
        if rendered_findings:
            incident = self._build_security_incident(
                commit_sha=commit_sha,
                branch=branch,
                findings=rendered_findings,
                decisions_dir=dec_dir,
            )
            return {
                "published": False,
                "overwritten": False,
                "reason": "SECURITY_GATE_BLOCKED",
                "findings": rendered_findings,
                "incident": incident,
            }

        out.mkdir(parents=True, exist_ok=True)
        md_path = out / "ziva-prirucka-polarita.md"
        pdf_path = out / "ziva-prirucka-polarita.pdf"
        training_path = out / "skolici-kopie" / "ziva-prirucka-skolici.md"
        protocol_path = out / "protokol-generovani.json"

        # Zkopíruj snímky obrazovky do výstupního adresáře Vaultu pro platné relativní odkazy.
        screenshots_count = 0
        for ch in chapters:
            for step in ch.get("steps") or []:
                rel_shot = str(step.get("screenshot") or "")
                src_shot = src / rel_shot
                dst_shot = out / rel_shot
                dst_shot.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(src_shot, dst_shot)
                screenshots_count += 1

        _atomic_write_text(md_path, markdown_text)
        _atomic_write_bytes(pdf_path, pdf_bytes)
        _atomic_write_text(training_path, training_md)

        protocol = {
            "version": VERSION,
            "release_tag": RELEASE_TAG,
            "commit_sha": commit_sha,
            "generated_at": ts,
            "branch": branch,
            "chapters_count": len(chapters),
            "screenshots_count": screenshots_count,
            "pdf_sha256": pdf_sha256,
            "markdown_sha256": hashlib.sha256(markdown_text.encode("utf-8")).hexdigest(),
            "training_copy_status": "NÁVRH — ke schválení 1001",
        }
        _atomic_write_json(protocol_path, protocol)

        return {
            "published": True,
            "overwritten": True,
            "reason": "PUBLISHED",
            "branch": branch,
            "event_name": event_name,
            "commit_sha": commit_sha,
            "generated_at": ts,
            "chapters_count": len(chapters),
            "screenshots_count": screenshots_count,
            "markdown_path": str(md_path),
            "pdf_path": str(pdf_path),
            "pdf_sha256": pdf_sha256,
            "training_copy_path": str(training_path),
            "protocol_path": str(protocol_path),
        }


# --- Řízená 30minutová vývojová smyčka Worker / Judge -----------------------------------------

@dataclass
class UiLoopIterationInput:
    """Vstupní balíček jedné iterace 30min smyčky Worker / Judge nad `metadata-schema-kernel`."""

    request: dict[str, Any]
    touched_paths: list[str]
    diff_text: str
    before_screenshots: list[str]
    after_screenshots: list[str]
    base_commit: str
    candidate_commit: str
    current_main_commit: str
    reviewed_commit: str | None = None
    elapsed_minutes: float = 12.0
    self_repairs: int = 0
    worker_agent: str = AGENT_WORKER
    judge_agent: str = AGENT_JUDGE
    worker_vendor: str = "openai"
    judge_vendor: str = "anthropic"
    worker_isolated_clone: bool = True
    judge_isolated_clone: bool = True
    judge_verdict: str = "PASS"
    e2e_passed: bool = True
    wt_worker_dir: str | None = None
    wt_judge_dir: str | None = None
    metadata_schema_kernel_scope: bool = True
    decisions_dir: str | None = None
    screenshot_base_dir: str | None = None


def _is_path_forbidden(path_str: str) -> bool:
    raw = str(path_str or "").strip()
    if not raw or raw.startswith("/") or "\\" in raw or re.match(r"^[A-Za-z]:", raw):
        return True
    if any(seg == ".." for seg in raw.split("/")):
        return True
    norm = posixpath.normpath(raw)
    if norm in (".", "..") or norm.startswith("/") or any(seg == ".." for seg in norm.split("/")):
        return True
    lower = norm.lower()
    if any(token in lower for token in _FORBIDDEN_PATH_TOKENS):
        return True
    return not any(pat.match(norm) for pat in _ALLOWED_LOOP_SUBPATHS)


def _unquote_git_path(token: str) -> str:
    text = token.strip()
    if len(text) >= 2 and text.startswith('"') and text.endswith('"'):
        inner = text[1:-1]
        out = bytearray()
        idx = 0
        escape_map = {
            "a": 7, "b": 8, "t": 9, "n": 10, "v": 11, "f": 12, "r": 13,
            '"': ord('"'), "\\": ord("\\"),
        }
        while idx < len(inner):
            ch = inner[idx]
            if ch == "\\" and idx + 1 < len(inner):
                nxt = inner[idx + 1]
                if nxt in escape_map:
                    out.append(escape_map[nxt])
                    idx += 2
                    continue
                if idx + 3 < len(inner) and all(c in "01234567" for c in inner[idx + 1 : idx + 4]):
                    out.append(int(inner[idx + 1 : idx + 4], 8))
                    idx += 4
                    continue
            out.extend(ch.encode("utf-8"))
            idx += 1
        return out.decode("utf-8", errors="replace")
    return text


def _extract_diff_paths(diff_text: str) -> list[str]:
    paths: list[str] = []
    for line in diff_text.splitlines():
        candidate = ""
        if line.startswith("+++ "):
            raw = _unquote_git_path(line[4:])
            if raw != "/dev/null":
                candidate = raw[2:] if raw.startswith("b/") else raw
        elif line.startswith("--- "):
            raw = _unquote_git_path(line[4:])
            if raw != "/dev/null":
                candidate = raw[2:] if raw.startswith("a/") else raw
        elif line.startswith("rename from "):
            candidate = _unquote_git_path(line[12:])
        elif line.startswith("rename to "):
            candidate = _unquote_git_path(line[10:])
        if candidate and candidate not in paths:
            paths.append(candidate)
    return paths


def _detect_weakened_assertions(diff_text: str) -> list[str]:
    issues: list[str] = []
    for line in diff_text.splitlines():
        if line.startswith("---") or line.startswith("+++"):
            continue
        if line.startswith("-"):
            body = line[1:]
            if _WEAKENED_ASSERTION_REMOVE_RE.search(body):
                issues.append(f"Odstraněná nebo změněná aserce/krok: {body.strip()[:100]}")
        elif line.startswith("+"):
            body = line[1:]
            if _SKIP_ASSERTION_ADD_RE.search(body):
                issues.append(f"Přidané přeskočení testu (.skip/.fixme): {body.strip()[:100]}")
    return issues


class ThirtyMinUiLoopOrchestrator:
    """Orchestrátor řízené 30minutové smyčky Worker / Judge pro ne-normové UI nad metadata-schema-kernel."""

    def __init__(self, timebox_minutes: float = DEFAULT_TIMEBOX_MINUTES, max_self_repairs: int = MAX_SELF_REPAIRS) -> None:
        self.timebox_minutes = float(timebox_minutes)
        self.max_self_repairs = int(max_self_repairs)

    def validate_triage_request(self, request: Mapping[str, Any], *, metadata_schema_kernel_scope: bool = True) -> list[str]:
        """Krok 0 (3705 ai-provoz): ověří vstupní šablonu a přípustnost požadavku."""
        errors: list[str] = []
        required_keys = (
            "zadavatel",
            "utvar",
            "typ",
            "modul",
            "obrazovka_nebo_sestava",
            "soucasny_stav",
            "pozadovany_stav",
            "duvod",
            "e2e_test",
        )
        for key in required_keys:
            if not str(request.get(key) or "").strip():
                errors.append(f"Chybí povinné pole šablony: {key}")

        if str(request.get("typ") or "") not in {"formular", "tiskova-sestava"}:
            errors.append("Pole 'typ' musí být 'formular' nebo 'tiskova-sestava'.")

        if not metadata_schema_kernel_scope:
            errors.append("Úprava musí být výhradně nad metadata-schema-kernel.")

        modul_name = str(request.get("modul") or "").lower()
        if _FORBIDDEN_KEYWORDS_RE.search(modul_name):
            errors.append(f"Zakázaný modul v zadání: {modul_name}")

        confirm = request.get("potvrzeni_zadavatele") or {}
        for flag in ("nemeni_ulozena_data", "nemeni_vypocty_ani_normy", "nemeni_opravneni"):
            if confirm.get(flag) is not True:
                errors.append(f"Potvrzení zadavatele '{flag}' musí být true.")

        combined_text = json.dumps(request, ensure_ascii=False)
        if _FORBIDDEN_KEYWORDS_RE.search(combined_text):
            errors.append("Zadání odkazuje na zakázanou oblast (cad-urs-engine / db_hr_lide / Clean Room / autorizace).")

        return errors

    def _reject(
        self,
        *,
        code: str,
        reason: str,
        iteration: UiLoopIterationInput,
        details: list[str] | None = None,
        security_incident: bool = False,
    ) -> dict[str, Any]:
        wt_cleaned = False
        if iteration.wt_worker_dir:
            wt_path = Path(iteration.wt_worker_dir)
            if wt_path.exists():
                shutil.rmtree(wt_path, ignore_errors=True)
                wt_cleaned = True

        escalation = {
            "escalation_id": f"ESC-S6-{uuid.uuid4().hex[:10].upper()}",
            "triage_agent": AGENT_TRIAGE,
            "approver": APPROVER_HUMAN,
            "reason_code": code,
            "reason": reason,
            "details": details or [],
            "security_incident": security_incident,
            "channel": "#17-it-secops" if security_incident else "Decisions (07:30 / 16:30)",
            "requeue_allowed_without_new_spec": False,
            "created_at": _utc_iso(),
        }
        if iteration.decisions_dir:
            dec_dir = Path(iteration.decisions_dir)
            dec_dir.mkdir(parents=True, exist_ok=True)
            _atomic_write_json(dec_dir / f"{escalation['escalation_id']}.json", escalation)

        return {
            "accepted": False,
            "status": code,
            "reason": reason,
            "details": details or [],
            "discarded": True,
            "merged": False,
            "wt_worker_cleaned": wt_cleaned,
            "escalated_to_human": True,
            "security_incident": security_incident,
            "escalation": escalation,
            "decision_item": None,
        }

    def run_iteration(self, iteration: UiLoopIterationInput) -> dict[str, Any]:
        """Provede kompletní průchod smyčkou: Třídění -> Worker -> Aigis/Assertion Gate -> Judge -> Decisions."""
        all_paths = list(dict.fromkeys([*iteration.touched_paths, *_extract_diff_paths(iteration.diff_text)]))
        forbidden_hits = [p for p in all_paths if _is_path_forbidden(p)]
        sec_hit = any(
            kw in " ".join(all_paths).lower() or kw in iteration.diff_text.lower() or kw in json.dumps(iteration.request, ensure_ascii=False).lower()
            for kw in ("cad-urs-engine", "cad_urs_engine", "db_hr_lide", "hard-stop", "clean room", "clean_room")
        )
        if forbidden_hits:
            return self._reject(
                code="REJECTED_FORBIDDEN_PATH",
                reason=f"Zásah mimo povolené cesty / do zakázané oblasti: {', '.join(forbidden_hits)}",
                iteration=iteration,
                details=forbidden_hits,
                security_incident=sec_hit,
            )

        triage_errors = self.validate_triage_request(
            iteration.request,
            metadata_schema_kernel_scope=iteration.metadata_schema_kernel_scope,
        )
        if triage_errors:
            code = "REJECTED_FORBIDDEN_PATH" if sec_hit else "REJECTED_TRIAGE_INVALID"
            return self._reject(
                code=code,
                reason="Požadavek neprošel tříděním 3705.",
                iteration=iteration,
                details=triage_errors,
                security_incident=sec_hit,
            )

        if float(iteration.elapsed_minutes) > self.timebox_minutes:
            return self._reject(
                code="REJECTED_TIMEBOX_EXCEEDED",
                reason=f"Překročen časový box {self.timebox_minutes:g} minut ({iteration.elapsed_minutes} min).",
                iteration=iteration,
            )

        if int(iteration.self_repairs) > self.max_self_repairs:
            return self._reject(
                code="REJECTED_MAX_SELF_REPAIRS",
                reason=f"Překročen limit {self.max_self_repairs} samo-oprav ({iteration.self_repairs}).",
                iteration=iteration,
            )

        if not iteration.worker_isolated_clone or not iteration.judge_isolated_clone:
            return self._reject(
                code="REJECTED_ISOLATION_VIOLATION",
                reason="wt-worker a wt-judge musí být oddělené klony s vlastním .git.",
                iteration=iteration,
            )

        if iteration.worker_agent == iteration.judge_agent:
            return self._reject(
                code="REJECTED_SELF_REVIEW",
                reason="Worker a Judge nesmí být stejný agent.",
                iteration=iteration,
            )

        if iteration.worker_vendor.strip().lower() == iteration.judge_vendor.strip().lower():
            return self._reject(
                code="REJECTED_SAME_MODEL_VENDOR",
                reason="Judge musí běžet na modelu jiného výrobce než Worker.",
                iteration=iteration,
            )

        weakened = _detect_weakened_assertions(iteration.diff_text)
        if weakened:
            return self._reject(
                code="REJECTED_WEAKENED_ASSERTIONS",
                reason="Diff oslabuje nebo přeskakuje E2E testové aserce.",
                iteration=iteration,
                details=weakened,
            )

        if not iteration.e2e_passed:
            return self._reject(
                code="REJECTED_E2E_FAILED",
                reason="E2E test dotčeného procesu neprošel.",
                iteration=iteration,
            )

        if not iteration.before_screenshots or not iteration.after_screenshots:
            return self._reject(
                code="REJECTED_MISSING_SCREENSHOTS",
                reason="Chybí povinná dvojice snímků obrazovky před -> po.",
                iteration=iteration,
            )

        diff_findings = scan_text_for_pii_and_secrets(iteration.diff_text, source_label="loop_diff")
        if iteration.screenshot_base_dir:
            shot_root = Path(iteration.screenshot_base_dir).resolve()
            for rel_shot in [*iteration.before_screenshots, *iteration.after_screenshots]:
                sp = (shot_root / rel_shot).resolve()
                try:
                    sp.relative_to(shot_root)
                except ValueError:
                    return self._reject(
                        code="REJECTED_FORBIDDEN_PATH",
                        reason=f"Path traversal ve snímku obrazovky '{rel_shot}' mimo povolený adresář.",
                        iteration=iteration,
                        details=[rel_shot],
                        security_incident=True,
                    )
                if sp.is_file():
                    extracted = _extract_screenshot_text(sp)
                    if extracted:
                        diff_findings.extend(scan_text_for_pii_and_secrets(extracted, source_label=f"screenshot:{rel_shot}"))
        if diff_findings:
            return self._reject(
                code="REJECTED_PII_OR_SECRET",
                reason="V diffu nebo ve snímcích před -> po byly nalezeny PII či tajemství.",
                iteration=iteration,
                details=[f["detail"] for f in diff_findings],
                security_incident=True,
            )

        if iteration.base_commit != iteration.current_main_commit:
            return self._reject(
                code="REJECTED_MAIN_DRIFT_UNREVIEWED",
                reason="Hlavní větev main se posunula — vyžaduje rebase ve wt-worker a nové posouzení Judge.",
                iteration=iteration,
            )

        reviewed = iteration.reviewed_commit or iteration.candidate_commit
        if reviewed != iteration.candidate_commit or iteration.judge_verdict != "PASS":
            return self._reject(
                code="REJECTED_JUDGE_FAIL_OR_DRIFT",
                reason="Judge nevydal PASS pro přesně tento commit.",
                iteration=iteration,
            )

        decision_item = {
            "decision_id": f"DEC-UI30-{uuid.uuid4().hex[:10].upper()}",
            "target": "decisions",
            "type": "UI_30MIN_LOOP_CHANGE",
            "status": "pending",
            "mutation_confirm": True,
            "requires_human_approval": True,
            "approver": APPROVER_HUMAN,
            "triage_agent": AGENT_TRIAGE,
            "worker_agent": iteration.worker_agent,
            "judge_agent": iteration.judge_agent,
            "worker_vendor": iteration.worker_vendor,
            "judge_vendor": iteration.judge_vendor,
            "modul": iteration.request.get("modul"),
            "typ": iteration.request.get("typ"),
            "obrazovka_nebo_sestava": iteration.request.get("obrazovka_nebo_sestava"),
            "reviewed_commit": reviewed,
            "main_commit": iteration.current_main_commit,
            "touched_paths": all_paths,
            "diff": iteration.diff_text,
            "screenshots": {
                "before": list(iteration.before_screenshots),
                "after": list(iteration.after_screenshots),
            },
            "elapsed_minutes": float(iteration.elapsed_minutes),
            "self_repairs": int(iteration.self_repairs),
            "aigis_verdict": "ALLOW",
            "judge_verdict": "PASS",
            "merged": False,
            "created_at": _utc_iso(),
        }
        if iteration.decisions_dir:
            dec_dir = Path(iteration.decisions_dir)
            dec_dir.mkdir(parents=True, exist_ok=True)
            _atomic_write_json(dec_dir / f"{decision_item['decision_id']}.json", decision_item)

        return {
            "accepted": True,
            "status": "PENDING_DECISIONS_CONFIRM",
            "discarded": False,
            "merged": False,
            "escalated_to_human": False,
            "decision_item": decision_item,
        }

    def apply_decision_mutation(
        self,
        decision_item: dict[str, Any],
        *,
        action: str,
        current_main_commit: str,
    ) -> dict[str, Any]:
        """Zpracuje rozhodnutí 1001 (`mutation_confirm` / `mutation_cancel`) včetně ochrany proti rozchodu s main."""
        if action == "mutation_cancel":
            decision_item["status"] = "cancelled"
            decision_item["merged"] = False
            return {"status": "CANCELLED", "merged": False, "decision_item": decision_item}

        if action != "mutation_confirm":
            raise ValueError(f"Neznámá akce Decisions: {action}")

        if current_main_commit != decision_item.get("main_commit"):
            return {
                "status": "REBASE_REQUIRED",
                "merged": False,
                "reason": "Hlavní větev main se posunula před mutation_confirm; nutný rebase a nový Judge.",
                "decision_item": decision_item,
            }

        decision_item["status"] = "confirmed"
        decision_item["merged"] = True
        decision_item["confirmed_by"] = APPROVER_HUMAN
        decision_item["confirmed_at"] = _utc_iso()
        return {
            "status": "MERGED_FAST_FORWARD",
            "merged": True,
            "merged_commit": decision_item["reviewed_commit"],
            "decision_item": decision_item,
        }


# --- Syntetická DoD sada pro `--demo-dod --json` ---------------------------------------------

def _write_demo_manifests(source_dir: Path) -> dict[str, str]:
    """Vytvoří syntetické E2E manifesty a PNG snímky pro všech 6 procesů (0 PII)."""
    manifest_dir = source_dir / "manifest"
    shots_dir = source_dir / "screenshots"
    manifest_dir.mkdir(parents=True, exist_ok=True)
    shots_dir.mkdir(parents=True, exist_ok=True)

    captions_by_process = {
        "01-karta-spisu": (
            "/spisy",
            "Otevřete 360° Kartu spisu POL-2099-00001; nahoře uvidíte zákazníka, objekt a tlačítko Pracuj.",
        ),
        "02-portal-spolupracovniku": (
            "/portal-spolupracovniku",
            "Na portálu spolupracovníků otevřete přiřazenou zakázku SUB a potvrďte převzetí podkladů.",
        ),
        "03-elektro-wms": (
            "/wms/vydej",
            "Ve skladu MAIN-101 naskenujte položku Elektro WMS a potvrďte výdej materiálu na zakázku.",
        ),
        "04-stavebni-denik": (
            "/stavebni-denik",
            "Zapište denní záznam montáže do Elektronického stavebního deníku a uložte jej ke kontrole.",
        ),
        "05-decisions-mutation-confirm": (
            "/decisions",
            "Ve frontě Decisions zkontrolujte návrh a potvrďte změnu tlačítkem mutation_confirm.",
        ),
        "06-podatelna-isds-czebox": (
            "/podatelna/isds",
            "Odešlete zkušební datovou zprávu výhradně přes testovací bránu czebox.cz.",
        ),
    }

    specs: dict[str, str] = {}
    for proc_id, title in COVERED_PROCESSES:
        url_path, caption = captions_by_process[proc_id]
        shot_rel = f"screenshots/{proc_id}-01.png"
        (source_dir / shot_rel).write_bytes(create_synthetic_png_bytes())
        manifest = {
            "chapterId": proc_id,
            "chapterTitle": title,
            "specFile": f"{proc_id}.spec.ts",
            "steps": [
                {
                    "order": 1,
                    "caption": caption,
                    "screenshot": shot_rel,
                    "path": url_path,
                }
            ],
        }
        _atomic_write_json(manifest_dir / f"{proc_id}.json", manifest)
        extra_isds = "const isdsHost = 'czebox.cz';\n" if "isds" in proc_id else ""
        specs[f"{proc_id}.spec.ts"] = (
            "const baseUrl = process.env.POLARITA_E2E_BASE_URL;\n"
            f"{extra_isds}"
            f"// Syntetický test kapitoly {proc_id} pro e2e@example.test (+420 000 000 101)\n"
        )
    return specs


def _valid_ui_request(modul: str = "centralni-lhutnik-a-objekty") -> dict[str, Any]:
    return {
        "zadavatel": "3405",
        "utvar": "14",
        "typ": "formular",
        "modul": modul,
        "obrazovka_nebo_sestava": "Detail lhůty objektu",
        "soucasny_stav": "Popisek pole termínu je zkrácený.",
        "pozadovany_stav": "Popisek pole zobrazuje celý text 'Termín příští revize'.",
        "duvod": "Přehlednost pro referenta zakázek.",
        "e2e_test": "01-karta-spisu.spec.ts",
        "potvrzeni_zadavatele": {
            "nemeni_ulozena_data": True,
            "nemeni_vypocty_ani_normy": True,
            "nemeni_opravneni": True,
        },
    }


def run_demo_dod() -> dict[str, Any]:
    """Spustí deterministické ověření všech podmínek Bloku 18 / S6 v dočasném sandboxu."""
    with tempfile.TemporaryDirectory(prefix="polarita_s6_dod_") as tmp:
        root = Path(tmp)
        e2e_out = root / "e2e-out"
        vault_out = root / "vault-out"
        decisions_dir = root / "decisions"
        specs = _write_demo_manifests(e2e_out)

        builder = ManualBuilderS6()
        commit_ok = "a1b2c3d4e5f60718293a4b5c6d7e8f9012345678"
        publish_ok = builder.publish_live_manual(
            source_dir=e2e_out,
            output_dir=vault_out,
            commit_sha=commit_ok,
            branch="main",
            event_name="push",
            tests_passed=True,
            generated_at="2026-12-09T06:00:00+00:00",
            base_url="https://e2e.example.test",
            e2e_specs=specs,
            decisions_dir=decisions_dir,
        )
        pdf_bytes = Path(publish_ok["pdf_path"]).read_bytes()
        pdf_valid = pdf_bytes.startswith(b"%PDF-1.4\n") and commit_ok.encode("ascii") in pdf_bytes

        # 2. Rozbitý běh a PR nesmí přepsat platnou příručku
        publish_failed = builder.publish_live_manual(
            source_dir=e2e_out,
            output_dir=vault_out,
            commit_sha="deadbeef00000000000000000000000000000001",
            branch="main",
            event_name="push",
            tests_passed=False,
        )
        publish_pr = builder.publish_live_manual(
            source_dir=e2e_out,
            output_dir=vault_out,
            commit_sha="deadbeef00000000000000000000000000000002",
            branch="main",
            event_name="pull_request",
            tests_passed=True,
        )
        pdf_unchanged = hashlib.sha256(Path(publish_ok["pdf_path"]).read_bytes()).hexdigest() == publish_ok["pdf_sha256"]

        # 3. Bezpečnostní brána proti úniku PII / produkční ISDS schránky
        bad_e2e = root / "e2e-bad"
        _write_demo_manifests(bad_e2e)
        bad_manifest_path = bad_e2e / "manifest" / "06-podatelna-isds-czebox.json"
        bad_manifest = json.loads(bad_manifest_path.read_text(encoding="utf-8"))
        bad_manifest["steps"][0]["caption"] = "Kontakt test@seznam.cz ze schránky w9bbdva."
        _atomic_write_json(bad_manifest_path, bad_manifest)
        publish_blocked = builder.publish_live_manual(
            source_dir=bad_e2e,
            output_dir=vault_out,
            commit_sha="badc0ffe00000000000000000000000000000003",
            branch="main",
            event_name="push",
            tests_passed=True,
            decisions_dir=decisions_dir,
        )

        # 4. 30minutová smyčka Worker / Judge
        shots_loop = root / "loop-shots"
        shots_loop.mkdir(parents=True, exist_ok=True)
        (shots_loop / "before.png").write_bytes(create_synthetic_png_bytes(rgb=(40, 40, 40)))
        (shots_loop / "after.png").write_bytes(create_synthetic_png_bytes(rgb=(20, 120, 60)))

        orch = ThirtyMinUiLoopOrchestrator()
        clean_diff = (
            "--- a/centralni-lhutnik-a-objekty/ui/i18n/cs/lhuta.json\n"
            "+++ b/centralni-lhutnik-a-objekty/ui/i18n/cs/lhuta.json\n"
            "@@ -1,1 +1,1 @@\n"
            '-  "termin": "Termín"\n'
            '+  "termin": "Termín příští revize"\n'
        )
        loop_pass = orch.run_iteration(
            UiLoopIterationInput(
                request=_valid_ui_request(),
                touched_paths=["centralni-lhutnik-a-objekty/ui/i18n/cs/lhuta.json"],
                diff_text=clean_diff,
                before_screenshots=["before.png"],
                after_screenshots=["after.png"],
                base_commit=commit_ok,
                candidate_commit="c111111111111111111111111111111111111111",
                current_main_commit=commit_ok,
                elapsed_minutes=14.0,
                decisions_dir=str(decisions_dir),
                screenshot_base_dir=str(shots_loop),
            )
        )
        loop_cad = orch.run_iteration(
            UiLoopIterationInput(
                request=_valid_ui_request(modul="cad-urs-engine"),
                touched_paths=["cad-urs-engine/rules/norma.py"],
                diff_text="--- a/cad-urs-engine/rules/norma.py\n+++ b/cad-urs-engine/rules/norma.py\n+x=1\n",
                before_screenshots=["before.png"],
                after_screenshots=["after.png"],
                base_commit=commit_ok,
                candidate_commit="c222",
                current_main_commit=commit_ok,
                decisions_dir=str(decisions_dir),
            )
        )
        loop_hr = orch.run_iteration(
            UiLoopIterationInput(
                request=_valid_ui_request(),
                touched_paths=["db_hr_lide/hard_stop_lock.sql"],
                diff_text="--- a/db_hr_lide/hard_stop_lock.sql\n+++ b/db_hr_lide/hard_stop_lock.sql\n+SELECT 1;\n",
                before_screenshots=["before.png"],
                after_screenshots=["after.png"],
                base_commit=commit_ok,
                candidate_commit="c333",
                current_main_commit=commit_ok,
                decisions_dir=str(decisions_dir),
            )
        )
        loop_timeout = orch.run_iteration(
            UiLoopIterationInput(
                request=_valid_ui_request(),
                touched_paths=["centralni-lhutnik-a-objekty/ui/forms/lhuta.json"],
                diff_text=clean_diff,
                before_screenshots=["before.png"],
                after_screenshots=["after.png"],
                base_commit=commit_ok,
                candidate_commit="c444",
                current_main_commit=commit_ok,
                elapsed_minutes=31.5,
                decisions_dir=str(decisions_dir),
            )
        )

        dod_passed = all([
            publish_ok["published"] is True,
            publish_ok["chapters_count"] == 6,
            pdf_valid,
            publish_failed["overwritten"] is False,
            publish_pr["overwritten"] is False,
            pdf_unchanged,
            publish_blocked["published"] is False,
            publish_blocked["reason"] == "SECURITY_GATE_BLOCKED",
            loop_pass["accepted"] is True,
            loop_pass["decision_item"]["mutation_confirm"] is True,
            loop_pass["decision_item"]["status"] == "pending",
            loop_cad["status"] == "REJECTED_FORBIDDEN_PATH" and loop_cad["discarded"] is True,
            loop_hr["status"] == "REJECTED_FORBIDDEN_PATH" and loop_hr["discarded"] is True,
            loop_timeout["status"] == "REJECTED_TIMEBOX_EXCEEDED" and loop_timeout["discarded"] is True,
        ])

        return {
            "module": "M-23-S6-ManualBuilder",
            "version": VERSION,
            "release_tag": RELEASE_TAG,
            "status": "PASS" if dod_passed else "FAIL",
            "dod_passed": dod_passed,
            "covered_processes": list(COVERED_PROCESS_IDS),
            "manual_publish_main": {
                "published": publish_ok["published"],
                "chapters_count": publish_ok["chapters_count"],
                "screenshots_count": publish_ok["screenshots_count"],
                "pdf_v14_valid": pdf_valid,
                "pdf_sha256": publish_ok["pdf_sha256"],
            },
            "overwrite_protections": {
                "failed_run_overwritten": publish_failed["overwritten"],
                "pull_request_overwritten": publish_pr["overwritten"],
                "existing_pdf_preserved": pdf_unchanged,
            },
            "security_gate": {
                "blocked_reason": publish_blocked["reason"],
                "incident_id": publish_blocked["incident"]["decision_id"],
                "findings_count": len(publish_blocked["findings"]),
            },
            "ui_30min_loop": {
                "clean_ui_status": loop_pass["status"],
                "decision_id": loop_pass["decision_item"]["decision_id"],
                "mutation_confirm": loop_pass["decision_item"]["mutation_confirm"],
                "cad_urs_rejected": loop_cad["status"],
                "hr_lide_hard_stop_rejected": loop_hr["status"],
                "timebox_exceeded_rejected": loop_timeout["status"],
            },
        }


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="M-23 · S6 Manual Builder a řízená 30min smyčka (Polarita-4.7).")
    parser.add_argument("--demo-dod", action="store_true", help="Spustí syntetické ověření DoD Bloku 18.")
    parser.add_argument("--build-manual", metavar="DIR", help="Sestaví příručku z manifestů a snímků v DIR.")
    parser.add_argument("--output-dir", default=str(DEFAULT_VAULT_DIR), help="Výstupní adresář Vaultu.")
    parser.add_argument("--commit-sha", default="0000000000000000000000000000000000000000", help="Commit SHA.")
    parser.add_argument("--branch", default="main", help="Název větve (publikuje pouze na main).")
    parser.add_argument("--event-name", default="push", help="Typ události CI (push / pull_request).")
    parser.add_argument("--tests-failed", action="store_true", help="Označí E2E běh jako neúspěšný.")
    parser.add_argument("--decisions-dir", help="Volitelný adresář pro zápis incidentů do Decisions.")
    parser.add_argument("--json", action="store_true", help="Vypíše výstup ve formátu JSON.")
    args = parser.parse_args(argv)

    if args.demo_dod:
        report = run_demo_dod()
        if args.json:
            print(json.dumps(report, ensure_ascii=False, indent=2))
        else:
            print(f"[{report['status']}] M-23 S6 DoD ({RELEASE_TAG})")
        return 0 if report["dod_passed"] else 1

    if args.build_manual:
        builder = ManualBuilderS6()
        result = builder.publish_live_manual(
            source_dir=Path(args.build_manual),
            output_dir=Path(args.output_dir),
            commit_sha=args.commit_sha,
            branch=args.branch,
            event_name=args.event_name,
            tests_passed=not args.tests_failed,
            base_url=os.environ.get("POLARITA_E2E_BASE_URL"),
            decisions_dir=args.decisions_dir,
        )
        if args.json:
            print(json.dumps(result, ensure_ascii=False, indent=2))
        else:
            print(f"{result['reason']} (published={result['published']}, overwritten={result['overwritten']})")
        if result.get("reason") == "SECURITY_GATE_BLOCKED":
            return 2
        return 0

    parser.print_help()
    return 2


if __name__ == "__main__":
    sys.exit(main())
