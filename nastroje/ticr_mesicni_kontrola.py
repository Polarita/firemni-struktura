#!/usr/bin/env python3
"""Měsíční automatizovaná hloubková kontrola oficiální banky zkušebních otázek TIČR (EZ).

Ověří dostupnost a neprázdnost oficiální stránky TIČR s testovými otázkami pro elektrická zařízení,
vytáhne čistý kontext a data platnosti každé sady, vždy stáhne všechny ZIP archivy (i při nezměněné URL),
vypočítá jejich přesný SHA-256, rozbalí vnitřní soubory (EZ1–EZ7), spočítá a zahashuje jednotlivé
otázky (čistý Python stdlib včetně OLE2/MS-DOC čtečky), uchová odděleně poslední úspěšný stav
(`posledni-uspesna-kontrola.json`) a při změně obsahu vytvoří přesný diff a konkrétní úkoly pro garanta 3404.
"""

from __future__ import annotations

import argparse
from collections.abc import Callable
from datetime import datetime, timezone
import hashlib
from html import unescape
import io
import json
import os
from pathlib import Path
import re
import struct
import sys
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import urljoin
from urllib.request import Request, urlopen
import xml.etree.ElementTree as ET
import zipfile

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

# Zachytí odkaz <a> i následný inline/textový kontext (včetně <sup>[ZIP]</sup> - platné do/od ...) až do konce odstavce/buňky.
_PACKAGE_LINK_RE = re.compile(
    r'<a\s+[^>]*href=["\']([^"\']+)["\'][^>]*>(.*?)</a>(.*?)(?=(?:</(?:p|li|div|td|tr|dd|dt|h[1-6])>|<br\b|<a\s|$))',
    re.IGNORECASE | re.DOTALL,
)
_TAG_STRIP_RE = re.compile(r"<[^>]+>")
_WS_RE = re.compile(r"\s+")
_TITLE_RE = re.compile(r"<title[^>]*>(.*?)</title>", re.IGNORECASE | re.DOTALL)
_VALIDITY_DATE_RE = re.compile(
    r"(?:platn[éae]\s+)?\b(od|do)\s+(\d{1,2})\.\s*(\d{1,2})\.\s*(\d{4})\b",
    re.IGNORECASE,
)
_URL_ISO_DATE_RE = re.compile(r"\b(od|do)[-_](\d{4})[-_](\d{2})[-_](\d{2})\b", re.IGNORECASE)
_URL_YEAR_RE = re.compile(r"\b(20\d{2})\b")
_EZ_CODE_RE = re.compile(r"(?:^|[^a-z0-9])(ez\s*[1-9]\d?)(?:[^a-z0-9]|$)", re.IGNORECASE)
_EXPLICIT_Q_RE = re.compile(r"^0*(\d{1,3})(?:\)\s*|[./]\s+)(\S.*)$")
_CITATION_LINE_RE = re.compile(
    r"^(?:\(?příloha\b|\(?zákon\b|\(?nařízení\b|\(?vyhláška\b|\(?nv\b|čl\.|\(\s*[^\w\s]|čsn\b)",
    re.IGNORECASE,
)
_WORD_FIELD_DISPLAY_RE = re.compile(r"\x13[^\x14\x15]*\x14([^\x15]*)\x15")
_WORD_FIELD_EMPTY_RE = re.compile(r"\x13[^\x15]*\x15")


def _clean_text(raw: str) -> str:
    stripped = _TAG_STRIP_RE.sub(" ", raw or "")
    return _WS_RE.sub(" ", unescape(stripped)).strip()


def _format_cz_date(day: int, month: int, year: int) -> str:
    return f"{day}. {month}. {year}"


def _parse_validity_info(trailing_html: str, label: str, url: str) -> dict[str, Any]:
    """Vytáhne čistý kontext platnosti a ISO data (platnost_od / platnost_do) z HTML kontextu nebo URL."""
    cleaned_raw = _clean_text(trailing_html)
    # Odstraň dekorativní štítek [ZIP] / [PDF] a vedoucí pomlčky.
    cleaned = re.sub(r"\[(?:ZIP|PDF|DOCX?|XLSX?)\]", " ", cleaned_raw, flags=re.IGNORECASE)
    cleaned = re.sub(r"^[\s\-–—:|]+", "", cleaned)
    cleaned = _WS_RE.sub(" ", cleaned).strip()

    platnost_od: str | None = None
    platnost_do: str | None = None
    labels: list[str] = []

    for source_text in (cleaned, label):
        for match in _VALIDITY_DATE_RE.finditer(source_text or ""):
            kind = match.group(1).lower()
            day, month, year = int(match.group(2)), int(match.group(3)), int(match.group(4))
            if not (1 <= month <= 12 and 1 <= day <= 31):
                continue
            iso = f"{year:04d}-{month:02d}-{day:02d}"
            pretty = f"{kind} {_format_cz_date(day, month, year)}"
            if kind == "od" and platnost_od is None:
                platnost_od = iso
                labels.append(pretty)
            elif kind == "do" and platnost_do is None:
                platnost_do = iso
                labels.append(pretty)

    if not labels:
        m_url = _URL_ISO_DATE_RE.search(url or "")
        if m_url:
            kind = m_url.group(1).lower()
            year, month, day = int(m_url.group(2)), int(m_url.group(3)), int(m_url.group(4))
            if 1 <= month <= 12 and 1 <= day <= 31:
                iso = f"{year:04d}-{month:02d}-{day:02d}"
                pretty = f"{kind} {_format_cz_date(day, month, year)}"
                if kind == "od":
                    platnost_od = iso
                else:
                    platnost_do = iso
                labels.append(pretty)

    platnost_popisek = ", ".join(labels)
    if platnost_popisek:
        kontext = f"platné {platnost_popisek}"
    elif cleaned:
        kontext = cleaned
        platnost_popisek = cleaned
    else:
        m_yr = _URL_YEAR_RE.search(url or "")
        if m_yr:
            kontext = f"sada {m_yr.group(1)}"
            platnost_popisek = kontext
        else:
            kontext = label or "zkušební sada TIČR"
            platnost_popisek = kontext

    return {
        "kontext": kontext,
        "platnost_popisek": platnost_popisek,
        "platnost_od": platnost_od,
        "platnost_do": platnost_do,
    }


def extract_ticr_packages(html_text: str, base_url: str = DEFAULT_TICR_URL) -> dict[str, Any]:
    """Vytáhne z HTML stránky TIČR titulek a deterministický seznam odkazů na zkušební sady včetně platnosti."""
    title_match = _TITLE_RE.search(html_text or "")
    page_title = _clean_text(title_match.group(1)) if title_match else ""

    seen_urls: set[str] = set()
    packages: list[dict[str, Any]] = []
    for href_raw, inner_html, trailing_html in _PACKAGE_LINK_RE.findall(html_text or ""):
        href_clean = href_raw.strip()
        lower_href = href_clean.lower()
        is_package = (
            "/soubor/" in lower_href
            or lower_href.endswith((".zip", ".pdf", ".docx", ".doc", ".xlsx"))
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
        validity = _parse_validity_info(trailing_html, label, full_url)
        packages.append(
            {
                "url": full_url,
                "nazev": label,
                "kontext": validity["kontext"],
                "platnost_popisek": validity["platnost_popisek"],
                "platnost_od": validity["platnost_od"],
                "platnost_do": validity["platnost_do"],
            }
        )

    packages.sort(key=lambda item: item["url"])
    packages_sha = compute_packages_fingerprint(packages)
    normalized_html = _WS_RE.sub(" ", (html_text or "").strip()).encode("utf-8")
    page_sha = hashlib.sha256(normalized_html).hexdigest()
    return {
        "page_title": page_title,
        "packages": packages,
        "packages_sha256": packages_sha,
        "page_sha256": page_sha,
    }


def compute_packages_fingerprint(packages: list[dict[str, Any]]) -> str:
    """Deterministický SHA-256 otisk zkušebních sad včetně obsahu archivů (ZIP SHA-256 a vnitřních souborů/otázek)."""
    if not packages:
        return ""
    canonical_bytes = json.dumps(
        packages, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    ).encode("utf-8")
    return hashlib.sha256(canonical_bytes).hexdigest()


# --- Čistá Python čtečka MS-DOC (OLE2 + Word Piece Table), DOCX a prostého textu ---------------

def _read_ole2_streams(data: bytes) -> dict[str, bytes]:
    """Čte pojmenované streamy z OLE2 Compound Binary souboru (MS-DOC 97–2003)."""
    if len(data) < 512 or data[:8] != b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1":
        return {}
    sector_shift = struct.unpack_from("<H", data, 30)[0]
    mini_sector_shift = struct.unpack_from("<H", data, 32)[0]
    if sector_shift < 7 or sector_shift > 16 or mini_sector_shift < 4 or mini_sector_shift > sector_shift:
        return {}
    sector_size = 1 << sector_shift
    mini_sector_size = 1 << mini_sector_shift
    first_dir_sec = struct.unpack_from("<I", data, 48)[0]
    mini_cutoff = struct.unpack_from("<I", data, 56)[0]
    first_minifat_sec = struct.unpack_from("<I", data, 60)[0]
    first_difat_sec = struct.unpack_from("<I", data, 68)[0]
    num_difat_sec = struct.unpack_from("<I", data, 72)[0]

    def _read_sec(sid: int) -> bytes:
        off = (sid + 1) * sector_size
        return data[off : off + sector_size]

    difat = list(struct.unpack_from("<109I", data, 76))
    cur = first_difat_sec
    for _ in range(min(num_difat_sec, 1024)):
        if cur >= 0xFFFFFFFA:
            break
        sec = _read_sec(cur)
        if len(sec) < sector_size:
            break
        entries = struct.unpack_from(f"<{sector_size // 4}I", sec, 0)
        difat.extend(entries[:-1])
        cur = entries[-1]

    fat: list[int] = []
    for fsec in difat:
        if fsec >= 0xFFFFFFFA:
            continue
        sec = _read_sec(fsec)
        if len(sec) < sector_size:
            continue
        fat.extend(struct.unpack_from(f"<{sector_size // 4}I", sec, 0))

    def _read_chain(start_sec: int, table: list[int], sec_fn: Callable[[int], bytes]) -> bytes:
        out = bytearray()
        seen: set[int] = set()
        s = start_sec
        while s < 0xFFFFFFFA and s not in seen and s < len(table):
            seen.add(s)
            out.extend(sec_fn(s))
            s = table[s]
        return bytes(out)

    dir_bytes = _read_chain(first_dir_sec, fat, _read_sec)
    minifat: list[int] = []
    if first_minifat_sec < 0xFFFFFFFA:
        mf_bytes = _read_chain(first_minifat_sec, fat, _read_sec)
        if len(mf_bytes) >= 4:
            minifat = list(struct.unpack_from(f"<{len(mf_bytes) // 4}I", mf_bytes, 0))

    entries: list[tuple[int, str, int, int]] = []
    for off in range(0, max(0, len(dir_bytes) - 127), 128):
        name_len = struct.unpack_from("<H", dir_bytes, off + 64)[0]
        obj_type = dir_bytes[off + 66]
        if obj_type == 0 or name_len < 2 or name_len > 64:
            continue
        name = dir_bytes[off : off + name_len - 2].decode("utf-16-le", errors="ignore")
        start_sec = struct.unpack_from("<I", dir_bytes, off + 116)[0]
        size = struct.unpack_from("<Q", dir_bytes, off + 120)[0]
        if sector_size == 512:
            size &= 0xFFFFFFFF
        entries.append((obj_type, name, start_sec, size))

    ministream = b""
    for obj_type, _name, start_sec, size in entries:
        if obj_type == 5:
            ministream = _read_chain(start_sec, fat, _read_sec)[:size]
            break

    def _read_mini_sec(msid: int) -> bytes:
        off = msid * mini_sector_size
        return ministream[off : off + mini_sector_size]

    streams: dict[str, bytes] = {}
    for obj_type, name, start_sec, size in entries:
        if obj_type == 2:
            if size < mini_cutoff and minifat:
                raw = _read_chain(start_sec, minifat, _read_mini_sec)[:size]
            else:
                raw = _read_chain(start_sec, fat, _read_sec)[:size]
            streams[name] = raw
    return streams


def _extract_msdoc_text(data: bytes) -> str:
    """Extrahuje text z binárního MS-DOC souboru přes Word FIB + CLX Piece Table."""
    streams = _read_ole2_streams(data)
    wdoc = streams.get("WordDocument")
    if not wdoc or len(wdoc) < 0x200:
        return ""
    flags = struct.unpack_from("<H", wdoc, 0x0A)[0]
    table_stream = streams.get("1Table" if (flags & 0x0200) else "0Table")
    if not table_stream:
        return ""
    fc_clx, lcb_clx = struct.unpack_from("<II", wdoc, 0x01A2)
    if lcb_clx == 0 or fc_clx + lcb_clx > len(table_stream):
        return ""
    clx = table_stream[fc_clx : fc_clx + lcb_clx]
    pos = 0
    while pos < len(clx):
        clxt = clx[pos]
        if clxt == 1:  # Prc
            if pos + 3 > len(clx):
                break
            cb = struct.unpack_from("<h", clx, pos + 1)[0]
            pos += 3 + max(0, cb)
        elif clxt == 2:  # Pcdt
            if pos + 5 > len(clx):
                break
            lcb = struct.unpack_from("<I", clx, pos + 1)[0]
            plc = clx[pos + 5 : pos + 5 + lcb]
            if len(plc) < 16:
                break
            n = (len(plc) - 4) // 12
            cps = struct.unpack_from(f"<{n + 1}I", plc, 0)
            pieces: list[str] = []
            for i in range(n):
                pcd_off = (n + 1) * 4 + i * 8
                if pcd_off + 6 > len(plc):
                    break
                fc_raw = struct.unpack_from("<I", plc, pcd_off + 2)[0]
                cp_len = max(0, cps[i + 1] - cps[i])
                if fc_raw & 0x40000000:
                    fc = (fc_raw & 0x3FFFFFFF) // 2
                    pieces.append(wdoc[fc : fc + cp_len].decode("cp1250", errors="replace"))
                else:
                    fc = fc_raw & 0x3FFFFFFF
                    pieces.append(wdoc[fc : fc + cp_len * 2].decode("utf-16-le", errors="replace"))
            return "".join(pieces)
        else:
            break
    return ""


def _extract_docx_text(data: bytes) -> str:
    """Extrahuje text odstavců z DOCX (OOXML)."""
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as zf:
            xml_bytes = zf.read("word/document.xml")
    except (zipfile.BadZipFile, KeyError, OSError):
        return ""
    try:
        root = ET.fromstring(xml_bytes)
    except ET.ParseError:
        return ""
    lines: list[str] = []
    for p in root.iter():
        if p.tag.endswith("}p") or p.tag == "p":
            parts = [el.text for el in p.iter() if (el.tag.endswith("}t") or el.tag == "t") and el.text]
            joined = "".join(parts).strip()
            if joined:
                lines.append(joined)
    return "\n".join(lines)


def extract_member_text(filename: str, data: bytes) -> str:
    """Extrahuje čitelný text z člena ZIP archivu (.doc, .docx, .txt, .md, .html)."""
    lower = filename.lower()
    if data[:8] == b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1" or lower.endswith(".doc"):
        text = _extract_msdoc_text(data)
        if text:
            return text
    if lower.endswith(".docx") or (data[:2] == b"PK" and not lower.endswith(".doc")):
        text = _extract_docx_text(data)
        if text:
            return text
    for enc in ("utf-8", "cp1250", "latin-1"):
        try:
            decoded = data.decode(enc)
            if lower.endswith((".html", ".htm")):
                decoded = _TAG_STRIP_RE.sub("\n", decoded)
                decoded = unescape(decoded)
            return decoded
        except UnicodeDecodeError:
            continue
    return ""


def extract_numbered_questions(raw_text: str) -> dict[str, str]:
    """Vytáhne číslované otázky a vrátí mapu {cislo_otazky: sha256_prefix_16}.

    Podporuje:
    - explicitní číslování ``1)``, ``01)``, ``1.``, ``34/``,
    - automatické číslování Wordu (otázky bez textového čísla před prvním explicitním číslem, např. EZ4 č. 1–12,
      nebo celý dokument s automatickým číslováním).
    """
    cleaned = _WORD_FIELD_DISPLAY_RE.sub(r"\1", raw_text or "")
    cleaned = _WORD_FIELD_EMPTY_RE.sub("", cleaned)
    paras = [_WS_RE.sub(" ", p).strip() for p in re.split(r"[\r\n\x07\x0b\x0c]+", cleaned)]
    paras = [p for p in paras if p]
    if not paras:
        return {}

    explicit_positions: list[tuple[int, int]] = []
    for idx, para in enumerate(paras):
        m = _EXPLICIT_Q_RE.match(para)
        if m:
            qnum = int(m.group(1))
            if 1 <= qnum <= 999:
                explicit_positions.append((idx, qnum))

    question_blocks: dict[int, list[str]] = {}

    if explicit_positions:
        first_idx, first_num = explicit_positions[0]
        # Případné otázky číslované Word listem před prvním explicitním číslem (např. EZ4: 1..12 před '13)').
        if first_num > 1 and first_idx > 0:
            prefix_paras = paras[:first_idx]
            unnumbered: list[list[str]] = []
            pending_intro: list[str] = []
            for p_idx, para in enumerate(prefix_paras):
                if p_idx == 0 and "?" not in para and len(para) < 120:
                    # Titulek souboru (např. 'EZRTB4 LPS bez nebezpečí výbuchu')
                    continue
                if "?" in para:
                    block = [*pending_intro, para]
                    pending_intro = []
                    unnumbered.append(block)
                elif _CITATION_LINE_RE.match(para):
                    if unnumbered:
                        unnumbered[-1].append(para)
                else:
                    # Úvodní věta k následující otázce nebo pokračování.
                    if unnumbered and len(unnumbered[-1]) == 1 and not unnumbered[-1][0].endswith("?"):
                        unnumbered[-1].append(para)
                    else:
                        pending_intro.append(para)
            for idx_u, blk in enumerate(unnumbered, start=1):
                if idx_u < first_num:
                    question_blocks[idx_u] = blk

        for pos_i, (start_idx, qnum) in enumerate(explicit_positions):
            end_idx = explicit_positions[pos_i + 1][0] if (pos_i + 1) < len(explicit_positions) else len(paras)
            body_lines = list(paras[start_idx:end_idx])
            question_blocks[qnum] = body_lines
    else:
        # Celý dokument používá automatické číslování Wordu (bez literálních čísel v textu).
        unnumbered_all: list[list[str]] = []
        pending_intro = []
        for p_idx, para in enumerate(paras):
            if p_idx <= 1 and "?" not in para and len(para) < 120 and not unnumbered_all:
                continue
            if "?" in para:
                block = [*pending_intro, para]
                pending_intro = []
                unnumbered_all.append(block)
            elif _CITATION_LINE_RE.match(para):
                if unnumbered_all:
                    unnumbered_all[-1].append(para)
            else:
                pending_intro.append(para)
        for idx_u, blk in enumerate(unnumbered_all, start=1):
            question_blocks[idx_u] = blk

    hashes: dict[str, str] = {}
    for qnum in sorted(question_blocks):
        norm_block = _WS_RE.sub(" ", " ".join(question_blocks[qnum])).strip()
        hashes[str(qnum)] = hashlib.sha256(norm_block.encode("utf-8")).hexdigest()[:16]
    return hashes


def _detect_ez_code(filename: str) -> str:
    base = Path(filename).name
    m = _EZ_CODE_RE.search(base)
    if m:
        return re.sub(r"\s+", "", m.group(1)).upper()
    return Path(base).stem.upper()


def _ez_sort_key(item: dict[str, Any]) -> tuple[int, str]:
    code = str(item.get("sada_kod") or "")
    m = re.fullmatch(r"EZ(\d+)", code)
    if m:
        return (int(m.group(1)), str(item.get("soubor") or ""))
    return (9999, str(item.get("soubor") or ""))


def inspect_ticr_zip_bytes(zip_bytes: bytes) -> dict[str, Any]:
    """Vypočte SHA-256 ZIP archivu a hloubkově zkontroluje všechny vnitřní soubory (EZ1–EZ7) a otázky."""
    if not zip_bytes:
        raise ValueError("Stažený archiv TIČR je prázdný (0 bajtů).")
    zip_sha256 = hashlib.sha256(zip_bytes).hexdigest()
    try:
        zf = zipfile.ZipFile(io.BytesIO(zip_bytes))
    except zipfile.BadZipFile as exc:
        raise ValueError(f"Stažený soubor není platný ZIP archiv: {exc}") from exc

    files: list[dict[str, Any]] = []
    with zf:
        for info in zf.infolist():
            if info.is_dir():
                continue
            member_name = info.filename
            base_name = Path(member_name).name
            if not base_name or base_name.startswith(".") or "__MACOSX" in member_name:
                continue
            member_bytes = zf.read(member_name)
            member_sha = hashlib.sha256(member_bytes).hexdigest()
            member_text = extract_member_text(member_name, member_bytes)
            q_hashes = extract_numbered_questions(member_text)
            files.append(
                {
                    "soubor": base_name,
                    "cesta_v_zip": member_name,
                    "sada_kod": _detect_ez_code(base_name),
                    "sha256": member_sha,
                    "velikost_b": len(member_bytes),
                    "otazky_pocet": len(q_hashes),
                    "otazky_otisky": q_hashes,
                }
            )

    if not files:
        raise ValueError("ZIP archiv TIČR neobsahuje žádné soubory s otázkami.")

    files.sort(key=_ez_sort_key)
    total_questions = sum(int(f["otazky_pocet"]) for f in files)
    ez_files = [f for f in files if re.fullmatch(r"EZ\d+", str(f.get("sada_kod") or ""))]
    empty_ez_files = [str(f.get("sada_kod") or f.get("soubor")) for f in ez_files if int(f.get("otazky_pocet") or 0) <= 0]
    ez_with_questions = [f for f in ez_files if int(f.get("otazky_pocet") or 0) > 0]

    if total_questions <= 0:
        raise ValueError(
            "ZIP archiv TIČR neobsahuje žádné testové otázky (0 otázek — pravděpodobně pouze oznámení nebo neúplný archiv)."
        )
    if not ez_with_questions:
        raise ValueError(
            "ZIP archiv TIČR neobsahuje žádnou platnou část zkušební sady EZ s otázkami "
            "(archiv obsahuje jen doprovodné/oznamovací soubory bez sady EZ)."
        )
    if empty_ez_files:
        raise ValueError(
            f"ZIP archiv TIČR obsahuje prázdné části sady bez otázek (0 otázek): {', '.join(empty_ez_files)}."
        )

    return {
        "zip_sha256": zip_sha256,
        "velikost_b": len(zip_bytes),
        "pocet_souboru": len(files),
        "celkem_otazek": total_questions,
        "soubory": files,
    }


def fetch_ticr_page(url: str = DEFAULT_TICR_URL, timeout: float = 20.0) -> dict[str, Any]:
    """Načte oficiální stránku TIČR s testovými otázkami (s čistým zachycením síťové chyby)."""
    req = Request(
        url,
        headers={
            "User-Agent": "Polarita-TICR-Mesicni-Kontrola/2.0 (+https://polarita.cz)",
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


def fetch_ticr_archive(url: str, timeout: float = 30.0) -> dict[str, Any]:
    """Stáhne binární ZIP archiv zkušebních otázek TIČR ze zadané URL."""
    req = Request(
        url,
        headers={
            "User-Agent": "Polarita-TICR-Mesicni-Kontrola/2.0 (+https://polarita.cz)",
            "Accept": "application/zip,application/octet-stream,*/*;q=0.8",
        },
    )
    try:
        with urlopen(req, timeout=timeout) as resp:
            status_code = int(getattr(resp, "status", 200) or 200)
            raw_bytes = resp.read()
            if not (200 <= status_code < 400):
                return {
                    "ok": False,
                    "http_status": status_code,
                    "content": b"",
                    "error": f"HTTP {status_code}",
                }
            if not raw_bytes:
                return {
                    "ok": False,
                    "http_status": status_code,
                    "content": b"",
                    "error": "Prázdná odpověď při stahování archivu (0 bajtů).",
                }
            return {
                "ok": True,
                "http_status": status_code,
                "content": raw_bytes,
                "error": "",
            }
    except HTTPError as exc:
        return {
            "ok": False,
            "http_status": int(exc.code),
            "content": b"",
            "error": f"HTTP {exc.code}: {exc.reason}",
        }
    except (URLError, TimeoutError, OSError) as exc:
        return {
            "ok": False,
            "http_status": 0,
            "content": b"",
            "error": str(exc),
        }


def _load_json_file(path: Path) -> dict[str, Any] | None:
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except (OSError, json.JSONDecodeError):
        return None


def _load_last_good_record(state_dir: Path) -> dict[str, Any] | None:
    """Načte poslední úspěšný výchozí stav (nikdy neztratí baseline po výpadku ani prázdné stránce)."""
    good_path = state_dir / "posledni-uspesna-kontrola.json"
    good = _load_json_file(good_path)
    if good and good.get("ok") is True and str(good.get("otisk_sad_sha256") or "").strip():
        return good

    latest = _load_json_file(state_dir / "posledni-kontrola.json")
    if latest:
        embedded = latest.get("posledni_uspesny_stav")
        if isinstance(embedded, dict) and str(embedded.get("otisk_sad_sha256") or "").strip():
            return embedded
        if latest.get("ok") is True and str(latest.get("otisk_sad_sha256") or "").strip():
            return latest
    return None


def _diff_package_contents(
    prev_packages: list[dict[str, Any]],
    curr_packages: list[dict[str, Any]],
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Spočítá přesný diff sad, souborů i čísel otázek a vygeneruje konkrétní úkoly pro garanta 3404."""
    prev_by_url = {str(p.get("url") or ""): p for p in prev_packages if isinstance(p, dict) and p.get("url")}
    curr_by_url = {str(p.get("url") or ""): p for p in curr_packages if isinstance(p, dict) and p.get("url")}

    added_urls = sorted(set(curr_by_url) - set(prev_by_url))
    removed_urls = sorted(set(prev_by_url) - set(curr_by_url))
    common_urls = sorted(set(curr_by_url) & set(prev_by_url))

    changed_archives: list[dict[str, Any]] = []
    garant_tasks: list[dict[str, Any]] = []

    for u in added_urls:
        pkg = curr_by_url[u]
        garant_tasks.append(
            {
                "garant_id": OWNER_META["id"],
                "garant_jmeno": OWNER_META["jmeno"],
                "typ": "nova_sada",
                "url": u,
                "kontext": pkg.get("kontext") or "",
                "zip_sha256": pkg.get("zip_sha256") or "",
                "popis": (
                    f"Prověřit nově zveřejněnou sadu TIČR ({pkg.get('kontext') or u}, "
                    f"souborů: {pkg.get('pocet_souboru', 0)}, otázek: {pkg.get('celkem_otazek', 0)}) "
                    "a rozhodnout o propisu do webu, Moodle a prezenčních archů."
                ),
            }
        )

    for u in removed_urls:
        prev_pkg = prev_by_url[u]
        garant_tasks.append(
            {
                "garant_id": OWNER_META["id"],
                "garant_jmeno": OWNER_META["jmeno"],
                "typ": "odebrana_sada",
                "url": u,
                "kontext": prev_pkg.get("kontext") or "",
                "popis": (
                    f"Sada TIČR ({prev_pkg.get('kontext') or u}) zmizela ze zdrojové stránky; "
                    "ověřit platnost navazujících kurzů a archivovat stav."
                ),
            }
        )

    for u in common_urls:
        prev_p = prev_by_url[u]
        curr_p = curr_by_url[u]
        prev_zip_sha = str(prev_p.get("zip_sha256") or "")
        curr_zip_sha = str(curr_p.get("zip_sha256") or "")
        meta_changed = (
            str(prev_p.get("kontext") or "") != str(curr_p.get("kontext") or "")
            or str(prev_p.get("nazev") or "") != str(curr_p.get("nazev") or "")
            or prev_p.get("platnost_od") != curr_p.get("platnost_od")
            or prev_p.get("platnost_do") != curr_p.get("platnost_do")
        )
        zip_changed = prev_zip_sha != curr_zip_sha

        prev_files_map: dict[str, dict[str, Any]] = {}
        for f in prev_p.get("soubory") or []:
            if isinstance(f, dict):
                key = str(f.get("sada_kod") or f.get("soubor") or "")
                if key:
                    prev_files_map[key] = f
        curr_files_map: dict[str, dict[str, Any]] = {}
        for f in curr_p.get("soubory") or []:
            if isinstance(f, dict):
                key = str(f.get("sada_kod") or f.get("soubor") or "")
                if key:
                    curr_files_map[key] = f

        added_files: list[dict[str, Any]] = []
        removed_files: list[dict[str, Any]] = []
        modified_files: list[dict[str, Any]] = []

        for fkey in sorted(set(curr_files_map) - set(prev_files_map)):
            cf = curr_files_map[fkey]
            q_nums = sorted(int(k) for k in (cf.get("otazky_otisky") or {}).keys() if str(k).isdigit())
            added_files.append(
                {
                    "sada_kod": cf.get("sada_kod"),
                    "soubor": cf.get("soubor"),
                    "sha256": cf.get("sha256"),
                    "otazky_pocet": cf.get("otazky_pocet", 0),
                    "pridane_otazky": q_nums,
                }
            )
            garant_tasks.append(
                {
                    "garant_id": OWNER_META["id"],
                    "garant_jmeno": OWNER_META["jmeno"],
                    "typ": "novy_soubor_v_zip",
                    "url": u,
                    "sada_kod": cf.get("sada_kod"),
                    "soubor": cf.get("soubor"),
                    "otazky_cisla": q_nums,
                    "popis": (
                        f"V archivu {curr_p.get('kontext') or u} přibyl soubor {cf.get('soubor')} "
                        f"({cf.get('sada_kod')}, {cf.get('otazky_pocet', 0)} otázek)."
                    ),
                }
            )

        for fkey in sorted(set(prev_files_map) - set(curr_files_map)):
            pf = prev_files_map[fkey]
            q_nums = sorted(int(k) for k in (pf.get("otazky_otisky") or {}).keys() if str(k).isdigit())
            removed_files.append(
                {
                    "sada_kod": pf.get("sada_kod"),
                    "soubor": pf.get("soubor"),
                    "sha256": pf.get("sha256"),
                    "otazky_pocet": pf.get("otazky_pocet", 0),
                    "odebrane_otazky": q_nums,
                }
            )
            garant_tasks.append(
                {
                    "garant_id": OWNER_META["id"],
                    "garant_jmeno": OWNER_META["jmeno"],
                    "typ": "odebrany_soubor_v_zip",
                    "url": u,
                    "sada_kod": pf.get("sada_kod"),
                    "soubor": pf.get("soubor"),
                    "otazky_cisla": q_nums,
                    "popis": (
                        f"Z archivu {curr_p.get('kontext') or u} byl odebrán soubor {pf.get('soubor')} "
                        f"({pf.get('sada_kod')})."
                    ),
                }
            )

        for fkey in sorted(set(curr_files_map) & set(prev_files_map)):
            pf = prev_files_map[fkey]
            cf = curr_files_map[fkey]
            if str(pf.get("sha256") or "") == str(cf.get("sha256") or "") and pf.get("otazky_otisky") == cf.get("otazky_otisky"):
                continue
            prev_q = {str(k): str(v) for k, v in (pf.get("otazky_otisky") or {}).items()}
            curr_q = {str(k): str(v) for k, v in (cf.get("otazky_otisky") or {}).items()}
            added_q = sorted(int(k) for k in (set(curr_q) - set(prev_q)) if k.isdigit())
            removed_q = sorted(int(k) for k in (set(prev_q) - set(curr_q)) if k.isdigit())
            changed_q = sorted(
                int(k) for k in (set(curr_q) & set(prev_q)) if k.isdigit() and curr_q[k] != prev_q[k]
            )
            modified_files.append(
                {
                    "sada_kod": cf.get("sada_kod"),
                    "soubor": cf.get("soubor"),
                    "predchozi_soubor": pf.get("soubor"),
                    "predchozi_sha256": pf.get("sha256"),
                    "novy_sha256": cf.get("sha256"),
                    "predchozi_otazky_pocet": pf.get("otazky_pocet", 0),
                    "novy_otazky_pocet": cf.get("otazky_pocet", 0),
                    "pridane_otazky": added_q,
                    "odebrane_otazky": removed_q,
                    "zmenene_otazky": changed_q,
                }
            )
            parts: list[str] = []
            if changed_q:
                parts.append("změněné otázky č. " + ", ".join(str(x) for x in changed_q))
            if added_q:
                parts.append("přidané otázky č. " + ", ".join(str(x) for x in added_q))
            if removed_q:
                parts.append("odebrané otázky č. " + ", ".join(str(x) for x in removed_q))
            detail_str = "; ".join(parts) if parts else "změna binárního obsahu souboru"
            garant_tasks.append(
                {
                    "garant_id": OWNER_META["id"],
                    "garant_jmeno": OWNER_META["jmeno"],
                    "typ": "zmena_otazek_v_zip",
                    "url": u,
                    "sada_kod": cf.get("sada_kod"),
                    "soubor": cf.get("soubor"),
                    "pridane_otazky": added_q,
                    "odebrane_otazky": removed_q,
                    "zmenene_otazky": changed_q,
                    "popis": (
                        f"Zkontrolovat {cf.get('sada_kod')} ({cf.get('soubor')}) v archivu "
                        f"'{curr_p.get('kontext') or u}': {detail_str}. "
                        "Schválit a promítnout do webu, Moodle a prezenčních archů."
                    ),
                }
            )

        if zip_changed or meta_changed or added_files or removed_files or modified_files:
            changed_archives.append(
                {
                    "url": u,
                    "kontext": curr_p.get("kontext") or "",
                    "predchozi_kontext": prev_p.get("kontext") or "",
                    "zip_zmenen": zip_changed,
                    "predchozi_zip_sha256": prev_zip_sha,
                    "novy_zip_sha256": curr_zip_sha,
                    "pridane_soubory": added_files,
                    "odebrane_soubory": removed_files,
                    "zmenene_soubory": modified_files,
                }
            )
            if zip_changed and not (added_files or removed_files or modified_files):
                garant_tasks.append(
                    {
                        "garant_id": OWNER_META["id"],
                        "garant_jmeno": OWNER_META["jmeno"],
                        "typ": "zmena_archivu_sha256",
                        "url": u,
                        "popis": (
                            f"Změnil se SHA-256 archivu na stejné URL {u} "
                            f"({prev_zip_sha[:12]} -> {curr_zip_sha[:12]}); ověřit obsah garantem 3404."
                        ),
                    }
                )

    diff_detail = {
        "pridane_sady": added_urls,
        "odebrane_sady": removed_urls,
        "zmenene_sady": changed_archives,
    }
    return diff_detail, garant_tasks


def _render_markdown_record(record: dict[str, Any]) -> str:
    lines = [
        f"# Měsíční kontrola zkušebních sad TIČR – {record['datum_kontroly']}",
        "",
        f"- **Datum kontroly:** `{record['datum_kontroly']}` (`{record['cas_utc']}`)",
        f"- **Vlastník kontroly:** `{record['vlastnik']['id']}` {record['vlastnik']['jmeno']} (`{record['vlastnik']['sysid']}`)",
        f"- **Paperclip úkol:** `{record['paperclip_ukol']}`",
        f"- **Zdrojová URL:** {record['zdroj_url']}",
        f"- **HTTP stav:** `{record['http_stav']}`",
        f"- **Výsledek kontroly:** `{record['stav_zmeny']}` (ok: `{'ano' if record['ok'] else 'ne'}`, změna detekována: `{'ano' if record['zmena_detekovana'] else 'ne'}`)",
        f"- **SHA-256 otisk sad (včetně obsahu ZIP):** `{record['otisk_sad_sha256'] or '—'}`",
        f"- **Porovnáno proti poslednímu úspěšnému stavu:** `{record.get('predchozi_datum') or '—'}` (`{(record.get('predchozi_otisk_sad_sha256') or '—')[:16]}`)",
        f"- **Shrnutí:** {record['shrnuti']}",
        "",
        "## Detekované zkušební sady TIČR",
        "",
    ]
    packages = record.get("detekovane_sady") or []
    if packages:
        lines.append("| Název | Platnost / kontext | ZIP SHA-256 (prefix) | Soubory | Otázky | URL |")
        lines.append("|---|---|---|---:|---:|---|")
        for pkg in packages:
            nazev = str(pkg.get("nazev") or "").replace("|", "/")
            kontext = str(pkg.get("kontext") or "").replace("|", "/")
            zsha = str(pkg.get("zip_sha256") or "")[:16] or "—"
            fcount = pkg.get("pocet_souboru", 0)
            qcount = pkg.get("celkem_otazek", 0)
            url = str(pkg.get("url") or "")
            lines.append(f"| {nazev} | {kontext} | `{zsha}` | {fcount} | {qcount} | {url} |")

        for pkg in packages:
            soubory = pkg.get("soubory") or []
            if soubory:
                lines.append("")
                lines.append(f"### Obsah archivu: {pkg.get('kontext') or pkg.get('url')} (`{str(pkg.get('zip_sha256') or '')[:16]}`)")
                lines.append("")
                lines.append("| Kód | Soubor | Počet otázek | SHA-256 (prefix) |")
                lines.append("|---|---|---:|---|")
                for sf in soubory:
                    lines.append(
                        f"| `{sf.get('sada_kod')}` | `{sf.get('soubor')}` | {sf.get('otazky_pocet', 0)} | `{str(sf.get('sha256') or '')[:16]}` |"
                    )
    else:
        lines.append("_Nebyla načtena žádná platná zkušební sada (viz HTTP stav / chyba stažení)._")

    tasks = record.get("ukoly_pro_garanta") or []
    if tasks:
        lines.extend(["", "## Konkrétní úkoly pro garanta 3404", ""])
        for idx, t in enumerate(tasks, start=1):
            lines.append(f"{idx}. **{t.get('typ')}**: {t.get('popis')}")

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


def _load_open_garant_tasks(state_dir: Path, prev_good: dict[str, Any] | None = None) -> list[dict[str, Any]]:
    """Načte všechny dosud neuzavřené úkoly pro garanta 3404, aby přežily opakované běhy téhož i dalších dnů."""
    open_path = state_dir / "otevrene-ukoly-garanta.json"
    raw = _load_json_file(open_path)
    candidates: list[dict[str, Any]] = []
    if raw and isinstance(raw.get("ukoly"), list):
        candidates = [t for t in raw["ukoly"] if isinstance(t, dict)]
    else:
        for fallback_doc in (_load_json_file(state_dir / "posledni-kontrola.json"), prev_good):
            if not isinstance(fallback_doc, dict):
                continue
            schv = fallback_doc.get("schvaleni_garant") if isinstance(fallback_doc.get("schvaleni_garant"), dict) else {}
            if schv.get("stav") in {"schvaleno", "uzavreny"} or schv.get("schvaleno_dne"):
                continue
            raw_tasks = fallback_doc.get("otevrene_ukoly_garanta") or fallback_doc.get("ukoly_pro_garanta")
            if isinstance(raw_tasks, list) and raw_tasks:
                candidates = [t for t in raw_tasks if isinstance(t, dict)]
                break
    return [
        dict(t)
        for t in candidates
        if str(t.get("stav") or "otevreny").strip().lower() not in {"uzavreny", "uzavreno", "schvaleno", "closed"}
    ]


def _task_fingerprint(task: dict[str, Any]) -> str:
    if task.get("ukol_id"):
        return str(task["ukol_id"])
    core = {
        "typ": str(task.get("typ") or ""),
        "url": str(task.get("url") or ""),
        "sada_kod": str(task.get("sada_kod") or ""),
        "soubor": str(task.get("soubor") or ""),
        "popis": str(task.get("popis") or ""),
    }
    return "TICR-" + hashlib.sha256(
        json.dumps(core, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()[:12].upper()


def _merge_open_garant_tasks(
    existing_open: list[dict[str, Any]],
    new_tasks: list[dict[str, Any]],
    *,
    check_date: str,
    check_utc: str,
) -> list[dict[str, Any]]:
    merged: list[dict[str, Any]] = []
    seen: set[str] = set()
    for t in existing_open:
        t_copy = dict(t)
        tid = _task_fingerprint(t_copy)
        t_copy["ukol_id"] = tid
        t_copy.setdefault("stav", "otevreny")
        if tid not in seen:
            seen.add(tid)
            merged.append(t_copy)
    for t in new_tasks:
        t_copy = dict(t)
        tid = _task_fingerprint(t_copy)
        t_copy["ukol_id"] = tid
        t_copy["stav"] = "otevreny"
        t_copy.setdefault("datum_detekce", check_date)
        t_copy.setdefault("cas_detekce_utc", check_utc)
        if tid not in seen:
            seen.add(tid)
            merged.append(t_copy)
    return merged


def close_garant_tasks(
    state_dir: Path,
    *,
    task_ids: list[str] | None = None,
    note: str = "",
    approved_by: str = OWNER_META["id"],
    now_utc: datetime | None = None,
) -> dict[str, Any]:
    """Explicitně uzavře schválené úkoly pro garanta 3404 v `otevrene-ukoly-garanta.json`."""
    eff_now = (
        now_utc.astimezone(timezone.utc)
        if now_utc is not None and now_utc.tzinfo is not None
        else (now_utc.replace(tzinfo=timezone.utc) if now_utc is not None else datetime.now(timezone.utc))
    )
    closed_utc = eff_now.strftime("%Y-%m-%dT%H:%M:%SZ")
    out_dir = Path(state_dir)
    open_path = out_dir / "otevrene-ukoly-garanta.json"
    existing = _load_open_garant_tasks(out_dir)
    target_set = {str(x).strip() for x in task_ids} if task_ids is not None else None
    remaining: list[dict[str, Any]] = []
    closed_count = 0
    for t in existing:
        tid = _task_fingerprint(t)
        if target_set is None or tid in target_set:
            closed_count += 1
        else:
            remaining.append(t)
    payload = {
        "schema": "polarita.ticr-otevrene-ukoly.v1",
        "aktualizovano_utc": closed_utc,
        "naposledy_uzavrel": approved_by,
        "poznamka": note,
        "otevrenych_celkem": len(remaining),
        "ukoly": remaining,
    }
    _atomic_write_text(open_path, json.dumps(payload, ensure_ascii=False, indent=2) + "\n")
    return {"closed_count": closed_count, "remaining_count": len(remaining), "remaining": remaining}


def _allocate_run_id(out_dir: Path, eff_now: datetime) -> str:
    """Vygeneruje jedinečný identifikátor běhu s časovým razítkem (nikdy nepřepíše předchozí běh téhož dne)."""
    base = eff_now.strftime("%Y-%m-%dT%H%M%SZ")
    candidate = base
    seq = 2
    while (out_dir / f"{candidate}-ticr-kontrola.json").exists() or (out_dir / f"{candidate}-ticr-kontrola.md").exists():
        candidate = f"{base}-{seq:02d}"
        seq += 1
    return candidate


def _extract_ez_codes_from_pkg(pkg: dict[str, Any]) -> set[str]:
    codes: set[str] = set()
    for sf in pkg.get("soubory") or []:
        if not isinstance(sf, dict):
            continue
        code = str(sf.get("sada_kod") or "")
        if re.fullmatch(r"EZ\d+", code) and int(sf.get("otazky_pocet") or 0) > 0:
            codes.add(code)
    return codes


def _extract_ez_counts_from_pkg(pkg: dict[str, Any]) -> dict[str, int]:
    counts: dict[str, int] = {}
    for sf in pkg.get("soubory") or []:
        if not isinstance(sf, dict):
            continue
        code = str(sf.get("sada_kod") or "")
        if re.fullmatch(r"EZ\d+", code):
            counts[code] = int(sf.get("otazky_pocet") or 0)
    return counts


def _match_prev_package_for_integrity(
    curr_pkg: dict[str, Any],
    prev_packages: list[dict[str, Any]],
) -> dict[str, Any] | None:
    """Najde odpovídající předchozí schválenou sadu podle URL, nebo podle edice (platnost_od/platnost_do) i po změně URL."""
    curr_url = str(curr_pkg.get("url") or "")
    for p in prev_packages:
        if isinstance(p, dict) and str(p.get("url") or "") == curr_url:
            return p
    curr_from = curr_pkg.get("platnost_od")
    curr_to = curr_pkg.get("platnost_do")
    if curr_from or curr_to:
        for p in prev_packages:
            if not isinstance(p, dict):
                continue
            if curr_from and p.get("platnost_od") == curr_from:
                return p
            if curr_to and p.get("platnost_do") == curr_to:
                return p
    if len(prev_packages) == 1 and isinstance(prev_packages[0], dict):
        return prev_packages[0]
    return None


MIN_QUESTIONS_PER_FULL_EZ_PART = 20
MIN_TOTAL_RATIO_VS_APPROVED = 0.50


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
    fetcher: Callable[[str], dict[str, Any]] = fetch_ticr_page,
    archive_fetcher: Callable[[str], dict[str, Any]] | None = None,
    download_archives: bool | None = None,
) -> dict[str, Any]:
    """Provede hloubkovou měsíční kontrolu TIČR, stáhne ZIPy, porovná s posledním úspěšným stavem a zapíše protokol."""
    eff_now = (
        now_utc.astimezone(timezone.utc)
        if now_utc is not None and now_utc.tzinfo is not None
        else (now_utc.replace(tzinfo=timezone.utc) if now_utc is not None else datetime.now(timezone.utc))
    )
    check_date = eff_now.strftime("%Y-%m-%d")
    check_utc = eff_now.strftime("%Y-%m-%dT%H:%M:%SZ")

    out_dir = Path(state_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    prev_good = _load_last_good_record(out_dir)
    existing_open_tasks = _load_open_garant_tasks(out_dir, prev_good)
    run_id = _allocate_run_id(out_dir, eff_now)

    fetched = fetcher(url)
    fetch_ok = bool(fetched.get("ok"))
    http_status = int(fetched.get("http_status") or 0)
    fetch_error = str(fetched.get("error") or "")
    html_raw = str(fetched.get("html") or "")

    if download_archives is None:
        should_download_archives = (archive_fetcher is not None) or (fetcher is fetch_ticr_page)
    else:
        should_download_archives = bool(download_archives)
    eff_archive_fetcher = archive_fetcher or fetch_ticr_archive

    extracted = (
        extract_ticr_packages(html_raw, base_url=url)
        if fetch_ok
        else {"page_title": "", "packages": [], "packages_sha256": "", "page_sha256": ""}
    )

    check_ok = fetch_ok
    failure_kind: str | None = None if fetch_ok else "fetch_error"

    # Prázdná stránka HTTP 200 nebo 0 nalezených zkušebních archivů je TVRDÉ selhání kontroly!
    if check_ok:
        if not html_raw.strip() or len(extracted["packages"]) == 0:
            check_ok = False
            failure_kind = "empty_or_invalid_page"
            fetch_error = (
                f"Stránka TIČR vrátila HTTP {http_status}, ale je prázdná nebo neobsahuje žádný platný odkaz "
                "na zkušební archiv TIČR."
            )

    # Stáhni a hloubkově prověř každý ZIP archiv (vždy, i když se URL nezměnila!).
    if check_ok and should_download_archives:
        archive_errors: list[str] = []
        enriched_packages: list[dict[str, Any]] = []
        for pkg in extracted["packages"]:
            pkg_copy = dict(pkg)
            pkg_url = str(pkg_copy["url"])
            arc_res = eff_archive_fetcher(pkg_url)
            if not arc_res.get("ok"):
                archive_errors.append(
                    f"{pkg_url}: {arc_res.get('error') or 'HTTP ' + str(arc_res.get('http_status') or 0)}"
                )
                continue
            raw_bytes = arc_res.get("content")
            if not isinstance(raw_bytes, (bytes, bytearray)) or not raw_bytes:
                archive_errors.append(f"{pkg_url}: prázdný archiv (0 bajtů)")
                continue
            try:
                inspection = inspect_ticr_zip_bytes(bytes(raw_bytes))
            except ValueError as exc:
                archive_errors.append(f"{pkg_url}: {exc}")
                continue
            pkg_copy.update(inspection)
            enriched_packages.append(pkg_copy)

        if not archive_errors and prev_good is not None:
            prev_packages = [
                p for p in (prev_good.get("detekovane_sady") or []) if isinstance(p, dict)
            ]
            for curr_pkg in enriched_packages:
                curr_url = str(curr_pkg.get("url") or "")
                prev_pkg = _match_prev_package_for_integrity(curr_pkg, prev_packages)
                if prev_pkg is None:
                    continue
                prev_counts = _extract_ez_counts_from_pkg(prev_pkg)
                curr_counts = _extract_ez_counts_from_pkg(curr_pkg)
                prev_ez = set(prev_counts.keys())
                curr_ez = set(curr_counts.keys())
                prev_total = int(prev_pkg.get("celkem_otazek") or 0)
                curr_total = int(curr_pkg.get("celkem_otazek") or 0)

                missing_ez = sorted(prev_ez - curr_ez)
                if missing_ez:
                    archive_errors.append(
                        f"{curr_url}: chybějící povinné části sady oproti schválené sadě "
                        f"({', '.join(missing_ez)}; schváleno {len(prev_ez)} částí / "
                        f"{prev_total} otázek, nyní {len(curr_ez)} částí / {curr_total} otázek)"
                    )
                    continue

                if prev_total >= MIN_QUESTIONS_PER_FULL_EZ_PART and curr_total < int(prev_total * MIN_TOTAL_RATIO_VS_APPROVED):
                    archive_errors.append(
                        f"{curr_url}: podezřelý pokles počtu otázek oproti schválené sadě "
                        f"({curr_total} otázek vs. schválených {prev_total} otázek, pod hranicí 50 %)"
                    )
                    continue

                shrunk_parts = [
                    f"{code} ({curr_counts.get(code, 0)} vs. {prev_cnt})"
                    for code, prev_cnt in sorted(prev_counts.items())
                    if prev_cnt >= MIN_QUESTIONS_PER_FULL_EZ_PART
                    and curr_counts.get(code, 0) < MIN_QUESTIONS_PER_FULL_EZ_PART
                ]
                if shrunk_parts:
                    archive_errors.append(
                        f"{curr_url}: neúplné části sady (< {MIN_QUESTIONS_PER_FULL_EZ_PART} otázek oproti schválené sadě): "
                        + ", ".join(shrunk_parts)
                    )

        if archive_errors:
            check_ok = False
            failure_kind = (
                "incomplete_archive"
                if any(
                    marker in e
                    for e in archive_errors
                    for marker in ("chybějící povinné části", "0 otázek", "podezřelý pokles", "neúplné části")
                )
                else "archive_fetch_error"
            )
            fetch_error = "Selhalo stažení nebo kontrola ZIP archivů TIČR: " + "; ".join(archive_errors)
            extracted["packages"] = enriched_packages
            extracted["packages_sha256"] = ""
        else:
            extracted["packages"] = enriched_packages
            extracted["packages_sha256"] = compute_packages_fingerprint(enriched_packages)

    prev_sha = str((prev_good or {}).get("otisk_sad_sha256") or "")
    curr_sha = extracted["packages_sha256"] if check_ok else ""
    diff_detail: dict[str, Any] = {"pridane_sady": [], "odebrane_sady": [], "zmenene_sady": []}
    garant_tasks: list[dict[str, Any]] = []

    if not check_ok:
        change_status = failure_kind or "chyba"
        changed = False
        if failure_kind == "incomplete_archive":
            garant_tasks.append(
                {
                    "garant_id": OWNER_META["id"],
                    "garant_jmeno": OWNER_META["jmeno"],
                    "typ": "neuplna_nebo_poskozena_sada",
                    "url": url,
                    "sada_kod": "EZ",
                    "popis": (
                        f"Dne {check_date} byl odmítnut neúplný nebo poškozený archiv TIČR ({fetch_error}). "
                        "Schválená sada v posledni-uspesna-kontrola.json byla zachována; vyžaduje ruční ověření garantem 3404."
                    ),
                }
            )
        summary = (
            f"Kontrola zdroje TIČR dne {check_date} selhala ({change_status}: "
            f"{fetch_error or 'HTTP ' + str(http_status)}). "
            "Poslední úspěšný výchozí stav byl zachován; vyžaduje ověření garantem 3404."
        )
    elif not prev_good or not prev_sha:
        change_status = "initial_baseline"
        changed = False
        total_q = sum(int(p.get("celkem_otazek") or 0) for p in extracted["packages"])
        q_part = f", celkem otázek: {total_q}" if total_q > 0 else ""
        summary = (
            f"První datovaný záznam měsíční kontroly TIČR ({check_date}): nalezeno {len(extracted['packages'])} "
            f"zkušebních sad EZ{q_part}. Výchozí hloubkový otisk uložen k měsíčnímu porovnání."
        )
    elif curr_sha == prev_sha:
        change_status = "unchanged"
        changed = False
        summary = (
            f"Kontrola TIČR dne {check_date} beze změny oproti poslední úspěšné kontrole "
            f"({prev_good.get('datum_kontroly')}); aktivních sad EZ: {len(extracted['packages'])}."
        )
    else:
        change_status = "changed"
        changed = True
        diff_detail, garant_tasks = _diff_package_contents(
            list((prev_good or {}).get("detekovane_sady") or []),
            list(extracted["packages"]),
        )
        summary = (
            f"Detekována změna zkušebních sad TIČR dne {check_date} oproti stavu z {prev_good.get('datum_kontroly')} "
            f"(přidáno sad: {len(diff_detail['pridane_sady'])}, odebráno sad: {len(diff_detail['odebrane_sady'])}, "
            f"změněných archivů: {len(diff_detail['zmenene_sady'])}, úkolů pro garanta 3404: {len(garant_tasks)}). "
            "Nutná kontrola garantem 3404 a propis do webu, Moodle a prezenčních archů."
        )

    # Sloučení nově vzniklých úkolů s dosud neuzavřenými úkoly pro garanta 3404 (opakovaný běh NIKDY nesmí vynulovat otevřený úkol!).
    open_garant_tasks = _merge_open_garant_tasks(
        existing_open_tasks,
        garant_tasks,
        check_date=check_date,
        check_utc=check_utc,
    )
    has_open_tasks = len(open_garant_tasks) > 0
    if check_ok and not changed and has_open_tasks:
        summary += (
            f" Pozor: zůstává {len(open_garant_tasks)} neuzavřený(ch) úkol(ů) pro garanta 3404 "
            "z předchozí detekované změny (čeká na explicitní uzavření garantem)."
        )

    last_good_summary: dict[str, Any] | None = None
    if check_ok:
        last_good_summary = {
            "datum_kontroly": check_date,
            "cas_utc": check_utc,
            "otisk_sad_sha256": curr_sha,
            "pocet_sad": len(extracted["packages"]),
        }
    elif prev_good is not None:
        last_good_summary = {
            "datum_kontroly": prev_good.get("datum_kontroly"),
            "cas_utc": prev_good.get("cas_utc"),
            "otisk_sad_sha256": prev_sha,
            "pocet_sad": prev_good.get("pocet_sad", len(prev_good.get("detekovane_sady") or [])),
            "detekovane_sady": prev_good.get("detekovane_sady") or [],
        }

    approved_set_summary: dict[str, Any] | None = (
        {
            "datum_kontroly": prev_good.get("datum_kontroly"),
            "cas_utc": prev_good.get("cas_utc"),
            "otisk_sad_sha256": prev_sha,
            "pocet_sad": prev_good.get("pocet_sad", len(prev_good.get("detekovane_sady") or [])),
            "celkem_otazek": sum(int(p.get("celkem_otazek") or 0) for p in (prev_good.get("detekovane_sady") or []) if isinstance(p, dict)),
            "detekovane_sady": prev_good.get("detekovane_sady") or [],
        }
        if prev_good is not None and (not check_ok or changed or has_open_tasks)
        else (
            {
                "datum_kontroly": check_date,
                "cas_utc": check_utc,
                "otisk_sad_sha256": curr_sha,
                "pocet_sad": len(extracted["packages"]),
                "celkem_otazek": sum(int(p.get("celkem_otazek") or 0) for p in extracted["packages"] if isinstance(p, dict)),
                "detekovane_sady": extracted["packages"],
            }
            if check_ok
            else None
        )
    )
    newly_detected_set: dict[str, Any] | None = (
        {
            "datum_kontroly": check_date,
            "cas_utc": check_utc,
            "stav": change_status,
            "otisk_sad_sha256": curr_sha,
            "pocet_sad": len(extracted["packages"]),
            "celkem_otazek": sum(int(p.get("celkem_otazek") or 0) for p in extracted["packages"] if isinstance(p, dict)),
            "detekovane_sady": extracted["packages"],
        }
        if (changed or failure_kind == "incomplete_archive")
        else None
    )

    record: dict[str, Any] = {
        "schema": "polarita.ticr-mesicni-kontrola.v2",
        "beh_id": run_id,
        "ok": check_ok,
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
        "predchozi_datum": (prev_good or {}).get("datum_kontroly"),
        "predchozi_otisk_sad_sha256": prev_sha or None,
        "otisk_sad_sha256": curr_sha,
        "otisk_stranky_sha256": extracted["page_sha256"],
        "pocet_sad": len(extracted["packages"]) if check_ok else 0,
        "detekovane_sady": extracted["packages"] if check_ok else [],
        "schvalena_sada": approved_set_summary,
        "nove_zjistena_sada": newly_detected_set,
        "zmeny_detail": diff_detail,
        "ukoly_pro_garanta": open_garant_tasks,
        "nove_ukoly_pro_garanta": garant_tasks,
        "otevrene_ukoly_garanta": open_garant_tasks,
        "posledni_uspesny_stav": last_good_summary,
        "dotcene_kurzy": list(AFFECTED_COURSES),
        "propis_cile": list(PROPAGATION_TARGETS),
        "shrnuti": summary,
        "schvaleni_garant": {
            "garant_id": OWNER_META["id"],
            "garant_jmeno": OWNER_META["jmeno"],
            "stav": (
                "vyzaduje_overeni_vypadku"
                if not check_ok
                else ("vyzaduje_schvaleni_zmeny" if (changed or has_open_tasks) else "ceka_na_overeni_garantem")
            ),
            "schvaleno_dne": None,
            "poznamka": "",
        },
    }

    run_json = out_dir / f"{run_id}-ticr-kontrola.json"
    run_md = out_dir / f"{run_id}-ticr-kontrola.md"
    dated_json = out_dir / f"{check_date}-ticr-kontrola.json"
    dated_md = out_dir / f"{check_date}-ticr-kontrola.md"
    latest_json = out_dir / "posledni-kontrola.json"
    last_good_json = out_dir / "posledni-uspesna-kontrola.json"
    open_tasks_json = out_dir / "otevrene-ukoly-garanta.json"
    history_md = out_dir / "HISTORIE-KONTROL.md"

    record["zaznam_json"] = str(run_json)
    record["zaznam_md"] = str(run_md)
    record["zaznam_denni_json"] = str(dated_json)
    record["zaznam_posledni_uspesny_json"] = str(last_good_json)
    record["zaznam_otevrene_ukoly_json"] = str(open_tasks_json)

    serialized = json.dumps(record, ensure_ascii=False, indent=2) + "\n"
    rendered_md = _render_markdown_record(record)
    # 1. Každý běh se ukládá do vlastního neměnného záznamu s časovým razítkem (nikdy nepřepíše dřívější běh téhož dne).
    _atomic_write_text(run_json, serialized)
    _atomic_write_text(run_md, rendered_md)

    # 2. Denní přehledový soubor pro zpětnou kompatibilitu: NIKDY nepřepíše dřívější změnu téhož dne záznamem bez změny.
    existing_dated = _load_json_file(dated_json)
    preserve_dated_change = (
        isinstance(existing_dated, dict)
        and bool(existing_dated.get("zmena_detekovana"))
        and not changed
    )
    if not preserve_dated_change:
        _atomic_write_text(dated_json, serialized)
        _atomic_write_text(dated_md, rendered_md)

    _atomic_write_text(latest_json, serialized)
    _atomic_write_text(
        open_tasks_json,
        json.dumps(
            {
                "schema": "polarita.ticr-otevrene-ukoly.v1",
                "aktualizovano_utc": check_utc,
                "otevrenych_celkem": len(open_garant_tasks),
                "ukoly": open_garant_tasks,
            },
            ensure_ascii=False,
            indent=2,
        )
        + "\n",
    )
    # Poslední úspěšný stav aktualizuj VÝHRADNĚ při plně úspěšné kontrole s platnými otázkami!
    if check_ok:
        _atomic_write_text(last_good_json, serialized)

    history_line = (
        f"| `{check_date}` (`{check_utc}`) | `{record['stav_zmeny']}` | `{record['pocet_sad']}` | "
        f"`{record['otisk_sad_sha256'][:16] or '—'}` | `{len(open_garant_tasks)}` | `{OWNER_META['id']}` | `{run_md.name}` |"
    )
    if history_md.is_file():
        existing_lines = history_md.read_text(encoding="utf-8").splitlines()
    else:
        existing_lines = [
            "# Historie měsíčních kontrol TIČR (EZ)",
            "",
            "| Datum a čas (UTC) | Stav | Počet sad | Otisk sad (prefix) | Otevřené úkoly | Vlastník | Protokol |",
            "|---|---|---|---|---:|---|---|",
        ]
    # Každý běh přidáváme do historie zvlášť (nikdy nemažeme předchozí běhy téhož dne!).
    existing_lines.append(history_line)
    _atomic_write_text(history_md, "\n".join(existing_lines) + "\n")

    return record


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Měsíční hloubková kontrola oficiální banky zkušebních otázek TIČR (EZ)."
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
            f"(ok={record['ok']}, sady={record['pocet_sad']}, protokol={record['zaznam_md']})"
        )
    return 0 if record["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
