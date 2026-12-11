#!/usr/bin/env python3
"""Měsíční automatizovaná kontrola oficiální banky písemných zkušebních otázek TIČR (EZ).

Ověří dostupnost a obsah oficiální stránky TIČR s testovými otázkami pro elektrická zařízení,
vypočítá deterministický SHA-256 otisk zjištěných zkušebních sad, porovná jej s předchozím
záznamem a uloží datovaný JSON i Markdown protokol pro garanta 3404 (Martin Pokorný) a úkol POL-308.
"""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import hashlib
from html import unescape
import json
import os
from pathlib import Path
import re
import sys
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import urljoin
from urllib.request import Request, urlopen

DEFAULT_TICR_URL = "https://www.ticr.eu/inpage/testove-otazky-ez/"
DEFAULT_STATE_DIR = Path(
    os.environ.get("POLARITA_TICR_STATE_DIR", "/var/lib/polarita-ticr-kontrola")
)
OWNER_META = {
    "id": "3404",
    "sysid": "skolitel",
    "jmeno": "Martin Pokorný",
}
AFFECTED_COURSES: tuple[str, ...] = (
    "AKAD-POUCENA",
    "AKAD-E2A",
    "AKAD-VEDOUCI",
    "AKAD-TRENAZER-RT",
)
PROPAGATION_TARGETS: tuple[str, ...] = (
    "polarita.cz",
    "polarita.eu",
    "moodle-online-testy",
    "prezencni-zkusebni-archy",
)

_PACKAGE_LINK_RE = re.compile(
    r'<a\s+[^>]*href=["\']([^"\']+)["\'][^>]*>(.*?)</a>([^<\n]{0,120})',
    re.IGNORECASE | re.DOTALL,
)
_TAG_STRIP_RE = re.compile(r"<[^>]+>")
_WS_RE = re.compile(r"\s+")
_TITLE_RE = re.compile(r"<title[^>]*>(.*?)</title>", re.IGNORECASE | re.DOTALL)


def _clean_text(raw: str) -> str:
    stripped = _TAG_STRIP_RE.sub(" ", raw or "")
    return _WS_RE.sub(" ", unescape(stripped)).strip()


def extract_ticr_packages(html_text: str, base_url: str = DEFAULT_TICR_URL) -> dict[str, Any]:
    """Vytáhne z HTML stránky TIČR titulek a deterministický seznam odkazů na zkušební sady."""
    title_match = _TITLE_RE.search(html_text or "")
    page_title = _clean_text(title_match.group(1)) if title_match else ""

    seen_urls: set[str] = set()
    packages: list[dict[str, str]] = []
    for href_raw, inner_html, trailing_text in _PACKAGE_LINK_RE.findall(html_text or ""):
        href_clean = href_raw.strip()
        lower_href = href_clean.lower()
        is_package = (
            "/soubor/" in lower_href
            or lower_href.endswith((".zip", ".pdf", ".docx", ".xlsx"))
            or "testove-otazky" in lower_href
        )
        if not is_package:
            continue
        full_url = urljoin(base_url, href_clean)
        if full_url == base_url.rstrip("/") or full_url == base_url:
            continue
        if full_url in seen_urls:
            continue
        seen_urls.add(full_url)
        label = _clean_text(inner_html)
        context = _clean_text(trailing_text)
        packages.append(
            {
                "url": full_url,
                "nazev": label,
                "kontext": context,
            }
        )

    packages.sort(key=lambda item: item["url"])
    canonical_bytes = json.dumps(
        packages, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    ).encode("utf-8")
    packages_sha = hashlib.sha256(canonical_bytes).hexdigest()
    normalized_html = _WS_RE.sub(" ", (html_text or "").strip()).encode("utf-8")
    page_sha = hashlib.sha256(normalized_html).hexdigest()
    return {
        "page_title": page_title,
        "packages": packages,
        "packages_sha256": packages_sha,
        "page_sha256": page_sha,
    }


def fetch_ticr_page(url: str = DEFAULT_TICR_URL, timeout: float = 20.0) -> dict[str, Any]:
    """Načte oficiální stránku TIČR s testovými otázkami (s čistým zachycením síťové chyby)."""
    req = Request(
        url,
        headers={
            "User-Agent": "Polarita-TICR-Mesicni-Kontrola/1.0 (+https://polarita.cz)",
            "Accept": "text/html,application/xhtml+xml;q=0.9,*/*;q=0.8",
        },
    )
    try:
        with urlopen(req, timeout=timeout) as resp:
            status_code = int(getattr(resp, "status", 200) or 200)
            raw_bytes = resp.read()
            charset = resp.headers.get_content_charset() or "utf-8"
            html_text = raw_bytes.decode(charset, errors="replace")
            return {
                "ok": 200 <= status_code < 400,
                "http_status": status_code,
                "html": html_text,
                "error": "",
            }
    except HTTPError as exc:
        return {
            "ok": False,
            "http_status": int(exc.code),
            "html": "",
            "error": f"HTTP {exc.code}: {exc.reason}",
        }
    except (URLError, TimeoutError, OSError) as exc:
        return {
            "ok": False,
            "http_status": 0,
            "html": "",
            "error": str(exc),
        }


def _load_previous_record(state_dir: Path) -> dict[str, Any] | None:
    latest_path = state_dir / "posledni-kontrola.json"
    if not latest_path.is_file():
        return None
    try:
        data = json.loads(latest_path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except (OSError, json.JSONDecodeError):
        return None


def _render_markdown_record(record: dict[str, Any]) -> str:
    lines = [
        f"# Měsíční kontrola zkušebních sad TIČR – {record['datum_kontroly']}",
        "",
        f"- **Datum kontroly:** `{record['datum_kontroly']}` (`{record['cas_utc']}`)",
        f"- **Vlastník kontroly:** `{record['vlastnik']['id']}` {record['vlastnik']['jmeno']} (`{record['vlastnik']['sysid']}`)",
        f"- **Paperclip úkol:** `{record['paperclip_ukol']}`",
        f"- **Zdrojová URL:** {record['zdroj_url']}",
        f"- **HTTP stav:** `{record['http_stav']}`",
        f"- **Výsledek kontroly:** `{record['stav_zmeny']}` (změna detekována: `{'ano' if record['zmena_detekovana'] else 'ne'}`)",
        f"- **SHA-256 otisk sad:** `{record['otisk_sad_sha256']}`",
        f"- **Shrnutí:** {record['shrnuti']}",
        "",
        "## Detekované zkušební sady TIČR",
        "",
    ]
    packages = record.get("detekovane_sady") or []
    if packages:
        lines.append("| Název | Kontext | URL |")
        lines.append("|---|---|---|")
        for pkg in packages:
            nazev = str(pkg.get("nazev") or "").replace("|", "/")
            kontext = str(pkg.get("kontext") or "").replace("|", "/")
            url = str(pkg.get("url") or "")
            lines.append(f"| {nazev} | {kontext} | {url} |")
    else:
        lines.append("_Nebyla načtena žádná zkušební sada (viz HTTP stav / poznámka)._")

    lines.extend(
        [
            "",
            "## Dotčené kurzy a cíle propisu",
            "",
            "- **Kurzy Akademie:** " + ", ".join(f"`{c}`" for c in record["dotcene_kurzy"]),
            "- **Cíle propisu při změně:** " + ", ".join(f"`{t}`" for t in record["propis_cile"]),
            "",
            "## Schválení odborným garantem",
            "",
            f"- **Garant:** `{record['schvaleni_garant']['garant_id']}` ({record['vlastnik']['jmeno']})",
            f"- **Stav schválení:** `{record['schvaleni_garant']['stav']}`",
            f"- **Schváleno dne:** `{record['schvaleni_garant']['schvaleno_dne'] or 'dosud neschváleno'}`",
            f"- **Poznámka garanta:** {record['schvaleni_garant']['poznamka'] or '—'}",
            "",
        ]
    )
    return "\n".join(lines)


def _atomic_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.parent / f".{path.name}.tmp.{os.getpid()}"
    try:
        tmp.write_text(text, encoding="utf-8")
        os.replace(tmp, path)
    finally:
        if tmp.exists():
            tmp.unlink()


def run_monthly_ticr_check(
    *,
    url: str = DEFAULT_TICR_URL,
    state_dir: Path = DEFAULT_STATE_DIR,
    now_utc: datetime | None = None,
    fetcher=fetch_ticr_page,
) -> dict[str, Any]:
    """Provede měsíční kontrolu TIČR, porovná s minulým záznamem a zapíše datovaný JSON i MD protokol."""
    eff_now = (
        now_utc.astimezone(timezone.utc)
        if now_utc is not None and now_utc.tzinfo is not None
        else (now_utc.replace(tzinfo=timezone.utc) if now_utc is not None else datetime.now(timezone.utc))
    )
    check_date = eff_now.strftime("%Y-%m-%d")
    check_utc = eff_now.strftime("%Y-%m-%dT%H:%M:%SZ")

    out_dir = Path(state_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    prev = _load_previous_record(out_dir)

    fetched = fetcher(url)
    fetch_ok = bool(fetched.get("ok"))
    http_status = int(fetched.get("http_status") or 0)
    fetch_error = str(fetched.get("error") or "")

    extracted = (
        extract_ticr_packages(str(fetched.get("html") or ""), base_url=url)
        if fetch_ok
        else {"page_title": "", "packages": [], "packages_sha256": "", "page_sha256": ""}
    )

    prev_sha = str((prev or {}).get("otisk_sad_sha256") or "")
    curr_sha = extracted["packages_sha256"]
    prev_pkgs = {
        str(item.get("url") or "")
        for item in ((prev or {}).get("detekovane_sady") or [])
        if isinstance(item, dict)
    }
    curr_pkgs = {str(item.get("url") or "") for item in extracted["packages"]}

    if not fetch_ok:
        change_status = "fetch_error"
        changed = False
        summary = (
            f"Kontrola zdroje TIČR dne {check_date} selhala při stažení ({fetch_error or 'HTTP ' + str(http_status)}). "
            "Vyžaduje ruční ověření garantem 3404."
        )
    elif not prev or not prev_sha:
        change_status = "initial_baseline"
        changed = False
        summary = (
            f"První datovaný záznam měsíční kontroly TIČR ({check_date}): nalezeno {len(extracted['packages'])} "
            "zkušebních sad EZ. Výchozí otisk uložen k měsíčnímu porovnání."
        )
    elif curr_sha == prev_sha:
        change_status = "unchanged"
        changed = False
        summary = (
            f"Kontrola TIČR dne {check_date} beze změny oproti předchozí kontrole "
            f"({prev.get('datum_kontroly')}); aktivních sad EZ: {len(extracted['packages'])}."
        )
    else:
        change_status = "changed"
        changed = True
        added = sorted(curr_pkgs - prev_pkgs)
        removed = sorted(prev_pkgs - curr_pkgs)
        summary = (
            f"Detekována změna na stránce zkušebních sad TIČR dne {check_date} "
            f"(přidáno: {len(added)}, odebráno: {len(removed)}). "
            "Nutná kontrola garantem 3404 a propis do webu, Moodle a prezenčních archů."
        )

    record: dict[str, Any] = {
        "schema": "polarita.ticr-mesicni-kontrola.v1",
        "ok": fetch_ok,
        "datum_kontroly": check_date,
        "cas_utc": check_utc,
        "vlastnik": dict(OWNER_META),
        "paperclip_ukol": "POL-308",
        "zdroj_url": url,
        "titulek_stranky": extracted["page_title"],
        "http_stav": http_status,
        "chyba_stazeni": fetch_error,
        "stav_zmeny": change_status,
        "zmena_detekovana": changed,
        "predchozi_datum": (prev or {}).get("datum_kontroly"),
        "predchozi_otisk_sad_sha256": prev_sha or None,
        "otisk_sad_sha256": curr_sha,
        "otisk_stranky_sha256": extracted["page_sha256"],
        "pocet_sad": len(extracted["packages"]),
        "detekovane_sady": extracted["packages"],
        "dotcene_kurzy": list(AFFECTED_COURSES),
        "propis_cile": list(PROPAGATION_TARGETS),
        "shrnuti": summary,
        "schvaleni_garant": {
            "garant_id": OWNER_META["id"],
            "garant_jmeno": OWNER_META["jmeno"],
            "stav": "vyzaduje_schvaleni_zmeny" if changed else "ceka_na_overeni_garantem",
            "schvaleno_dne": None,
            "poznamka": "",
        },
    }

    dated_json = out_dir / f"{check_date}-ticr-kontrola.json"
    dated_md = out_dir / f"{check_date}-ticr-kontrola.md"
    latest_json = out_dir / "posledni-kontrola.json"
    history_md = out_dir / "HISTORIE-KONTROL.md"

    record["zaznam_json"] = str(dated_json)
    record["zaznam_md"] = str(dated_md)

    _atomic_write_text(dated_json, json.dumps(record, ensure_ascii=False, indent=2) + "\n")
    _atomic_write_text(dated_md, _render_markdown_record(record))
    _atomic_write_text(latest_json, json.dumps(record, ensure_ascii=False, indent=2) + "\n")

    history_line = (
        f"| `{check_date}` | `{record['stav_zmeny']}` | `{record['pocet_sad']}` | "
        f"`{record['otisk_sad_sha256'][:16] or '—'}` | `{OWNER_META['id']}` | `{dated_md.name}` |"
    )
    if history_md.is_file():
        existing_lines = history_md.read_text(encoding="utf-8").splitlines()
    else:
        existing_lines = [
            "# Historie měsíčních kontrol TIČR (EZ)",
            "",
            "| Datum | Stav | Počet sad | Otisk sad (prefix) | Vlastník | Protokol |",
            "|---|---|---|---|---|---|",
        ]
    filtered = [ln for ln in existing_lines if not ln.startswith(f"| `{check_date}` |")]
    filtered.append(history_line)
    _atomic_write_text(history_md, "\n".join(filtered) + "\n")

    return record


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Měsíční kontrola oficiální banky zkušebních otázek TIČR (EZ)."
    )
    parser.add_argument("--url", default=DEFAULT_TICR_URL, help="Zdrojová URL stránky TIČR.")
    parser.add_argument(
        "--state-dir",
        type=Path,
        default=DEFAULT_STATE_DIR,
        help="Výstupní adresář pro datované JSON/MD záznamy kontrol.",
    )
    parser.add_argument("--json", action="store_true", help="Vypíše výsledný záznam jako JSON.")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)
    record = run_monthly_ticr_check(url=args.url, state_dir=args.state_dir)
    if args.json:
        print(json.dumps(record, ensure_ascii=False, indent=2))
    else:
        print(
            f"TIČR kontrola {record['datum_kontroly']}: {record['stav_zmeny']} "
            f"(sady={record['pocet_sad']}, protokol={record['zaznam_md']})"
        )
    return 0 if record["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
