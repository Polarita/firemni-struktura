#!/usr/bin/env python3
"""Regresní a adversariální testy pro Vlnu I-2 (Akademie, QR, protokoly, Moodle a termíny).

Pokrývá všechny technické P1 a P2 nálezy z kapitol 09 a 10 auditu 5.3:
  1. P1 · Vestavěný QR kodér v akademie_doklady.py: nezávislá matematická validace
     finder/timing/alignment/format BCH(15,5)/version BCH(18,6)/RS syndromů GF(256)
     a plné dekódování zpět na přesné URL pro verze 1..10 i obě šablony (protokol + osvědčení)
     a cestu přes qrencode (pokud je k dispozici).
  2. P1 · Sjednocení pravidel protokolu a osvědčení: 16/20 + 4/5 přijato, 16/20 + 3/5 odmítnuto,
     písemně 4/5 (< 10 otázek) odmítnuto, 15/20 + ústní část odmítnuto, pouhé slovní 'Prospěl'
     v přísném režimu odmítnuto, datum_vydani + datum_dotisku + 3letá platnost.
  3. P1 · Povinný 15denní odstup po neúspěšné zkoušce: hraniční testy 14. den (ODMÍTNUTO),
     15. den (POVOLENO) a 16. den (POVOLENO) v dokladech, bridge i rezervaci termínů.
  4. P1 · Moodle verify_certificate.php (A8): bez vyhodnocené prezenční zkoušky nebo protokolu
     nestačí samotná známka a datum zkoušky se nikdy nepřebírá z online testu.
  5. P2-05 + A7 · Opakované odhlášení ze zrušeného termínu (v paměti i na reálném PG 18.7)
     vrací čisté idempotentní již zrušeno bez TermConflictError; sjednocená stabilní ID
     ERP <-> Moodle pro všech 8 termínů i po posunu a stornu.
"""

from __future__ import annotations

from datetime import date
import importlib.util
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
import uuid
import xml.etree.ElementTree as ET

ROOT = Path(__file__).resolve().parents[1]
PROD_DIR = ROOT / "nasazeni" / "produkce"
SABLONY_DIR = PROD_DIR / "akademie-sablony"

DOKLADY_PY = PROD_DIR / "akademie_doklady.py"
BRIDGE_PY = PROD_DIR / "polarita-akademie-bridge.py"
TERMINY_PY = PROD_DIR / "polarita_terminy_sluzba.py"
PORTAL_PY = PROD_DIR / "polarita_vlna34_portal.py"
PROVISION_PHP = PROD_DIR / "akademie-napln-kurzy.php"
OSVEDCENI_TYP = SABLONY_DIR / "osvedceni_zpusobilost.typ"
PROTOKOL_TYP = SABLONY_DIR / "protokol_komise.typ"


def _load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Nelze načíst modul z {path}")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


doklady = _load_module("akademie_doklady_54", DOKLADY_PY)
bridge = _load_module("polarita_akademie_bridge_54", BRIDGE_PY)
terminy = _load_module("polarita_terminy_sluzba_54", TERMINY_PY)
portal = _load_module("polarita_vlna34_portal_54", PORTAL_PY)


# --- Nezávislý QR dekodér + validátor RS/BCH v čistém Pythonu -----------------------------------

_IND_QR_SPEC_M: dict[int, tuple[list[tuple[int, int]], int, int, list[int]]] = {
    1: ([(1, 16)], 10, 0, []),
    2: ([(1, 28)], 16, 7, [6, 18]),
    3: ([(1, 44)], 26, 7, [6, 22]),
    4: ([(2, 32)], 18, 7, [6, 26]),
    5: ([(2, 43)], 24, 7, [6, 30]),
    6: ([(4, 27)], 16, 7, [6, 34]),
    7: ([(4, 31)], 18, 0, [6, 22, 38]),
    8: ([(2, 38), (2, 39)], 22, 0, [6, 24, 42]),
    9: ([(3, 36), (2, 37)], 22, 0, [6, 26, 46]),
    10: ([(4, 43), (1, 44)], 26, 0, [6, 28, 50]),
}


def _ind_gf_tables() -> tuple[list[int], list[int]]:
    exp = [0] * 512
    log = [0] * 256
    x = 1
    for i in range(255):
        exp[i] = x
        log[x] = i
        x <<= 1
        if x & 0x100:
            x ^= 0x11D
    for i in range(255, 512):
        exp[i] = exp[i - 255]
    return exp, log


_IND_EXP, _IND_LOG = _ind_gf_tables()


def _ind_gf_mul(a: int, b: int) -> int:
    return 0 if (a == 0 or b == 0) else _IND_EXP[_IND_LOG[a] + _IND_LOG[b]]


def _ind_rs_syndromes(codewords: list[int], ec_len: int) -> list[int]:
    """Vyhodnotí syndromy S_j = C(alpha^j) pro j = 0..ec_len-1. Pro platný kód musí být všechny 0."""
    syndromes: list[int] = []
    for j in range(ec_len):
        alpha_j = _IND_EXP[j]
        val = 0
        for cw in codewords:
            val = _ind_gf_mul(val, alpha_j) ^ cw
        syndromes.append(val)
    return syndromes


def _ind_bch_format_syndrome(raw15: int) -> tuple[int, int, int]:
    """Ověří 15bitové formátovací slovo: vrací (ec_level_2bit, mask_3bit, bch_remainder)."""
    unmasked = raw15 ^ 0x5412
    rem = unmasked
    for i in range(14, 9, -1):
        if rem & (1 << i):
            rem ^= 0x537 << (i - 10)
    ec_bits = (unmasked >> 13) & 0x03
    mask_bits = (unmasked >> 10) & 0x07
    return ec_bits, mask_bits, rem


def _ind_bch_version_syndrome(raw18: int) -> tuple[int, int]:
    """Ověří 18bitovou informaci verze (>= 7): vrací (version, bch_remainder)."""
    rem = raw18
    for i in range(17, 11, -1):
        if rem & (1 << i):
            rem ^= 0x1F25 << (i - 12)
    return (raw18 >> 12) & 0x3F, rem


def _parse_svg_to_matrix(svg_text: str) -> tuple[list[list[bool]], int]:
    """Zparsuje QR SVG (vestavěný `<path>` i `qrencode` `<rect>`/`<use>`) do matice a zjistí quiet zone."""
    root = ET.fromstring(svg_text.strip())
    vb = root.attrib.get("viewBox", "")
    parts = [float(x) for x in re.split(r"[\s,]+", vb.strip()) if x]
    if len(parts) != 4:
        raise AssertionError(f"Neplatný viewBox v SVG: {vb!r}")
    total_w = int(round(parts[2]))
    total_h = int(round(parts[3]))
    if total_w != total_h or total_w < 21:
        raise AssertionError(f"Neplatné rozměry QR SVG: {total_w}x{total_h}")

    full: list[list[bool]] = [[False] * total_w for _ in range(total_h)]

    for elem in root.iter():
        tag = elem.tag.split("}")[-1]
        if tag == "path" and elem.attrib.get("d"):
            d = elem.attrib["d"]
            for m in re.finditer(r"M(\d+),(\d+)h(\d+)v1h-\3z", d):
                x, y, w = int(m.group(1)), int(m.group(2)), int(m.group(3))
                for dx in range(w):
                    full[y][x + dx] = True
        elif tag == "use":
            x = int(round(float(elem.attrib.get("x", "0"))))
            y = int(round(float(elem.attrib.get("y", "0"))))
            if 0 <= y < total_h and 0 <= x < total_w:
                full[y][x] = True
        elif tag == "rect":
            fill = (elem.attrib.get("fill") or "").lower()
            if fill in ("#fff", "#ffffff", "white") or (
                int(round(float(elem.attrib.get("width", "0")))) == total_w
                and int(round(float(elem.attrib.get("height", "0")))) == total_h
            ):
                continue
            if elem.attrib.get("id") == "p":
                continue
            x = int(round(float(elem.attrib.get("x", "0"))))
            y = int(round(float(elem.attrib.get("y", "0"))))
            w = int(round(float(elem.attrib.get("width", "1"))))
            h = int(round(float(elem.attrib.get("height", "1"))))
            for dy in range(h):
                for dx in range(w):
                    if 0 <= y + dy < total_h and 0 <= x + dx < total_w:
                        full[y + dy][x + dx] = True

    dark_coords = [(r, c) for r in range(total_h) for c in range(total_w) if full[r][c]]
    if not dark_coords:
        raise AssertionError("QR SVG neobsahuje žádné tmavé moduly.")
    min_r = min(r for r, _ in dark_coords)
    max_r = max(r for r, _ in dark_coords)
    min_c = min(c for _, c in dark_coords)
    max_c = max(c for _, c in dark_coords)
    size = max_r - min_r + 1
    if max_c - min_c + 1 != size or min_r != min_c:
        raise AssertionError(f"Nesymetrický QR obrazec: bounds ({min_r}..{max_r}, {min_c}..{max_c})")
    quiet_zone = min_r
    matrix = [[full[min_r + r][min_c + c] for c in range(size)] for r in range(size)]
    return matrix, quiet_zone


def _independent_decode_qr_matrix(matrix: list[list[bool]]) -> dict[str, object]:
    """Plný nezávislý QR dekodér s kontrolou všech strukturálních prvků, BCH a RS syndromů."""
    size = len(matrix)
    if (size - 17) % 4 != 0:
        raise AssertionError(f"Neplatná velikost QR matice: {size}")
    version = (size - 17) // 4
    if version not in _IND_QR_SPEC_M:
        raise AssertionError(f"Nepodporovaná verze QR: {version}")
    blocks_spec, ec_len, _rem_bits, align = _IND_QR_SPEC_M[version]

    # 1. Ověření všech 3 finder patternů (7x7) a bílého separátoru.
    for top, left in ((0, 0), (0, size - 7), (size - 7, 0)):
        for dr in range(-1, 8):
            for dc in range(-1, 8):
                r, c = top + dr, left + dc
                if 0 <= r < size and 0 <= c < size:
                    in_outer = 0 <= dr <= 6 and 0 <= dc <= 6
                    expected = in_outer and (
                        dr in (0, 6) or dc in (0, 6) or (2 <= dr <= 4 and 2 <= dc <= 4)
                    )
                    if matrix[r][c] != expected:
                        raise AssertionError(f"Chybný finder pattern na ({r},{c}): {matrix[r][c]} != {expected}")

    # 2. Ověření timing patternů a dark modulu.
    for i in range(8, size - 8):
        if matrix[6][i] != (i % 2 == 0) or matrix[i][6] != (i % 2 == 0):
            raise AssertionError(f"Chybný timing pattern na pozici {i}.")
    if not matrix[size - 8][8]:
        raise AssertionError("Chybí povinný tmavý modul (size-8, 8).")

    # 3. Ověření alignment patternů.
    for ar in align:
        for ac in align:
            if (ar == 6 and ac == 6) or (ar == 6 and ac == size - 7) or (ar == size - 7 and ac == 6):
                continue
            for dr in range(-2, 3):
                for dc in range(-2, 3):
                    expected = max(abs(dr), abs(dc)) != 1
                    if matrix[ar + dr][ac + dc] != expected:
                        raise AssertionError(f"Chybný alignment pattern na ({ar + dr},{ac + dc}).")

    # 4. Přečtení OBĚMA kopiemi 15bitových formátovacích bitů (MSB-first bit 14..0!).
    fmt_pos_1 = [
        (8, 0), (8, 1), (8, 2), (8, 3), (8, 4), (8, 5), (8, 7), (8, 8),
        (7, 8), (5, 8), (4, 8), (3, 8), (2, 8), (1, 8), (0, 8),
    ]
    fmt_pos_2 = [(size - 1 - i, 8) for i in range(7)] + [(8, size - 8 + i) for i in range(8)]
    fmt1 = 0
    fmt2 = 0
    for r, c in fmt_pos_1:
        fmt1 = (fmt1 << 1) | (1 if matrix[r][c] else 0)
    for r, c in fmt_pos_2:
        fmt2 = (fmt2 << 1) | (1 if matrix[r][c] else 0)
    if fmt1 != fmt2:
        raise AssertionError(f"Rozporné kopie formátovacích bitů: {fmt1:#06x} != {fmt2:#06x}")
    ec_bits, mask_id, fmt_rem = _ind_bch_format_syndrome(fmt1)
    if fmt_rem != 0:
        raise AssertionError(f"Neplatný BCH(15,5) kontrolní součet formátu: rem={fmt_rem:#x} (raw={fmt1:#06x})")
    if ec_bits != 0b00:
        raise AssertionError(f"Neočekávaná úroveň opravy chyb (očekávána M=0b00, zjištěna {ec_bits:#04b}).")

    # 5. Pro verze >= 7 ověření OBĚMA kopiemi BCH(18,6) version info.
    if version >= 7:
        v1 = 0
        v2 = 0
        for i in range(18):
            r, c = i // 3, size - 11 + (i % 3)
            if matrix[r][c]:
                v1 |= 1 << i
            if matrix[c][r]:
                v2 |= 1 << i
        if v1 != v2:
            raise AssertionError(f"Rozporné kopie version info: {v1:#07x} != {v2:#07x}")
        dec_ver, v_rem = _ind_bch_version_syndrome(v1)
        if v_rem != 0 or dec_ver != version:
            raise AssertionError(f"Neplatné BCH(18,6) version info: ver={dec_ver}, rem={v_rem:#x}")

    # 6. Zmapování funkčních oblastí a zig-zag extrakce bitů po odmaskování.
    reserved = [[False] * size for _ in range(size)]
    for top, left in ((0, 0), (0, size - 7), (size - 7, 0)):
        for dr in range(-1, 8):
            for dc in range(-1, 8):
                r, c = top + dr, left + dc
                if 0 <= r < size and 0 <= c < size:
                    reserved[r][c] = True
    for ar in align:
        for ac in align:
            if (ar == 6 and ac == 6) or (ar == 6 and ac == size - 7) or (ar == size - 7 and ac == 6):
                continue
            for dr in range(-2, 3):
                for dc in range(-2, 3):
                    reserved[ar + dr][ac + dc] = True
    for i in range(size):
        reserved[6][i] = True
        reserved[i][6] = True
    reserved[size - 8][8] = True
    for i in range(9):
        if i != 6:
            reserved[8][i] = True
            reserved[i][8] = True
    for i in range(8):
        reserved[8][size - 1 - i] = True
        reserved[size - 1 - i][8] = True
    if version >= 7:
        for i in range(18):
            r, c = i // 3, size - 11 + (i % 3)
            reserved[r][c] = True
            reserved[c][r] = True

    mask_fns = [
        lambda r, c: (r + c) % 2 == 0,
        lambda r, c: r % 2 == 0,
        lambda r, c: c % 3 == 0,
        lambda r, c: (r + c) % 3 == 0,
        lambda r, c: (r // 2 + c // 3) % 2 == 0,
        lambda r, c: ((r * c) % 2 + (r * c) % 3) == 0,
        lambda r, c: (((r * c) % 2) + ((r * c) % 3)) % 2 == 0,
        lambda r, c: (((r + c) % 2) + ((r * c) % 3)) % 2 == 0,
    ]
    mfn = mask_fns[mask_id]

    bits: list[int] = []
    col = size - 1
    upward = True
    while col > 0:
        if col == 6:
            col -= 1
        row_range = range(size - 1, -1, -1) if upward else range(size)
        for row in row_range:
            for dc in (0, -1):
                c = col + dc
                if not reserved[row][c]:
                    val = matrix[row][c] ^ mfn(row, c)
                    bits.append(1 if val else 0)
        upward = not upward
        col -= 2

    total_codewords = sum(cnt * (k + ec_len) for cnt, k in blocks_spec)
    codewords = [
        sum(bits[i * 8 + b] << (7 - b) for b in range(8))
        for i in range(total_codewords)
    ]

    # 7. De-interleaving datových a EC bloků + kontrola RS syndromů == 0 pro každý blok!
    block_lengths: list[int] = []
    for cnt, k in blocks_spec:
        block_lengths.extend([k] * cnt)
    data_blocks: list[list[int]] = [[] for _ in block_lengths]
    ec_blocks: list[list[int]] = [[] for _ in block_lengths]

    pos = 0
    for col_i in range(max(block_lengths)):
        for blk_i, k in enumerate(block_lengths):
            if col_i < k:
                data_blocks[blk_i].append(codewords[pos])
                pos += 1
    for _ in range(ec_len):
        for blk_i in range(len(block_lengths)):
            ec_blocks[blk_i].append(codewords[pos])
            pos += 1

    for blk_i, (db, eb) in enumerate(zip(data_blocks, ec_blocks)):
        syns = _ind_rs_syndromes(db + eb, ec_len)
        if any(s != 0 for s in syns):
            raise AssertionError(f"Neplatný RS kontrolní součet v bloku {blk_i}: syndromy={syns}")

    # 8. Dekódování bitového proudu (Byte mode 0b0100).
    data_stream_bits: list[int] = []
    for db in data_blocks:
        for byte in db:
            for s in range(7, -1, -1):
                data_stream_bits.append((byte >> s) & 1)

    def read_bits(idx: int, length: int) -> tuple[int, int]:
        val = 0
        for _ in range(length):
            val = (val << 1) | data_stream_bits[idx]
            idx += 1
        return val, idx

    mode, idx = read_bits(0, 4)
    if mode != 0b0100:
        raise AssertionError(f"Neočekávaný režim QR: {mode:#06b} (očekáván Byte mode 0b0100)")
    count_len = 8 if version < 10 else 16
    char_count, idx = read_bits(idx, count_len)
    raw_bytes = bytearray()
    for _ in range(char_count):
        b, idx = read_bits(idx, 8)
        raw_bytes.append(b)
    text = raw_bytes.decode("utf-8")
    return {
        "version": version,
        "mask": mask_id,
        "text": text,
        "blocks_checked": len(data_blocks),
    }


def _decode_svg_independently(svg_text: str) -> dict[str, object]:
    matrix, quiet_zone = _parse_svg_to_matrix(svg_text)
    decoded = _independent_decode_qr_matrix(matrix)
    decoded["quiet_zone"] = quiet_zone
    return decoded


class TestP1BuiltInQrEncoder54(unittest.TestCase):
    """Bod 1 (P1): oprava vestavěného QR kodéru, RS/BCH validace a 100 % dekódování pro verze 1..10."""

    def test_builtin_qr_decodes_exact_urls_across_versions_1_to_10(self) -> None:
        samples = [
            (1, "https://p.cz/1"),
            (2, "https://p.cz/overeni?c=12"),
            (3, "https://akademie.polarita.cz/overeni"),
            (4, "https://akademie.polarita.cz/overeni?code=POL-AK-1234"),
            (5, "https://akademie.polarita.cz/overeni?code=POL-AK-1234-5678-9ABC"),
            (6, "https://akademie.polarita.cz/overeni?code=POL-AK-1234-5678-9ABC&spis=POL-2027-00123&doc=AKAD-01"),
            (7, "https://akademie.polarita.cz/overeni?code=POL-AK-1234-5678-9ABC&spis=POL-2027-00123&kurz=AKAD-E2A-EL&v=123456"),
            (8, "https://akademie.polarita.cz/overeni?code=POL-AK-1234-5678-9ABC&spis=POL-2027-00123&kurz=AKAD-E2A-VEDOUCI&x=" + "a" * 20),
            (9, "https://akademie.polarita.cz/overeni?code=POL-AK-1234-5678-9ABC&spis=POL-2027-00123&kurz=AKAD-E2A-VEDOUCI&x=" + "b" * 50),
            (10, "https://akademie.polarita.cz/overeni?code=POL-AK-1234-5678-9ABC&spis=POL-2027-00123&kurz=AKAD-E2A-VEDOUCI&x=" + "c" * 80),
        ]
        seen_versions: set[int] = set()
        for expected_ver, url in samples:
            with self.subTest(version=expected_ver, length=len(url)):
                svg = doklady.generate_qr_svg(url, prefer_qrencode=False)
                dec = _decode_svg_independently(svg)
                self.assertEqual(dec["text"], url)
                self.assertGreaterEqual(int(dec["quiet_zone"]), 4)
                seen_versions.add(int(dec["version"]))
        # Ověřit pokrytí od verze 1 až po verze >= 7 (BCH version info) i nerovnoměrné RS bloky (8..10).
        self.assertTrue({1, 2, 3, 4, 5, 6, 7, 8, 9, 10}.issubset(seen_versions), f"Pokryté verze: {sorted(seen_versions)}")

    def test_builtin_and_qrencode_paths_for_protocol_and_certificate(self) -> None:
        base = {
            "druh": "elektrotechnik",
            "kurz": "Elektrotechnik (E2A)",
            "spis": "POL-2027-00541",
            "cislo_protokolu": "PROT-2027-00541",
            "cislo_osvedceni": "AKAD-2027-00541",
            "jmeno": "Jan",
            "prijmeni": "Skenovaný",
            "ucastnik_kod": "UC-2027-541",
            "provedeno": "2027-01-14",
            "spravne_odpovedi": 17,
            "celkem_otazek": 20,
            "predseda": "Václav Šercl (1001)",
            "clen_1": "Martin Pokorný (3404)",
            "clen_2": "Lukáš Král (3403)",
            "predpoklad_vzdelani": True,
            "predpoklad_praxe": True,
            "predpoklad_zdravotni": True,
            "ustni_okruhy": [
                {"okruh": "Ochrana před úrazem", "vyhovel": True},
                {"okruh": "Bezpečná práce", "vyhovel": True},
                {"okruh": "Zajištění pracoviště", "vyhovel": True},
                {"okruh": "První pomoc", "vyhovel": True},
                {"okruh": "Měření", "vyhovel": False},
            ],
            "ustni_vysledek": "Prospěl",
            "ustni_hodnoceni": "Prospěl (4/5).",
            "celkovy_vyrok": "PROSPĚL",
            "overil_komisar": "Martin Pokorný (3404)",
        }
        for kind in ("protokol", "osvedceni"):
            with self.subTest(kind=kind):
                ctx = doklady.build_document_context(base, template_kind=kind, require_examiner_proof=True)
                dec = _decode_svg_independently(ctx["qr_svg"])
                self.assertEqual(dec["text"], ctx["overeni_url"])
                self.assertIn(ctx["overeni_kod"], str(dec["text"]))

        # Pokud je dostupné externí qrencode, ověřit i prefer_qrencode=True a shodu obsahu.
        if shutil.which("qrencode"):
            url = "https://akademie.polarita.cz/overeni?code=POL-AK-9988-7766-5544"
            svg_ext = doklady.generate_qr_svg(url, prefer_qrencode=True)
            self.assertIn("<svg", svg_ext)
            dec_ext = _decode_svg_independently(svg_ext)
            self.assertEqual(dec_ext["text"], url)


class TestP1UnifiedProtocolAndCertificateRules54(unittest.TestCase):
    """Bod 2 (P1): jednotná validace protokolu i osvědčení, 15denní odstup a datum vydání vs dotisk."""

    def _base_payload(self, **overrides: object) -> dict[str, object]:
        payload: dict[str, object] = {
            "druh": "elektrotechnik",
            "kurz": "Elektrotechnik (E2A)",
            "spis": "POL-2027-00542",
            "cislo_protokolu": "PROT-2027-00542",
            "cislo_osvedceni": "AKAD-2027-00542",
            "jmeno": "Karel",
            "prijmeni": "Zkoušený",
            "ucastnik_kod": "UC-2027-542",
            "provedeno": "2027-01-14",
            "spravne_odpovedi": 16,
            "celkem_otazek": 20,
            "predseda": "Václav Šercl (1001)",
            "clen_1": "Martin Pokorný (3404)",
            "clen_2": "Lukáš Král (3403)",
            "predpoklad_vzdelani": True,
            "predpoklad_praxe": True,
            "predpoklad_zdravotni": True,
            "ustni_okruhy": [
                {"okruh": "Okruh 1", "vyhovel": True},
                {"okruh": "Okruh 2", "vyhovel": True},
                {"okruh": "Okruh 3", "vyhovel": True},
                {"okruh": "Okruh 4", "vyhovel": True},
                {"okruh": "Okruh 5", "vyhovel": False},
            ],
            "ustni_vysledek": "Prospěl",
            "ustni_hodnoceni": "Prospěl (4/5).",
            "celkovy_vyrok": "PROSPĚL",
            "overil_komisar": "Martin Pokorný (3404)",
        }
        payload.update(overrides)
        return payload

    def test_16_of_20_and_oral_4_of_5_accepted_in_both_protocol_and_certificate(self) -> None:
        for kind in ("protokol", "osvedceni"):
            ctx = doklady.build_document_context(self._base_payload(), template_kind=kind, require_examiner_proof=True)
            self.assertEqual(ctx["skore_pct"], 80)
            self.assertEqual(ctx["ustni_skore_pct"], 80)
            self.assertEqual(ctx["platnost_do"], "2030-01-14")

    def test_16_of_20_and_oral_3_of_5_rejected_identically_in_protocol_certificate_and_bridge(self) -> None:
        oral_3_of_5_variants = [
            (
                "structured_okruhy_3_5",
                {
                    "ustni_okruhy": [
                        {"okruh": "O1", "vyhovel": True},
                        {"okruh": "O2", "vyhovel": True},
                        {"okruh": "O3", "vyhovel": True},
                        {"okruh": "O4", "vyhovel": False},
                        {"okruh": "O5", "vyhovel": False},
                    ],
                    "ustni_vysledek": "Prospěl",
                    "ustni_hodnoceni": "Prospěl",
                },
            ),
            (
                "counts_3_5_with_prospel",
                {
                    "ustni_okruhy": ["Ochrana před úrazem"],
                    "ustni_vyhovujici": 3,
                    "ustni_celkem": 5,
                    "ustni_vysledek": "Prospěl",
                    "ustni_hodnoceni": "Prospěl",
                },
            ),
            (
                "text_3_5_with_prospel",
                {
                    "ustni_okruhy": ["Ochrana před úrazem"],
                    "ustni_vysledek": "Prospěl",
                    "ustni_hodnoceni": "Prospěl — ústně 3/5.",
                },
            ),
            (
                "oral_pct_60_with_prospel",
                {
                    "ustni_okruhy": ["Ochrana před úrazem"],
                    "ustni_skore_pct": 60,
                    "ustni_vysledek": "Prospěl",
                    "ustni_hodnoceni": "Prospěl",
                },
            ),
        ]
        for label, override in oral_3_of_5_variants:
            payload = self._base_payload(**override)
            for kind in ("protokol", "osvedceni"):
                for strict in (False, True):
                    with self.subTest(case=label, kind=kind, strict=strict):
                        with self.assertRaises(doklady.DocumentValidationError):
                            doklady.build_document_context(payload, template_kind=kind, require_examiner_proof=strict)

        # Bridge musí stejnou kombinaci (16/20 + 3/5 + Prospěl) rovněž odmítnout.
        with self.assertRaises(ValueError):
            bridge.build_commission_protocol_draft(
                course="AKAD-E2A-ELEKTRO",
                spis="POL-2027-00542",
                cislo_osvedceni="AKAD-2027-00542",
                jmeno="Karel",
                prijmeni="Zkoušený",
                ucastnik_kod="UC-2027-542",
                provedeno="2027-01-14",
                spravne_odpovedi=16,
                celkem_otazek=20,
                predpoklad_vzdelani=True,
                predpoklad_praxe=True,
                predpoklad_zdravotni=True,
                ustni_vyhovujici=3,
                ustni_celkem=5,
                ustni_vysledek="Prospěl",
                ustni_hodnoceni="Prospěl",
                celkovy_vyrok="PROSPĚL",
                overil_komisar="Martin Pokorný (3404)",
            )

    def test_written_4_of_5_rejected_in_both_protocol_and_certificate(self) -> None:
        payload = self._base_payload(spravne_odpovedi=4, celkem_otazek=5)
        for kind in ("protokol", "osvedceni"):
            for strict in (False, True):
                with self.subTest(kind=kind, strict=strict):
                    with self.assertRaises(doklady.DocumentValidationError):
                        doklady.build_document_context(payload, template_kind=kind, require_examiner_proof=strict)

    def test_failed_written_15_of_20_blocks_oral_exam_result_and_allows_not_held_neprospel(self) -> None:
        # 1. 15/20 + provedený ústní výsledek (4/5) -> ODMÍTNUTO (k ústní části lze až po úspěšné písemné >= 80 %).
        payload_with_oral = self._base_payload(
            spravne_odpovedi=15,
            celkem_otazek=20,
            celkovy_vyrok="NEPROSPĚL",
        )
        with self.assertRaises(doklady.DocumentValidationError):
            doklady.build_document_context(payload_with_oral, template_kind="protokol")
        with self.assertRaises(doklady.DocumentValidationError):
            doklady.build_document_context(payload_with_oral, template_kind="osvedceni")

        # 2. 15/20 + NEPROSPĚL bez ústní části -> čistý záznam neúspěchu s ustni_konana=False, bez kladného ústního výroku.
        payload_no_oral = self._base_payload(
            spravne_odpovedi=15,
            celkem_otazek=20,
            celkovy_vyrok="NEPROSPĚL",
            ustni_okruhy=None,
            ustni_vysledek="Nekonána (neúspěšná písemná část)",
            ustni_hodnoceni="Ústní část se nekonala.",
        )
        ctx_fail = doklady.build_document_context(payload_no_oral, template_kind="protokol", require_examiner_proof=True)
        self.assertFalse(ctx_fail["ustni_konana"])
        self.assertEqual(ctx_fail["ustni_okruhy"], [])
        self.assertNotIn("prospěl", ctx_fail["ustni_vysledek"].lower())
        self.assertNotIn("platnost_do", ctx_fail)

    def test_bare_verbal_prospel_without_oral_score_rejected_in_strict_mode(self) -> None:
        verbal_only = self._base_payload(
            ustni_okruhy=["Ochrana před úrazem elektrickým proudem"],
            ustni_vysledek="Prospěl",
            ustni_hodnoceni="Prospěl bez výhrad.",
        )
        for kind in ("protokol", "osvedceni"):
            with self.subTest(kind=kind):
                with self.assertRaises(doklady.DocumentValidationError):
                    doklady.build_document_context(verbal_only, template_kind=kind, require_examiner_proof=True)

    def test_retest_15_day_cooldown_exact_boundaries_14_15_16_days(self) -> None:
        # Neúspěch 2027-01-14:
        # - 2027-01-28 (14. den) -> ODMÍTNUTO
        # - 2027-01-29 (15. den) -> POVOLENO
        # - 2027-01-30 (16. den) -> POVOLENO
        for kind in ("protokol", "osvedceni"):
            with self.subTest(kind=kind, day=14):
                p14 = self._base_payload(provedeno="2027-01-28", predchozi_neuspech_datum="2027-01-14")
                with self.assertRaises(doklady.DocumentValidationError) as ctx14:
                    doklady.build_document_context(p14, template_kind=kind, require_examiner_proof=True)
                self.assertIn("15", str(ctx14.exception))

            with self.subTest(kind=kind, day="14_via_list"):
                p14_list = self._base_payload(
                    provedeno="2027-01-28",
                    predchozi_pokusy=[{"datum": "2027-01-14", "celkovy_vyrok": "NEPROSPĚL"}],
                )
                with self.assertRaises(doklady.DocumentValidationError):
                    doklady.build_document_context(p14_list, template_kind=kind, require_examiner_proof=True)

            for exam_day, expected_gap in (("2027-01-29", 15), ("2027-01-30", 16)):
                with self.subTest(kind=kind, day=expected_gap):
                    p_ok = self._base_payload(provedeno=exam_day, predchozi_neuspech_datum="2027-01-14")
                    ctx_ok = doklady.build_document_context(p_ok, template_kind=kind, require_examiner_proof=True)
                    self.assertEqual(ctx_ok["odstup_opakovani_dnu"], expected_gap)

    def test_issue_date_reprint_date_and_three_year_validity(self) -> None:
        # 1. datum_vydani < provedeno -> ODMÍTNUTO.
        with self.assertRaises(doklady.DocumentValidationError):
            doklady.build_document_context(
                self._base_payload(provedeno="2027-01-14", datum_vydani="2027-01-13"),
                template_kind="osvedceni",
            )

        # 2. datum_vydani > provedeno -> platnost +3 roky od datum_vydani; dotisk platnost neposouvá!
        ctx = doklady.build_document_context(
            self._base_payload(
                provedeno="2027-01-14",
                datum_vydani="2027-01-20",
                datum_dotisku="2028-05-10",
            ),
            template_kind="osvedceni",
            require_examiner_proof=True,
        )
        self.assertEqual(ctx["provedeno"], "2027-01-14")
        self.assertEqual(ctx["datum_vydani"], "2027-01-20")
        self.assertEqual(ctx["datum_prvniho_vydani"], "2027-01-20")
        self.assertEqual(ctx["datum_dotisku"], "2028-05-10")
        self.assertTrue(ctx["je_dotisk"])
        self.assertEqual(ctx["platnost_do"], "2030-01-20")

        # 3. datum_dotisku < datum_vydani -> ODMÍTNUTO.
        with self.assertRaises(doklady.DocumentValidationError):
            doklady.build_document_context(
                self._base_payload(
                    provedeno="2027-01-14",
                    datum_vydani="2027-01-20",
                    datum_dotisku="2027-01-19",
                ),
                template_kind="osvedceni",
            )

        # 4. Dotisk BEZ doloženého datum_prvniho_vydani / datum_vydani nesmí posunout platnost zpět na datum zkoušky!
        orig = doklady.build_document_context(
            self._base_payload(provedeno="2027-01-14", datum_prvniho_vydani="2027-02-05"),
            template_kind="osvedceni",
            require_examiner_proof=True,
        )
        self.assertEqual(orig["platnost_do"], "2030-02-05")
        with self.assertRaises(doklady.DocumentValidationError) as ctx_reprint_missing:
            doklady.build_document_context(
                self._base_payload(provedeno="2027-01-14", datum_dotisku="2028-03-19"),
                template_kind="osvedceni",
                require_examiner_proof=True,
            )
        self.assertIn("datum_prvniho_vydani", str(ctx_reprint_missing.exception))

        reprint_ok = doklady.build_document_context(
            self._base_payload(
                provedeno="2027-01-14",
                datum_prvniho_vydani="2027-02-05",
                datum_dotisku="2028-03-19",
            ),
            template_kind="osvedceni",
            require_examiner_proof=True,
        )
        self.assertEqual(reprint_ok["platnost_do"], "2030-02-05")
        self.assertEqual(reprint_ok["datum_prvniho_vydani"], "2027-02-05")
        self.assertEqual(reprint_ok["datum_dotisku"], "2028-03-19")
        self.assertTrue(reprint_ok["je_dotisk"])

    def test_typst_templates_contain_unified_guards_and_no_forbidden_citations(self) -> None:
        osv_src = OSVEDCENI_TYP.read_text(encoding="utf-8")
        prot_src = PROTOKOL_TYP.read_text(encoding="utf-8")
        self.assertIn("celkem-otazek != none and int(celkem-otazek) < 10", osv_src)
        self.assertIn("_oral-pct != none and _oral-pct < 80.0", osv_src)
        self.assertIn("Datum prvního vydání", osv_src)
        self.assertIn("odstup_opakovani_dnu", osv_src)
        self.assertIn("NÁVRH DOKLADU K PODPISU (DOSUD NEOPATŘENO PODPISEM)", osv_src)
        self.assertIn("podepsano-qes", osv_src)
        self.assertIn("Dotisk osvědčení vyžaduje explicitně doložené datum prvního vydání", osv_src)
        self.assertIn("Neplatné datum platnost_do:", osv_src)
        self.assertIn("K ústní části zkoušky lze přistoupit až po úspěšné písemné části", prot_src)
        self.assertIn("Dotisk protokolu vyžaduje explicitně doložené datum prvního vydání", prot_src)
        self.assertIn("Neplatné datum platnost_do v protokolu:", prot_src)
        for src in (osv_src, prot_src):
            for pat in (r"§ ?\d", r"194/2022", r"250/2021", r"ČSN"):
                self.assertIsNone(re.search(pat, src), f"Zakázaný řetězec {pat} v šabloně.")

    def test_weighted_arch_requires_80_pct_correct_answers_and_points(self) -> None:
        # 10/20 správných (50 %) s váhami 10x4 + 10x1 (40/50 = 80 % bodů) MUSÍ být odmítnuto pro kladný výsledek!
        weights_50 = [4] * 10 + [1] * 10
        weighted_50pct_correct = self._base_payload(
            spravne_odpovedi=10,
            celkem_otazek=20,
            pisemna_body_dosazene=40,
            pisemna_body_max=50,
            arch_vahy=weights_50,
            skore_pct=80,
            celkovy_vyrok="PROSPĚL",
        )
        for kind in ("protokol", "osvedceni"):
            with self.subTest(kind=kind):
                with self.assertRaises(doklady.DocumentValidationError):
                    doklady.build_document_context(weighted_50pct_correct, template_kind=kind, require_examiner_proof=True)

        # Bridge rovněž odmítne kladný návrh při 10/20 (50 % správných) i přes 40/50 (80 % bodů)!
        with self.assertRaises(ValueError):
            bridge.build_commission_protocol_draft(
                course="AKAD-E2A-ELEKTRO",
                spis="POL-2027-00777",
                cislo_osvedceni="AKAD-2027-00777",
                jmeno="Jan",
                prijmeni="Vážený",
                ucastnik_kod="UC-2027-777",
                provedeno="2027-01-14",
                skore_pct=80,
                spravne_odpovedi=10,
                celkem_otazek=20,
                pisemna_body_dosazene=40,
                pisemna_body_max=50,
                arch_vahy=weights_50,
                predpoklad_vzdelani=True,
                predpoklad_praxe=True,
                predpoklad_zdravotni=True,
                ustni_vyhovujici=4,
                ustni_celkem=5,
                ustni_vysledek="Prospěl",
                celkovy_vyrok="PROSPĚL",
                overil_komisar="Martin Pokorný (3404)",
            )

        # Naopak 16/20 správných (80 %) a 40/50 bodů (80 % — např. 8x4 + 8x1 = 40/50) PROJDE!
        weighted_both_80 = self._base_payload(
            spravne_odpovedi=16,
            celkem_otazek=20,
            pisemna_body_dosazene=40,
            pisemna_body_max=50,
            arch_vahy=weights_50,
            skore_pct=80,
            celkovy_vyrok="PROSPĚL",
        )
        for kind in ("protokol", "osvedceni"):
            ctx_ok = doklady.build_document_context(weighted_both_80, template_kind=kind, require_examiner_proof=True)
            self.assertEqual(ctx_ok["pisemna_spravne_pct"], 80)
            self.assertEqual(ctx_ok["skore_pct"], 80)
            self.assertFalse(ctx_ok["podepsano_qes"])


class TestP1MoodleVerifyCertificateA8(unittest.TestCase):
    """Bod 3 (P1 / A8): Moodle verify_certificate.php vyžaduje záznam prezenční zkoušky/protokolu a správné datum."""

    def test_verify_certificate_stored_in_provision_php_enforces_protocol_and_no_quiz_fallback_for_e2a(self) -> None:
        php_src = PROVISION_PHP.read_text(encoding="utf-8")
        self.assertIn("function polarita_get_verify_certificate_php_source(): string", php_src)
        self.assertIn("function polarita_ensure_verify_certificate_endpoint(): bool", php_src)
        self.assertIn("function polarita_ensure_customcert_view_guard(): bool", php_src)
        self.assertIn("function polarita_can_download_customcert(", php_src)
        self.assertIn("function polarita_get_publish_protocol_php_source(): string", php_src)
        self.assertIn("function polarita_ensure_publish_protocol_helper(): bool", php_src)
        self.assertIn("function polarita_parse_strict_iso_date(", php_src)
        self.assertIn("checkdate($month, $day, $year)", php_src)
        self.assertIn("data prvního vydání originálu dokladu", php_src)
        self.assertNotIn("od <strong>data složení zkoušky</strong>", php_src)
        self.assertNotIn("od data zkoušky uvedeného na originálu", php_src)
        self.assertIn("POLARITA_COMMISSION_DOWNLOAD_GUARD_V1", php_src)
        self.assertIn("polarita_load_commission_protocol_record", php_src)
        self.assertIn("Je evidován pouze písemný arch bez uzavřeného komisionálního protokolu", php_src)
        self.assertIn("Komisionální protokol eviduje záporný výrok NEPROSPĚL.", php_src)
        self.assertIn("Ústní část v komisionálním protokolu je označena jako neúspěšná (oral_passed=false).", php_src)
        self.assertIn("budouci_datum_zkousky", php_src)
        self.assertIn("$validityAnchorDt = $firstIssueDt ?? $examDt;", php_src)
        self.assertIn("Datum prvního vydání:", php_src)
        self.assertIn("Datum dotisku:", php_src)
        self.assertIn("AND q.grade > 0", php_src)
        # U E2A ($hasOfflineExam) je quiz_attempts pouze ve větvi `} else {` (nikdy pro E2A)!
        m_eval = re.search(
            r"^        if \(\$hasOfflineExam\) \{(.*?)^        \} else \{(.*?)^        \}\n",
            php_src,
            flags=re.DOTALL | re.MULTILINE,
        )
        self.assertIsNotNone(m_eval)
        e2a_branch, non_e2a_branch = m_eval.group(1), m_eval.group(2)
        self.assertNotIn("{quiz_attempts}", e2a_branch)
        self.assertIn("{offlinequiz_results}", e2a_branch)
        self.assertIn("{quiz_attempts}", non_e2a_branch)
        # Žádné zakázané citace paragrafů/norem.
        for pat in (r"§ ?\d", r"194/2022", r"250/2021", r"ČSN"):
            self.assertIsNone(re.search(pat, php_src), f"Zakázaný řetězec {pat} v akademie-napln-kurzy.php.")

    def test_bridge_qr_evaluator_enforces_closed_protocol_negative_verdict_future_date_and_first_issue(self) -> None:
        # 1. Samotný písemný arch 16/20 (80 %) BEZ uzavřeného komisionálního protokolu -> NEPLATNÉ (chybi_protokol).
        res_arch_only = bridge.evaluate_certificate_qr_status(
            code="CERT-E2A-ARCH-ONLY",
            issued=True,
            datum_zkousky="2026-12-10",
            datum_vydani="2026-12-12",
            live_online_pct=92.0,
            live_offline_pct=80.0,
            requires_in_person=True,
            has_offline_exam_record=True,
            has_commission_protocol=False,
            today=date(2026, 12, 14),
            course_code="AKAD-E2A-ELEKTRO",
        )
        self.assertFalse(res_arch_only["platne"])
        self.assertEqual(res_arch_only["aktualni_platnost"], "chybi_protokol")

        # 2. Písemný arch 16/20 + záporný protokol (NEPROSPĚL, ústní 60 %, oral_passed=False) -> NEPLATNÉ (neprospel).
        res_negative = bridge.evaluate_certificate_qr_status(
            code="CERT-E2A-NEG",
            issued=True,
            datum_zkousky="2026-12-10",
            datum_vydani="2026-12-12",
            live_online_pct=92.0,
            live_offline_pct=80.0,
            requires_in_person=True,
            has_offline_exam_record=True,
            has_commission_protocol=True,
            oral_passed=False,
            oral_pct=60.0,
            protocol_verdict="NEPROSPĚL",
            today=date(2026, 12, 14),
            course_code="AKAD-E2A-ELEKTRO",
        )
        self.assertFalse(res_negative["platne"])
        self.assertEqual(res_negative["aktualni_platnost"], "neprospel")

        # 3. Budoucí datum zkoušky 2027-01-14 vyhodnocené 2026-12-14 -> NEPLATNÉ (budouci_datum_zkousky).
        res_future = bridge.evaluate_certificate_qr_status(
            code="CERT-E2A-FUTURE",
            issued=True,
            datum_zkousky="2027-01-14",
            datum_vydani="2027-01-14",
            live_online_pct=92.0,
            live_offline_pct=80.0,
            requires_in_person=True,
            has_offline_exam_record=True,
            has_commission_protocol=True,
            oral_passed=True,
            oral_pct=80.0,
            protocol_verdict="PROSPĚL",
            today=date(2026, 12, 14),
            course_code="AKAD-E2A-ELEKTRO",
        )
        self.assertFalse(res_future["platne"])
        self.assertEqual(res_future["aktualni_platnost"], "budouci_datum_zkousky")

        # 4. Kompletní uzavřený protokol z minulosti (16/20 + ústní 4/5 = 80 % + PROSPĚL) + první vydání + dotisk -> PLATNÉ.
        res_with_prot = bridge.evaluate_certificate_qr_status(
            code="CERT-E2A-WITHPROT",
            issued=True,
            datum_zkousky="2027-01-14",
            datum_prvniho_vydani="2027-02-05",
            datum_dotisku="2028-03-19",
            live_online_pct=92.0,
            live_offline_pct=80.0,
            requires_in_person=True,
            has_offline_exam_record=True,
            has_commission_protocol=True,
            oral_passed=True,
            oral_pct=80.0,
            protocol_verdict="PROSPĚL",
            today=date(2028, 3, 19),
            course_code="AKAD-E2A-ELEKTRO",
        )
        self.assertTrue(res_with_prot["platne"])
        self.assertEqual(res_with_prot["aktualni_platnost"], "platne")
        self.assertEqual(res_with_prot["platnost_do"], "2030-02-05")
        self.assertEqual(res_with_prot["datum_dotisku"], "2028-03-19")

    def test_bridge_auto_loads_and_records_failed_attempts_and_fails_closed(self) -> None:
        # A) Jednotná identita přes ucastnik_kod <-> participant_email (NIKDY podle jména — jmenovec NESMÍ být blokován!).
        state: dict[str, object] = {}
        svc = terminy.InMemoryTerminyService(state, threading.RLock())
        svc.enroll_waitlist_atomic(
            term_id="EXAM-E2A-2027-01-14",
            participant_email="karel.opakovani@priklad.cz",
            participant_name="Karel Opakovaný",
            ucastnik_kod="UC-2027-911",
        )
        # Neúspěch zapsán jen s ucastnik_kod -> automaticky se spojí s karel.opakovani@priklad.cz!
        rec_fail = svc.record_failed_exam_attempt(
            ucastnik_kod="UC-2027-911",
            course_code="AKAD-E2A-ELEKTRO",
            failed_exam_date="2027-01-14",
            protocol_no="PROT-FAIL-01",
        )
        self.assertEqual(rec_fail["participant_email"], "karel.opakovani@priklad.cz")
        self.assertEqual(rec_fail["ucastnik_kod"], "UC-2027-911")

        # Stejný student při rezervaci přes e-mail na 2027-01-28 (14 dnů) MUSÍ být zablokován!
        with self.assertRaises(terminy.TermConflictError) as ctx_book_14:
            svc.enroll_waitlist_atomic(
                term_id="EXAM-E2A-2027-01-28",
                participant_email="karel.opakovani@priklad.cz",
                participant_name="Karel Opakovaný",
            )
        self.assertEqual(ctx_book_14.exception.reason, "retest_cooldown_15d")

        # JMENOVEC se stejným jménem, ale jiným e-mailem i jiným ucastnik_kod NESMÍ být blokován ani v bridge, ani v rezervaci!
        namesake_book = svc.enroll_waitlist_atomic(
            term_id="EXAM-E2A-2027-01-28",
            participant_email="jiny.karel@priklad.cz",
            participant_name="Karel Opakovaný",
            ucastnik_kod="UC-2027-999",
        )
        self.assertEqual(namesake_book["status"], "CONFIRMED")
        namesake_draft = bridge.build_commission_protocol_draft(
            course="AKAD-E2A-ELEKTRO",
            spis="POL-2027-00999",
            cislo_osvedceni="AKAD-2027-00999",
            jmeno="Karel",
            prijmeni="Opakovaný",
            ucastnik_kod="UC-2027-999",
            participant_email="jiny.karel@priklad.cz",
            provedeno="2027-01-28",
            skore_pct=85.0,
            spravne_odpovedi=17,
            celkem_otazek=20,
            predpoklad_vzdelani=True,
            predpoklad_praxe=True,
            predpoklad_zdravotni=True,
            ustni_vyhovujici=4,
            ustni_celkem=5,
            ustni_vysledek="Prospěl",
            ustni_hodnoceni="Vyhověl 4/5 (80 %).",
            celkovy_vyrok="PROSPĚL",
            overil_komisar="Martin Pokorný (3404)",
            terminy_backend=svc,
        )
        self.assertTrue(namesake_draft["muze_vydat_osvedceni"])

        # Deduplikace in-place: neúspěch jen s ucastnik_kod (bez waitlist vazby) + následné doplnění e-mailu na týž den -> 1 řádek!
        svc.record_failed_exam_attempt(
            ucastnik_kod="UC-DEDUP-01",
            course_code="AKAD-E2A-ELEKTRO",
            failed_exam_date="2027-01-14",
        )
        svc.record_failed_exam_attempt(
            participant_email="dedup.student@priklad.cz",
            ucastnik_kod="UC-DEDUP-01",
            course_code="AKAD-E2A-ELEKTRO",
            failed_exam_date="2027-01-14",
            protocol_no="PROT-DEDUP-1",
        )
        dedup_rows = svc.list_failed_exam_attempts(
            participant_email="dedup.student@priklad.cz",
            ucastnik_kod="UC-DEDUP-01",
            course_code="AKAD-E2A-ELEKTRO",
        )
        self.assertEqual(len(dedup_rows), 1)
        self.assertEqual(dedup_rows[0]["participant_email"], "dedup.student@priklad.cz")
        self.assertEqual(dedup_rows[0]["ucastnik_kod"], "UC-DEDUP-01")

        # 2027-01-28 (14 dnů) původního studenta bez předání --predchozi-neuspech-datum MUSÍ být bridge zamítnuto!
        with self.assertRaises(bridge.akademie_doklady.DocumentValidationError) as ctx_block:
            bridge.build_commission_protocol_draft(
                course="AKAD-E2A-ELEKTRO",
                spis="POL-2027-00911",
                cislo_osvedceni="AKAD-2027-00911",
                jmeno="Karel",
                prijmeni="Opakovaný",
                ucastnik_kod="UC-2027-911",
                provedeno="2027-01-28",
                skore_pct=85.0,
                spravne_odpovedi=17,
                celkem_otazek=20,
                predpoklad_vzdelani=True,
                predpoklad_praxe=True,
                predpoklad_zdravotni=True,
                ustni_vyhovujici=4,
                ustni_celkem=5,
                ustni_vysledek="Prospěl",
                ustni_hodnoceni="Vyhověl 4/5 (80 %).",
                celkovy_vyrok="PROSPĚL",
                overil_komisar="Martin Pokorný (3404)",
                terminy_backend=svc,
            )
        self.assertIn("15", str(ctx_block.exception))

        # 2027-01-29 (15 dnů) projde!
        ok_day15 = bridge.build_commission_protocol_draft(
            course="AKAD-E2A-ELEKTRO",
            spis="POL-2027-00912",
            cislo_osvedceni="AKAD-2027-00912",
            jmeno="Karel",
            prijmeni="Opakovaný",
            ucastnik_kod="UC-2027-911",
            provedeno="2027-01-29",
            skore_pct=85.0,
            spravne_odpovedi=17,
            celkem_otazek=20,
            predpoklad_vzdelani=True,
            predpoklad_praxe=True,
            predpoklad_zdravotni=True,
            ustni_vyhovujici=4,
            ustni_celkem=5,
            ustni_vysledek="Prospěl",
            ustni_hodnoceni="Vyhověl 4/5 (80 %).",
            celkovy_vyrok="PROSPĚL",
            overil_komisar="Martin Pokorný (3404)",
            terminy_backend=svc,
        )
        self.assertTrue(ok_day15["muze_vydat_osvedceni"])
        self.assertTrue(ok_day15["historie_pokusu_overena"])
        self.assertEqual(ok_day15["odstup_opakovani_dnu"], 15)

        # A2) Vstupní překlep/rozpor (17/20 = 85 % + ústně 4/5 + PROSPĚL, ale skore_pct=75) NESMÍ zapsat neúspěch!
        with tempfile.TemporaryDirectory() as typo_dir:
            typo_store = Path(typo_dir) / "typo_attempts.json"
            typo_args = bridge.build_parser().parse_args([
                "propose-certificate",
                "--course", "AKAD-E2A-ELEKTRO",
                "--spis", "POL-2027-00931",
                "--cislo-osvedceni", "AKAD-2027-00931",
                "--jmeno", "Eva",
                "--prijmeni", "Překlepová",
                "--ucastnik-kod", "UC-2027-931",
                "--provedeno", "2027-01-14",
                "--skore-pct", "75",
                "--spravne-odpovedi", "17",
                "--celkem-otazek", "20",
                "--predpoklad-vzdelani", "ANO",
                "--predpoklad-praxe", "ANO",
                "--predpoklad-zdravotni", "ANO",
                "--ustni-vyhovujici", "4",
                "--ustni-celkem", "5",
                "--ustni-vysledek", "Prospěl",
                "--celkovy-vyrok", "PROSPĚL",
                "--overil-komisar", "Martin Pokorný (3404)",
                "--attempts-store", str(typo_store),
                "--dry-run",
            ])
            with self.assertRaises(ValueError):
                bridge.handle_propose_certificate(typo_args)
            self.assertFalse(typo_store.exists(), "Vstupní překlep/rozpor NESMÍ zapsat falešný neúspěch!")

            # Oprava překlepu na 85 % ve stejný den 2027-01-14 okamžitě projde!
            fixed_args = bridge.build_parser().parse_args([
                "propose-certificate",
                "--course", "AKAD-E2A-ELEKTRO",
                "--spis", "POL-2027-00931",
                "--cislo-osvedceni", "AKAD-2027-00931",
                "--jmeno", "Eva",
                "--prijmeni", "Překlepová",
                "--ucastnik-kod", "UC-2027-931",
                "--provedeno", "2027-01-14",
                "--skore-pct", "85",
                "--spravne-odpovedi", "17",
                "--celkem-otazek", "20",
                "--predpoklad-vzdelani", "ANO",
                "--predpoklad-praxe", "ANO",
                "--predpoklad-zdravotni", "ANO",
                "--ustni-vyhovujici", "4",
                "--ustni-celkem", "5",
                "--ustni-vysledek", "Prospěl",
                "--celkovy-vyrok", "PROSPĚL",
                "--overil-komisar", "Martin Pokorný (3404)",
                "--attempts-store", str(typo_store),
                "--dry-run",
            ])
            rep_fixed = bridge.handle_propose_certificate(fixed_args)
            self.assertEqual(rep_fixed["status"], "ok")

        # A3) Provozní sestavení a publikace protokolu do Moodle (vyžaduje overil_komisar + explicitní oral_passed + 15denní odstup!).
        with tempfile.TemporaryDirectory() as pub_dir:
            pub_store = Path(pub_dir) / "pub_attempts.json"
            # Chybějící overil_komisar nebo chybějící oral_passed u PROSPĚL -> ODMÍTNUTO!
            for missing_desc, extra_flags in (
                ("missing_examiner", ["--oral-passed", "ANO"]),
                ("missing_oral_passed", ["--overil-komisar", "Martin Pokorný (3404)"]),
            ):
                with self.subTest(publish_reject=missing_desc):
                    bad_pub = bridge.build_parser().parse_args([
                        "publish-protocol",
                        "--course", "AKAD-E2A-ELEKTRO",
                        "--cislo-protokolu", "PROT-PUB-BAD",
                        "--provedeno", "2026-12-10",
                        "--datum-prvniho-vydani", "2026-12-12",
                        "--celkovy-vyrok", "PROSPĚL",
                        "--skore-pct", "80",
                        "--spravne-odpovedi", "16",
                        "--celkem-otazek", "20",
                        "--ustni-vyhovujici", "4",
                        "--ustni-celkem", "5",
                        "--overeni-kod", "MOODLECODE01",
                        "--attempts-store", str(pub_store),
                        "--dry-run",
                        *extra_flags,
                    ])
                    with self.assertRaises(ValueError):
                        bridge.handle_publish_protocol(bad_pub)

            # Zapiš neúspěch 2026-11-29 do registru -> publikace PROSPĚL v den 14 (2026-12-13) MUSÍ být zablokována!
            bridge.record_authoritative_failed_attempt(
                course_code="AKAD-E2A-ELEKTRO",
                failed_exam_date="2026-11-29",
                ucastnik_kod="UC-PUB-01",
                participant_email="pub.student@priklad.cz",
                protocol_no="PROT-PUB-FAIL",
                attempts_store_path=pub_store,
            )
            pub_day14_args = bridge.build_parser().parse_args([
                "publish-protocol",
                "--course", "AKAD-E2A-ELEKTRO",
                "--cislo-protokolu", "PROT-PUB-D14",
                "--provedeno", "2026-12-13",
                "--celkovy-vyrok", "PROSPĚL",
                "--skore-pct", "80",
                "--spravne-odpovedi", "16",
                "--celkem-otazek", "20",
                "--ustni-vyhovujici", "4",
                "--ustni-celkem", "5",
                "--oral-passed", "ANO",
                "--overil-komisar", "Martin Pokorný (3404)",
                "--ucastnik-kod", "UC-PUB-01",
                "--overeni-kod", "MOODLECODE01",
                "--attempts-store", str(pub_store),
                "--dry-run",
            ])
            with self.assertRaises(bridge.akademie_doklady.DocumentValidationError):
                bridge.handle_publish_protocol(pub_day14_args)

            # Den 15 (2026-12-14) PROJDE!
            pub_pass_args = bridge.build_parser().parse_args([
                "publish-protocol",
                "--course", "AKAD-E2A-ELEKTRO",
                "--cislo-protokolu", "PROT-PUB-01",
                "--provedeno", "2026-12-14",
                "--datum-prvniho-vydani", "2026-12-14",
                "--celkovy-vyrok", "PROSPĚL",
                "--skore-pct", "80",
                "--spravne-odpovedi", "16",
                "--celkem-otazek", "20",
                "--ustni-vyhovujici", "4",
                "--ustni-celkem", "5",
                "--oral-passed", "ANO",
                "--overil-komisar", "Martin Pokorný (3404)",
                "--ucastnik-kod", "UC-PUB-01",
                "--overeni-kod", "MOODLECODE01",
                "--attempts-store", str(pub_store),
                "--dry-run",
            ])
            pub_pass = bridge.handle_publish_protocol(pub_pass_args)
            self.assertEqual(pub_pass["status"], "dry_run")
            self.assertTrue(pub_pass["history_checked"])
            self.assertEqual(pub_pass["payload"]["celkovy_vyrok"], "PROSPĚL")
            self.assertTrue(pub_pass["payload"]["oral_passed"])

            pub_fail_args = bridge.build_parser().parse_args([
                "publish-protocol",
                "--course", "AKAD-E2A-ELEKTRO",
                "--cislo-protokolu", "PROT-PUB-02",
                "--provedeno", "2026-12-10",
                "--celkovy-vyrok", "NEPROSPĚL",
                "--skore-pct", "80",
                "--spravne-odpovedi", "16",
                "--celkem-otazek", "20",
                "--ustni-vyhovujici", "3",
                "--ustni-celkem", "5",
                "--oral-passed", "NE",
                "--overil-komisar", "Martin Pokorný (3404)",
                "--overeni-kod", "MOODLECODE02",
                "--attempts-store", str(pub_store),
                "--dry-run",
            ])
            pub_fail = bridge.handle_publish_protocol(pub_fail_args)
            self.assertEqual(pub_fail["payload"]["celkovy_vyrok"], "NEPROSPĚL")
            self.assertFalse(pub_fail["payload"]["oral_passed"])

        # A4) Neúplný vstupní návrh (17/20, predpoklad_vzdelani=NE, ale chybí výrok, hodnotitel a zbylé podklady)
        # NESMÍ zapsat definitivní neúspěch do historie!
        with tempfile.TemporaryDirectory() as inc_dir:
            inc_store = Path(inc_dir) / "inc_attempts.json"
            incomplete_args = bridge.build_parser().parse_args([
                "propose-certificate",
                "--course", "AKAD-E2A-ELEKTRO",
                "--spis", "POL-2027-00941",
                "--cislo-osvedceni", "AKAD-2027-00941",
                "--jmeno", "Karel",
                "--prijmeni", "Neúplný",
                "--ucastnik-kod", "UC-2027-941",
                "--provedeno", "2027-01-14",
                "--skore-pct", "85",
                "--spravne-odpovedi", "17",
                "--celkem-otazek", "20",
                "--predpoklad-vzdelani", "NE",
                "--attempts-store", str(inc_store),
                "--dry-run",
            ])
            with self.assertRaises(ValueError):
                bridge.handle_propose_certificate(incomplete_args)
            self.assertFalse(inc_store.exists(), "Neúplný návrh bez výroku a hodnotitele NESMÍ zapsat neúspěch!")

        # A5) Konflikt identity (přepis kódu u téhož e-mailu / 2 různé e-maily na tentýž kód) + retroaktivní zrušení rezervace v 15d okně!
        id_state: dict[str, object] = {}
        id_svc = terminy.InMemoryTerminyService(id_state, threading.RLock())
        # Student si nejprve rezervuje 28. 1. bez ucastnik_kod (jen e-mail) a dříve 14. 1. s e-mailem + kódem:
        id_svc.enroll_waitlist_atomic(
            term_id="EXAM-E2A-2027-01-28",
            participant_email="retro.student@priklad.cz",
            participant_name="Retro Student",
        )
        # Když se zapíše neúspěch 14. 1. s e-mailem i kódem, kolidující rezervace 28. 1. (14 dnů) je automaticky zrušena!
        rec_retro = id_svc.record_failed_exam_attempt(
            participant_email="retro.student@priklad.cz",
            ucastnik_kod="UC-RETRO-1",
            course_code="AKAD-E2A-ELEKTRO",
            failed_exam_date="2027-01-14",
            protocol_no="PROT-RETRO-1",
        )
        self.assertEqual(len(rec_retro["cancelled_waitlist_ids"]), 1)
        wl_after = id_svc.list_waitlist(term_code="EXAM-E2A-2027-01-28")
        self.assertEqual(wl_after[0]["status"], "zruseno_odstupem_15d")
        # Pokus tiše přepsat ucastnik_kod u téhož e-mailu -> ODMÍTNUTO!
        with self.assertRaises(ValueError):
            id_svc.record_failed_exam_attempt(
                participant_email="retro.student@priklad.cz",
                ucastnik_kod="UC-RETRO-JINY",
                course_code="AKAD-E2A-ELEKTRO",
                failed_exam_date="2027-01-14",
            )
        # Pokus přiřadit jiný e-mail ke stejnému kódu -> ODMÍTNUTO!
        with self.assertRaises(ValueError):
            id_svc.record_failed_exam_attempt(
                participant_email="jiny.retro@priklad.cz",
                ucastnik_kod="UC-RETRO-1",
                course_code="AKAD-E2A-ELEKTRO",
                failed_exam_date="2027-01-14",
            )

        # B) Automatický zápis řádně uzavřeného neúspěchu (NEPROSPĚL + hodnotitel + podklady) v CLI do --attempts-store a blokování 14. dne bez vlajky!
        with tempfile.TemporaryDirectory() as tmpdir:
            store_file = Path(tmpdir) / "pokusy.json"
            fail_args = bridge.build_parser().parse_args([
                "propose-certificate",
                "--course", "AKAD-E2A-ELEKTRO",
                "--spis", "POL-2027-00921",
                "--cislo-osvedceni", "AKAD-2027-00921",
                "--jmeno", "Petr",
                "--prijmeni", "Zkoušený",
                "--ucastnik-kod", "UC-2027-921",
                "--provedeno", "2027-01-14",
                "--skore-pct", "75",
                "--spravne-odpovedi", "15",
                "--celkem-otazek", "20",
                "--predpoklad-vzdelani", "ANO",
                "--predpoklad-praxe", "ANO",
                "--predpoklad-zdravotni", "ANO",
                "--celkovy-vyrok", "NEPROSPĚL",
                "--overil-komisar", "Martin Pokorný (3404)",
                "--attempts-store", str(store_file),
                "--dry-run",
            ])
            with self.assertRaises(ValueError):
                bridge.handle_propose_certificate(fail_args)
            self.assertTrue(store_file.exists(), "Řádně uzavřený neúspěšný pokus nebyl automaticky zapsán do autoritativního registru.")

            retry14_args = bridge.build_parser().parse_args([
                "propose-certificate",
                "--course", "AKAD-E2A-ELEKTRO",
                "--spis", "POL-2027-00922",
                "--cislo-osvedceni", "AKAD-2027-00922",
                "--jmeno", "Petr",
                "--prijmeni", "Zkoušený",
                "--ucastnik-kod", "UC-2027-921",
                "--provedeno", "2027-01-28",
                "--skore-pct", "85",
                "--spravne-odpovedi", "17",
                "--celkem-otazek", "20",
                "--predpoklad-vzdelani", "ANO",
                "--predpoklad-praxe", "ANO",
                "--predpoklad-zdravotni", "ANO",
                "--ustni-vyhovujici", "4",
                "--ustni-celkem", "5",
                "--ustni-vysledek", "Prospěl",
                "--celkovy-vyrok", "PROSPĚL",
                "--overil-komisar", "Martin Pokorný (3404)",
                "--attempts-store", str(store_file),
                "--dry-run",
            ])
            with self.assertRaises(bridge.akademie_doklady.DocumentValidationError):
                bridge.handle_propose_certificate(retry14_args)

            retry15_args = bridge.build_parser().parse_args([
                "propose-certificate",
                "--course", "AKAD-E2A-ELEKTRO",
                "--spis", "POL-2027-00923",
                "--cislo-osvedceni", "AKAD-2027-00923",
                "--jmeno", "Petr",
                "--prijmeni", "Zkoušený",
                "--ucastnik-kod", "UC-2027-921",
                "--provedeno", "2027-01-29",
                "--skore-pct", "85",
                "--spravne-odpovedi", "17",
                "--celkem-otazek", "20",
                "--predpoklad-vzdelani", "ANO",
                "--predpoklad-praxe", "ANO",
                "--predpoklad-zdravotni", "ANO",
                "--ustni-vyhovujici", "4",
                "--ustni-celkem", "5",
                "--ustni-vysledek", "Prospěl",
                "--celkovy-vyrok", "PROSPĚL",
                "--overil-komisar", "Martin Pokorný (3404)",
                "--attempts-store", str(store_file),
                "--dry-run",
            ])
            rep15 = bridge.handle_propose_certificate(retry15_args)
            self.assertEqual(rep15["status"], "ok")
            self.assertEqual(rep15["draft_protocol"]["odstup_opakovani_dnu"], 15)

            # C) Nedostupné / poškozené autoritativní úložiště historie pokusů -> FAIL-CLOSED!
            broken_store = Path(tmpdir) / "corrupt.json"
            broken_store.write_text("{not-valid-json", encoding="utf-8")
            broken_args = bridge.build_parser().parse_args([
                "propose-certificate",
                "--course", "AKAD-E2A-ELEKTRO",
                "--spis", "POL-2027-00924",
                "--cislo-osvedceni", "AKAD-2027-00924",
                "--jmeno", "Petr",
                "--prijmeni", "Zkoušený",
                "--ucastnik-kod", "UC-2027-921",
                "--provedeno", "2027-01-29",
                "--skore-pct", "85",
                "--spravne-odpovedi", "17",
                "--celkem-otazek", "20",
                "--predpoklad-vzdelani", "ANO",
                "--predpoklad-praxe", "ANO",
                "--predpoklad-zdravotni", "ANO",
                "--ustni-vyhovujici", "4",
                "--ustni-celkem", "5",
                "--ustni-vysledek", "Prospěl",
                "--celkovy-vyrok", "PROSPĚL",
                "--overil-komisar", "Martin Pokorný (3404)",
                "--attempts-store", str(broken_store),
                "--dry-run",
            ])
            with self.assertRaises(RuntimeError) as ctx_fc:
                bridge.handle_propose_certificate(broken_args)
            self.assertIn("fail-closed", str(ctx_fc.exception).lower())

            # D) Nedostupný backend (simulovaný výpadek DB v terminy_backend) -> FAIL-CLOSED!
            class _BrokenTerminyBackend:
                def list_failed_exam_attempts(self, **kwargs: object) -> list[dict[str, object]]:
                    raise ConnectionError("PostgreSQL connection refused")

            with self.assertRaises(RuntimeError) as ctx_db_fc:
                bridge.build_commission_protocol_draft(
                    course="AKAD-E2A-ELEKTRO",
                    spis="POL-2027-00925",
                    cislo_osvedceni="AKAD-2027-00925",
                    jmeno="Petr",
                    prijmeni="Zkoušený",
                    ucastnik_kod="UC-2027-921",
                    provedeno="2027-01-29",
                    skore_pct=85.0,
                    spravne_odpovedi=17,
                    celkem_otazek=20,
                    predpoklad_vzdelani=True,
                    predpoklad_praxe=True,
                    predpoklad_zdravotni=True,
                    ustni_vyhovujici=4,
                    ustni_celkem=5,
                    ustni_vysledek="Prospěl",
                    celkovy_vyrok="PROSPĚL",
                    overil_komisar="Martin Pokorný (3404)",
                    terminy_backend=_BrokenTerminyBackend(),
                )
            self.assertIn("fail-closed", str(ctx_db_fc.exception).lower())


class TestP205AndA7TerminyIdentityAndCooldown54(unittest.TestCase):
    """Bod 4 (P2-05 + A7): opakované odhlášení ze zrušeného termínu, 15denní odstup v rezervaci a sjednocení 8 ID."""

    def test_a7_all_8_terms_resolve_moodle_and_erp_external_ids_across_reschedule_and_cancel(self) -> None:
        state: dict[str, object] = {}
        svc = terminy.InMemoryTerminyService(state, threading.RLock())
        terms = svc.list_exam_terms(active_only=True)
        self.assertEqual(len(terms), 8)

        for t in terms:
            tid = t["term_id"]
            ext_uid = t["external_uid"]
            leg_uid = t["legacy_moodle_uid"]
            pub_code = t["published_code"]
            for ref in (tid, ext_uid, leg_uid, pub_code, t["term_code"]):
                found = svc.get_exam_term(ref)
                self.assertIsNotNone(found, f"Nerozpoznán identifikátor termínu: {ref}")
                self.assertEqual(found["term_id"], tid)

        # Rezervace přes plné historické Moodle externí UID musí projít a svázat se se stabilním term_id!
        moodle_full_uid = "polarita-exam:AKAD-E2A-ELEKTRO:TERM-E2A-EL-2027-01-14"
        enr = svc.enroll_waitlist_atomic(
            term_code=moodle_full_uid,
            participant_email="a7.student@priklad.cz",
            participant_name="A7 Student",
        )
        self.assertEqual(enr["status"], "CONFIRMED")
        self.assertEqual(enr["term_id"], "EXAM-E2A-2027-01-14")

        # Po posunu času termínu (09:00 -> 13:00) původní Moodle UID i term_id stále najdou tentýž termín!
        moved = svc.reschedule_exam_term(moodle_full_uid, new_start_time="13:00")
        self.assertEqual(moved["term_id"], "EXAM-E2A-2027-01-14")
        self.assertEqual(moved["term_code"], "E2A-2027-01-14-1300")
        self.assertEqual(svc.get_exam_term(moodle_full_uid)["term_code"], "E2A-2027-01-14-1300")

        # Po zrušení přes původní Moodle UID se uzavře rezervace studenta beze ztráty vazby.
        canc = svc.cancel_exam_term(moodle_full_uid, reason="A7 test storno")
        self.assertEqual(canc["status"], "CANCELLED")
        self.assertEqual(canc["affected_confirmed_emails"], ["a7.student@priklad.cz"])

    def test_booking_enforces_15_day_cooldown_exact_boundaries_14_15_16(self) -> None:
        state: dict[str, object] = {}
        svc = terminy.InMemoryTerminyService(state, threading.RLock())
        # Přidej termíny přesně na 15. den (2027-01-29) a 16. den (2027-01-30) vedle existujícího 14. dne (2027-01-28).
        svc.upsert_exam_term({
            "term_id": "EXAM-E2A-2027-01-29",
            "course_code": "AKAD-E2A-ELEKTRO",
            "exam_date": "2027-01-29",
            "start_time": "09:00",
            "capacity": 12,
        })
        svc.upsert_exam_term({
            "term_id": "EXAM-E2A-2027-01-30",
            "course_code": "AKAD-E2A-ELEKTRO",
            "exam_date": "2027-01-30",
            "start_time": "09:00",
            "capacity": 12,
        })

        svc.record_failed_exam_attempt(
            participant_email="opravny@priklad.cz",
            course_code="AKAD-E2A-ELEKTRO",
            failed_exam_date="2027-01-14",
            protocol_no="PROT-FAIL-01",
        )

        # 14. den (2027-01-28) -> ODMÍTNUTO (TermConflictError / retest_cooldown_15d)!
        with self.assertRaises(terminy.TermConflictError) as ctx14:
            svc.enroll_waitlist_atomic(
                term_id="EXAM-E2A-2027-01-28",
                participant_email="opravny@priklad.cz",
                participant_name="Opravný Student",
            )
        self.assertEqual(ctx14.exception.reason, "retest_cooldown_15d")

        # 15. den (2027-01-29) -> POVOLENO!
        r15 = svc.enroll_waitlist_atomic(
            term_id="EXAM-E2A-2027-01-29",
            participant_email="opravny@priklad.cz",
            participant_name="Opravný Student",
        )
        self.assertEqual(r15["status"], "CONFIRMED")

        # 16. den (2027-01-30) -> POVOLENO!
        r16 = svc.enroll_waitlist_atomic(
            term_id="EXAM-E2A-2027-01-30",
            participant_email="opravny@priklad.cz",
            participant_name="Opravný Student",
        )
        self.assertEqual(r16["status"], "CONFIRMED")

    def test_p205_repeated_cancel_on_cancelled_term_in_memory_returns_clean_already_cancelled(self) -> None:
        state: dict[str, object] = {}
        svc = terminy.InMemoryTerminyService(state, threading.RLock())
        t_before = svc.get_exam_term("EXAM-E2A-2027-01-14")
        old_ver = t_before["term_version"]
        svc.enroll_waitlist_atomic(
            term_id="EXAM-E2A-2027-01-14",
            expected_term_version=old_ver,
            participant_email="u01@priklad.cz",
            participant_name="Účastník 1",
        )
        svc.cancel_exam_term("EXAM-E2A-2027-01-14", reason="Zrušeno")

        # Opakované odhlášení bez verze I se starou verzí z doby před stornem -> čisté již zrušeno bez TermConflictError!
        for exp_ver in ("", old_ver):
            with self.subTest(expected_term_version=exp_ver):
                res = svc.cancel_waitlist_atomic(
                    term_code="E2A-2027-01-14-0900",
                    expected_term_version=exp_ver,
                    participant_email="u01@priklad.cz",
                )
                self.assertFalse(res["found"])
                self.assertTrue(res["already_cancelled"])
                self.assertTrue(res["term_cancelled"])
                self.assertEqual(res["status"], "CANCELLED")
                self.assertIsNone(res["promoted_email"])

    def test_p205_and_cooldown_on_real_postgres_18(self) -> None:
        """Skutečný PostgreSQL 18.7: opakované odhlášení zrušeného termínu (s i bez staré verze) a 15denní odstup."""
        if os.environ.get("POLARITA_SKIP_LIVE_PG") == "1":
            self.skipTest("POLARITA_SKIP_LIVE_PG=1")
        probe = subprocess.run(
            [
                "sudo", "-n", "incus", "exec", "-T", "--project", "polarita", "polarita-hq", "--",
                "incus", "exec", "-T", "postgres-test", "--",
                "runuser", "-u", "postgres", "--",
                "psql", "-XqAt", "-d", "db_erp_lhutnik", "-c", "SELECT 1;",
            ],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        if probe.returncode != 0 or probe.stdout.strip() != "1":
            self.skipTest("Živý PostgreSQL přes polarita-hq není dostupný.")

        test_schema = f"polarita_test_i2_{uuid.uuid4().hex[:8]}"

        def run_sql(sql: str) -> str:
            proc = subprocess.run(
                [
                    "sudo", "-n", "incus", "exec", "-T", "--project", "polarita", "polarita-hq", "--",
                    "incus", "exec", "-T", "postgres-test", "--",
                    "runuser", "-u", "postgres", "--",
                    "psql", "-XqAt", "-v", "ON_ERROR_STOP=1", "-d", "db_erp_lhutnik",
                ],
                input=sql,
                capture_output=True,
                text=True,
                timeout=60,
                check=False,
            )
            if proc.returncode != 0:
                raise RuntimeError((proc.stderr or proc.stdout).strip())
            return proc.stdout

        def query_json(select_sql: str) -> list[dict[str, object]]:
            raw = run_sql(f"SELECT coalesce(json_agg(q), '[]'::json)::text FROM ({select_sql}) q;\n")
            line = next((ln.strip() for ln in reversed(raw.splitlines()) if ln.strip().startswith("[")), "[]")
            return json.loads(line) if line else []

        svc = terminy.PgTerminyService(
            run_sql=run_sql,
            query_json=query_json,
            schema=test_schema,
            include_seed=True,
        )
        try:
            run_sql(
                f"CREATE SCHEMA {test_schema};\n"
                f"CREATE TABLE {test_schema}.skoleni_waitlist (\n"
                "  id BIGSERIAL PRIMARY KEY,\n"
                "  term_code TEXT NOT NULL,\n"
                "  course_name TEXT NOT NULL,\n"
                "  capacity INTEGER NOT NULL,\n"
                "  participant_email TEXT NOT NULL,\n"
                "  participant_name TEXT NOT NULL,\n"
                "  status TEXT NOT NULL DEFAULT 'CONFIRMED',\n"
                "  created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),\n"
                "  UNIQUE (term_code, participant_email)\n"
                ");\n"
            )
            svc.ensure_schema(force=True)

            # 1. P2-05 na reálném PG: 1 potvrzený + 1 čekatel (kapacita 1), storno termínu, opakované odhlášení.
            t_orig = svc.get_exam_term("EXAM-E2A-2027-01-14")
            self.assertIsNotNone(t_orig)
            old_ver = t_orig["term_version"]
            svc.enroll_waitlist_atomic(
                term_code="E2A-2027-01-14-0900",
                course_code="AKAD-E2A-ELEKTRO",
                participant_email="pg.i2.u1@priklad.cz",
                participant_name="PG I2 Účastník 1",
            )
            cancelled = svc.cancel_exam_term("EXAM-E2A-2027-01-14", reason="PG I2 P2-05 test")
            self.assertEqual(cancelled["status"], "CANCELLED")

            # Opakované odhlášení bez verze I se starou verzí z doby před zrušením nesmí vyhodit TermConflictError!
            for exp_ver in ("", old_ver):
                w_res = svc.cancel_waitlist_atomic(
                    term_code="E2A-2027-01-14-0900",
                    expected_term_version=exp_ver,
                    participant_email="pg.i2.u1@priklad.cz",
                )
                self.assertFalse(w_res["found"])
                self.assertTrue(w_res["already_cancelled"])
                self.assertTrue(w_res["term_cancelled"])
                self.assertEqual(w_res["status"], "CANCELLED")
                self.assertIsNone(w_res["promoted_email"])

            # 2. 15denní odstup na reálném PG (14. den BLOK, 15. den OK).
            svc.upsert_exam_term({
                "term_id": "EXAM-E2A-2027-01-29",
                "course_code": "AKAD-E2A-ELEKTRO",
                "exam_date": "2027-01-29",
                "start_time": "09:00",
                "capacity": 12,
            })
            svc.record_failed_exam_attempt(
                participant_email="pg.retest@priklad.cz",
                course_code="AKAD-E2A-ELEKTRO",
                failed_exam_date="2027-01-14",
                protocol_no="PROT-PG-FAIL",
            )
            with self.assertRaises(terminy.TermConflictError) as ctx14:
                svc.enroll_waitlist_atomic(
                    term_id="EXAM-E2A-2027-01-28",
                    participant_email="pg.retest@priklad.cz",
                    participant_name="PG Retest",
                )
            self.assertEqual(ctx14.exception.reason, "retest_cooldown_15d")

            ok15 = svc.enroll_waitlist_atomic(
                term_id="EXAM-E2A-2027-01-29",
                participant_email="pg.retest@priklad.cz",
                participant_name="PG Retest",
            )
            self.assertEqual(ok15["status"], "CONFIRMED")
        finally:
            run_sql(f"DROP SCHEMA IF EXISTS {test_schema} CASCADE;")

    def test_portal_waitlist_form_and_handler_forward_ucastnik_kod_and_block_day14(self) -> None:
        portal_mod = _load_module("polarita_vlna34_portal_54", PROD_DIR / "polarita_vlna34_portal.py")
        backend = portal_mod.InMemoryVlna34Backend()
        backend.upsert_exam_term({
            "term_id": "EXAM-E2A-2027-01-29",
            "course_code": "AKAD-E2A-ELEKTRO",
            "exam_date": "2027-01-29",
            "start_time": "09:00",
            "capacity": 12,
        })
        profile = {"pid": "3404", "name": "Martin Pokorný", "email": "martin.pokorny@polarita.cz", "roles": ["admin"]}

        # 1. HTML formulář /skoleni obsahuje pole ucastnik_kod.
        page_html = portal_mod._render_skoleni_page(backend, profile, "")
        self.assertIn('name="ucastnik_kod"', page_html)

        # 2. Neúspěch 14. 1. evidován POUZE pod ucastnik_kod (bez e-mailu):
        backend.record_failed_exam_attempt(
            ucastnik_kod="UC-PORTAL-731",
            course_code="AKAD-E2A-ELEKTRO",
            failed_exam_date="2027-01-14",
            protocol_no="PROT-PORTAL-FAIL",
        )

        # 3. Skutečný POST /skoleni/waitlist s ucastnik_kod na 28. 1. (14 dnů) MUSÍ vrátit HTTP 409!
        import urllib.parse
        form14 = urllib.parse.urlencode({
            "term_id": "EXAM-E2A-2027-01-28",
            "action": "enroll",
            "participant_email": "portal731@priklad.cz",
            "participant_name": "Portál Účastník",
            "ucastnik_kod": "UC-PORTAL-731",
        }).encode("utf-8")
        status14, _, body14 = portal_mod._handle_skoleni_waitlist(
            form14,
            "application/x-www-form-urlencoded",
            backend,
            profile,
            "",
        )
        self.assertEqual(status14, 409, f"Očekáváno HTTP 409 pro 14. den, zjištěno {status14}")
        self.assertIn("15", body14.decode("utf-8", errors="replace"))

        # 4. Stejný POST na 29. 1. (15 dnů) vrací HTTP 200 a uloží ucastnik_kod do waitlistu!
        form15 = urllib.parse.urlencode({
            "term_id": "EXAM-E2A-2027-01-29",
            "action": "enroll",
            "participant_email": "portal731@priklad.cz",
            "participant_name": "Portál Účastník",
            "ucastnik_kod": "UC-PORTAL-731",
        }).encode("utf-8")
        status15, _, _ = portal_mod._handle_skoleni_waitlist(
            form15,
            "application/x-www-form-urlencoded",
            backend,
            profile,
            "",
        )
        self.assertEqual(status15, 200)
        wl_rows = backend.list_waitlist(term_code="EXAM-E2A-2027-01-29")
        self.assertEqual(wl_rows[0]["ucastnik_kod"], "UC-PORTAL-731")

    def test_publish_protocol_resolves_moodle_username_identity_and_blocks_day14_fail_closed(self) -> None:
        from unittest import mock

        with tempfile.TemporaryDirectory() as tmpdir:
            store_file = Path(tmpdir) / "attempts_moodle_id.json"
            bridge.record_authoritative_failed_attempt(
                course_code="AKAD-E2A-ELEKTRO",
                failed_exam_date="2026-11-29",
                participant_email="jan.elektrikar@priklad.cz",
                protocol_no="PROT-FAIL-EMAIL-ONLY",
                attempts_store_path=store_file,
            )

            resolved_stub = {
                "status": "ok",
                "resolve_only": True,
                "course_id": 4,
                "course_code": "AKAD-E2A-ELEKTRO",
                "userid": 7,
                "username": "jan.elektrikar",
                "user_email": "jan.elektrikar@priklad.cz",
                "idnumber": "",
                "ucastnik_kod": "",
                "known_ucastnik_kody": [],
                "cert_codes": ["MOODLECERT07"],
            }
            write_calls: list[dict[str, object]] = []

            def fake_publish(payload, **kwargs):
                write_calls.append(dict(payload))
                return {"status": "ok", "userid": 7, "user_email": "jan.elektrikar@priklad.cz"}

            # 1) Pouze --moodle-username (bez email/ucastnik_kod) v den 14 -> MUSÍ zablokovat a 0 zápisů do Moodle!
            args14 = bridge.build_parser().parse_args([
                "publish-protocol",
                "--course", "AKAD-E2A-ELEKTRO",
                "--cislo-protokolu", "PROT-ONLY-USER-14",
                "--provedeno", "2026-12-13",
                "--datum-prvniho-vydani", "2026-12-13",
                "--celkovy-vyrok", "PROSPĚL",
                "--skore-pct", "90",
                "--spravne-odpovedi", "18",
                "--celkem-otazek", "20",
                "--ustni-vyhovujici", "5",
                "--ustni-celkem", "5",
                "--oral-passed", "ANO",
                "--overil-komisar", "Martin Pokorný (3404)",
                "--moodle-username", "jan.elektrikar",
                "--attempts-store", str(store_file),
            ])
            with mock.patch.object(bridge, "resolve_moodle_protocol_identity", return_value=resolved_stub), \
                 mock.patch.object(bridge, "publish_commission_protocol_to_moodle", side_effect=fake_publish):
                with self.assertRaises(bridge.akademie_doklady.DocumentValidationError):
                    bridge.handle_publish_protocol(args14)
            self.assertEqual(len(write_calls), 0, "Při blokaci 14. dne nesmí proběhnout žádný zápis do Moodle.")

            # 2) Den 15 (2026-12-14) jen přes --moodle-username -> projde a history_checked=True!
            args15 = bridge.build_parser().parse_args([
                "publish-protocol",
                "--course", "AKAD-E2A-ELEKTRO",
                "--cislo-protokolu", "PROT-ONLY-USER-15",
                "--provedeno", "2026-12-14",
                "--datum-prvniho-vydani", "2026-12-14",
                "--celkovy-vyrok", "PROSPĚL",
                "--skore-pct", "90",
                "--spravne-odpovedi", "18",
                "--celkem-otazek", "20",
                "--ustni-vyhovujici", "5",
                "--ustni-celkem", "5",
                "--oral-passed", "ANO",
                "--overil-komisar", "Martin Pokorný (3404)",
                "--moodle-username", "jan.elektrikar",
                "--attempts-store", str(store_file),
            ])
            with mock.patch.object(bridge, "resolve_moodle_protocol_identity", return_value=resolved_stub), \
                 mock.patch.object(bridge, "publish_commission_protocol_to_moodle", side_effect=fake_publish):
                res15 = bridge.handle_publish_protocol(args15)
            self.assertEqual(res15["status"], "ok")
            self.assertTrue(res15["history_checked"])
            self.assertEqual(len(write_calls), 1)
            self.assertEqual(write_calls[0]["participant_email"], "jan.elektrikar@priklad.cz")

            # 3) Moodle uživatel bez e-mailu i bez ucastnik_kod -> FAIL-CLOSED (nikdy history_checked=True)!
            empty_id = {**resolved_stub, "user_email": "", "ucastnik_kod": "", "known_ucastnik_kody": []}
            with mock.patch.object(bridge, "resolve_moodle_protocol_identity", return_value=empty_id), \
                 mock.patch.object(bridge, "publish_commission_protocol_to_moodle", side_effect=fake_publish):
                with self.assertRaises(ValueError):
                    bridge.handle_publish_protocol(args15)
            self.assertEqual(len(write_calls), 1)

    def test_propose_certificate_publish_moodle_resolves_issue_code_before_side_effects(self) -> None:
        from unittest import mock

        with tempfile.TemporaryDirectory() as tmpdir:
            out_dir = Path(tmpdir) / "out"
            store_file = Path(tmpdir) / "attempts.json"
            base_cli = [
                "propose-certificate",
                "--course", "AKAD-E2A-ELEKTRO",
                "--spis", "POL-2026-00881",
                "--cislo-osvedceni", "AKAD-2026-00881",
                "--jmeno", "Jan",
                "--prijmeni", "Elektrikář",
                "--ucastnik-kod", "UC-881",
                "--provedeno", "2026-12-14",
                "--skore-pct", "90",
                "--spravne-odpovedi", "18",
                "--celkem-otazek", "20",
                "--predpoklad-vzdelani", "ANO",
                "--predpoklad-praxe", "ANO",
                "--predpoklad-zdravotni", "ANO",
                "--ustni-vyhovujici", "5",
                "--ustni-celkem", "5",
                "--ustni-vysledek", "Prospěl",
                "--celkovy-vyrok", "PROSPĚL",
                "--overil-komisar", "Martin Pokorný (3404)",
                "--moodle-username", "jan.elektrikar",
                "--publish-moodle",
                "--output-dir", str(out_dir),
                "--attempts-store", str(store_file),
            ]
            render_calls: list[str] = []
            pub_payloads: list[dict[str, object]] = []

            def fake_render(tpl, ctx, dst, **kwargs):
                render_calls.append(tpl)
                dst.parent.mkdir(parents=True, exist_ok=True)
                dst.write_bytes(b"%PDF-1.4\n")
                return dst, "deadbeef"

            def fake_pub(payload, **kwargs):
                pub_payloads.append(dict(payload))
                return {"status": "ok", "userid": 7}

            # 1) Student má 0 issue v mdl_customcert_issues -> fail-closed PŘED vysázením PDF!
            zero_id = {
                "status": "ok",
                "userid": 7,
                "user_email": "jan.elektrikar@priklad.cz",
                "ucastnik_kod": "",
                "known_ucastnik_kody": [],
                "cert_codes": [],
            }
            with mock.patch.object(bridge, "resolve_moodle_protocol_identity", return_value=zero_id), \
                 mock.patch.object(bridge, "render_typst_in_reditelstvi", side_effect=fake_render), \
                 mock.patch.object(bridge, "publish_commission_protocol_to_moodle", side_effect=fake_pub):
                with self.assertRaises(ValueError):
                    bridge.handle_propose_certificate(bridge.build_parser().parse_args(base_cli))
            self.assertEqual(len(render_calls), 0, "Při 0 issue v Moodle se nesmí vysázet žádný PDF.")
            self.assertEqual(len(pub_payloads), 0)

            # 2) Student má právě 1 issue v mdl_customcert_issues -> předá se SKUTEČNÝ Moodle kód (ne POL-AK-...)!
            one_id = {**zero_id, "cert_codes": ["MOODLEISSUE99"]}
            with mock.patch.object(bridge, "resolve_moodle_protocol_identity", return_value=one_id), \
                 mock.patch.object(bridge, "render_typst_in_reditelstvi", side_effect=fake_render), \
                 mock.patch.object(bridge, "publish_commission_protocol_to_moodle", side_effect=fake_pub):
                res = bridge.handle_propose_certificate(bridge.build_parser().parse_args(base_cli))
            self.assertTrue(res["moodle_published"])
            self.assertEqual(len(pub_payloads), 1)
            self.assertEqual(pub_payloads[0]["overeni_kod"], "MOODLEISSUE99")
            self.assertNotEqual(pub_payloads[0]["overeni_kod"], res["overeni_kod"])

    def test_same_day_afternoon_cancel_and_identity_bind_retroactive_fifo_inmemory(self) -> None:
        state: dict[str, object] = {}
        svc = terminy.InMemoryTerminyService(state, threading.RLock())
        # Přidat odpolední termín téhož dne 2027-01-14 13:00 (kapacita 1) a povolený termín den 15 (2027-01-29)
        svc.upsert_exam_term({
            "term_id": "EXAM-E2A-2027-01-14-PM",
            "term_code": "E2A-2027-01-14-1300",
            "course_code": "AKAD-E2A-ELEKTRO",
            "exam_date": "2027-01-14",
            "start_time": "13:00",
            "capacity": 1,
        })
        svc.upsert_exam_term({
            "term_id": "EXAM-E2A-2027-01-29",
            "term_code": "E2A-2027-01-29-0900",
            "course_code": "AKAD-E2A-ELEKTRO",
            "exam_date": "2027-01-29",
            "start_time": "09:00",
            "capacity": 2,
        })
        # 1) Odpolední rezervace téhož dne + čekatel na místě 2:
        #    a) Pokud je ranní neúspěch explicitně vázán na ranní termín (09:00), odpolední (13:00) se zruší a čekatel povýší!
        svc.enroll_waitlist_atomic(
            term_id="EXAM-E2A-2027-01-14-PM",
            participant_email="ranni.neuspech@priklad.cz",
            participant_name="Ranní Neúspěch",
        )
        svc.enroll_waitlist_atomic(
            term_id="EXAM-E2A-2027-01-14-PM",
            participant_email="cekajici.pm@priklad.cz",
            participant_name="Čekající PM",
        )
        svc.record_failed_exam_attempt(
            participant_email="ranni.neuspech@priklad.cz",
            course_code="AKAD-E2A-ELEKTRO",
            failed_exam_date="2027-01-14",
            protocol_no="PROT-MORNING-FAIL",
            failed_term_id="EXAM-E2A-2027-01-14",
        )
        pm_rows = {r["participant_email"]: r["status"] for r in svc.list_waitlist("EXAM-E2A-2027-01-14-PM")}
        self.assertEqual(pm_rows["ranni.neuspech@priklad.cz"].lower(), "zruseno_odstupem_15d")
        self.assertEqual(pm_rows["cekajici.pm@priklad.cz"].upper(), "CONFIRMED")

        #    b) PM-only neúspěch (bez failed_term_id i s explicitním PM failed_term_id) NESMÍ stornovat vlastní PM termín,
        #       ani po následné rezervaci na den 15!
        svc.upsert_exam_term({
            "term_id": "EXAM-E2A-2027-01-14-PM16",
            "term_code": "E2A-2027-01-14-1600",
            "course_code": "AKAD-E2A-ELEKTRO",
            "exam_date": "2027-01-14",
            "start_time": "16:00",
            "capacity": 2,
        })
        svc.enroll_waitlist_atomic(
            term_id="EXAM-E2A-2027-01-14-PM16",
            participant_email="pm851@priklad.cz",
            participant_name="PM Only",
        )
        svc.record_failed_exam_attempt(
            participant_email="pm851@priklad.cz",
            course_code="AKAD-E2A-ELEKTRO",
            failed_exam_date="2027-01-14",
            protocol_no="PROT-PM-ONLY",
        )
        pm16_after = {r["participant_email"]: r["status"] for r in svc.list_waitlist("EXAM-E2A-2027-01-14-PM16")}
        self.assertEqual(pm16_after["pm851@priklad.cz"].upper(), "CONFIRMED")

        svc.enroll_waitlist_atomic(
            term_id="EXAM-E2A-2027-01-14-PM16",
            participant_email="explicit853@priklad.cz",
            participant_name="Explicit PM",
        )
        svc.record_failed_exam_attempt(
            participant_email="explicit853@priklad.cz",
            ucastnik_kod="UC-EXP-853",
            course_code="AKAD-E2A-ELEKTRO",
            failed_exam_date="2027-01-14",
            protocol_no="PROT-PM-EXP",
            failed_term_id="EXAM-E2A-2027-01-14-PM16",
        )
        svc.enroll_waitlist_atomic(
            term_id="EXAM-E2A-2027-01-29",
            participant_email="explicit853@priklad.cz",
            participant_name="Explicit PM",
            ucastnik_kod="UC-EXP-853",
        )
        pm16_exp = {r["participant_email"]: r["status"] for r in svc.list_waitlist("EXAM-E2A-2027-01-14-PM16")}
        self.assertEqual(pm16_exp["explicit853@priklad.cz"].upper(), "CONFIRMED")

        # 2) Identity-bind + P2 manual_review_required:
        #    Neúspěch jen pod ucastnik_kod, dřívější rezervace jen pod e-mailem na den 14 (kapacita 1) + čekatel.
        svc.upsert_exam_term({
            "term_id": "EXAM-E2A-2027-01-28-CAP1",
            "term_code": "E2A-2027-01-28-1400",
            "course_code": "AKAD-E2A-ELEKTRO",
            "exam_date": "2027-01-28",
            "start_time": "14:00",
            "capacity": 1,
        })
        svc.record_failed_exam_attempt(
            ucastnik_kod="UC-BIND-756",
            course_code="AKAD-E2A-ELEKTRO",
            failed_exam_date="2027-01-14",
            protocol_no="PROT-BIND-FAIL",
        )
        svc.enroll_waitlist_atomic(
            term_id="EXAM-E2A-2027-01-28-CAP1",
            participant_email="late756@priklad.cz",
            participant_name="Late 756",
        )
        svc.enroll_waitlist_atomic(
            term_id="EXAM-E2A-2027-01-28-CAP1",
            participant_email="waiter756@priklad.cz",
            participant_name="Waiter 756",
        )
        # Doplnění UC-BIND-756 přímo na zakázaný den 14 -> 409 + označí manual_review_required (bez slepého zrušení cizího místa)
        with self.assertRaises(terminy.TermConflictError):
            svc.enroll_waitlist_atomic(
                term_id="EXAM-E2A-2027-01-28-CAP1",
                participant_email="late756@priklad.cz",
                participant_name="Late 756",
                ucastnik_kod="UC-BIND-756",
            )
        flagged_row = next(r for r in svc.list_waitlist("EXAM-E2A-2027-01-28-CAP1") if r["participant_email"] == "late756@priklad.cz")
        self.assertTrue(flagged_row.get("manual_review_required"))
        self.assertEqual(flagged_row["status"].upper(), "CONFIRMED")
        # Následný opakovaný požadavek samotným e-mailem nesmí tiše projít 200 — musí vrátit konflikt identity_conflict_review!
        with self.assertRaises(terminy.TermConflictError) as ctx_rev:
            svc.enroll_waitlist_atomic(
                term_id="EXAM-E2A-2027-01-28-CAP1",
                participant_email="late756@priklad.cz",
                participant_name="Late 756",
            )
        self.assertEqual(ctx_rev.exception.reason, "identity_conflict_review")
        # První platné propojení e-mail + ucastnik_kod na povolený den 15 (2027-01-29):
        ok15 = svc.enroll_waitlist_atomic(
            term_id="EXAM-E2A-2027-01-29",
            participant_email="late756@priklad.cz",
            participant_name="Late 756",
            ucastnik_kod="UC-BIND-756",
        )
        self.assertEqual(ok15["status"], "CONFIRMED")
        cap1_rows = {r["participant_email"]: r["status"] for r in svc.list_waitlist("EXAM-E2A-2027-01-28-CAP1")}
        self.assertEqual(cap1_rows["late756@priklad.cz"].lower(), "zruseno_odstupem_15d")
        self.assertEqual(cap1_rows["waiter756@priklad.cz"].upper(), "CONFIRMED")

    def test_pg_identity_binding_blocks_typo_uc_before_moodle_and_pdf(self) -> None:
        from unittest import mock

        with tempfile.TemporaryDirectory() as tmpdir:
            store_file = Path(tmpdir) / "binding.json"
            out_dir = Path(tmpdir) / "pdf_out"
            bridge.record_authoritative_failed_attempt(
                course_code="AKAD-E2A-ELEKTRO",
                failed_exam_date="2026-11-29",
                participant_email="jan.elektrikar@priklad.cz",
                ucastnik_kod="UC-2026-542",
                protocol_no="PROT-542-FAIL",
                attempts_store_path=store_file,
            )
            resolved_stub = {
                "status": "ok",
                "resolve_only": True,
                "course_id": 4,
                "course_code": "AKAD-E2A-ELEKTRO",
                "userid": 7,
                "username": "jan.elektrikar",
                "user_email": "jan.elektrikar@priklad.cz",
                "idnumber": "",
                "ucastnik_kod": "",
                "known_ucastnik_kody": [],
                "cert_codes": ["MOODLECERT542"],
            }
            moodle_writes: list[dict[str, object]] = []
            render_calls: list[str] = []

            def fake_pub(payload, **kwargs):
                moodle_writes.append(dict(payload))
                return {"status": "ok", "userid": 7, "previous_snapshot": {"commission_protocol_user_4_7": None}}

            def fake_render(tpl, ctx, dst, **kwargs):
                render_calls.append(tpl)
                dst.parent.mkdir(parents=True, exist_ok=True)
                dst.write_bytes(b"%PDF-1.4\n")
                return dst, "deadbeef"

            # 1) publish-protocol PROSPĚL s překlepem UC-2026-543 -> ValueError, 0 zápisů do Moodle!
            for vyrok, oral_arg in (("PROSPĚL", "ANO"), ("NEPROSPĚL", "NE")):
                pub_args = bridge.build_parser().parse_args([
                    "publish-protocol",
                    "--course", "AKAD-E2A-ELEKTRO",
                    "--cislo-protokolu", f"PROT-TYPO-{vyrok}",
                    "--provedeno", "2026-12-14",
                    "--datum-prvniho-vydani", "2026-12-14",
                    "--celkovy-vyrok", vyrok,
                    "--skore-pct", "90" if vyrok == "PROSPĚL" else "75",
                    "--spravne-odpovedi", "18" if vyrok == "PROSPĚL" else "15",
                    "--celkem-otazek", "20",
                    *(["--ustni-vyhovujici", "5", "--ustni-celkem", "5"] if vyrok == "PROSPĚL" else []),
                    "--oral-passed", oral_arg,
                    "--overil-komisar", "Martin Pokorný (3404)",
                    "--moodle-username", "jan.elektrikar",
                    "--ucastnik-kod", "UC-2026-543",
                    "--attempts-store", str(store_file),
                ])
                with mock.patch.object(bridge, "resolve_moodle_protocol_identity", return_value=resolved_stub), \
                     mock.patch.object(bridge, "publish_commission_protocol_to_moodle", side_effect=fake_pub):
                    with self.assertRaises(ValueError):
                        bridge.handle_publish_protocol(pub_args)
            self.assertEqual(len(moodle_writes), 0, "Překlep v ucastnik_kod nesmí zapsat do Moodle ani pro PROSPĚL ani pro NEPROSPĚL.")

            # 2) propose-certificate --publish-moodle s překlepem UC-2026-543 -> ValueError, 0 PDF a 0 Moodle zápisů!
            prop_args = bridge.build_parser().parse_args([
                "propose-certificate",
                "--course", "AKAD-E2A-ELEKTRO",
                "--spis", "POL-2026-00543",
                "--cislo-osvedceni", "AKAD-2026-00543",
                "--jmeno", "Jan",
                "--prijmeni", "Elektrikář",
                "--ucastnik-kod", "UC-2026-543",
                "--provedeno", "2026-12-14",
                "--skore-pct", "90",
                "--spravne-odpovedi", "18",
                "--celkem-otazek", "20",
                "--predpoklad-vzdelani", "ANO",
                "--predpoklad-praxe", "ANO",
                "--predpoklad-zdravotni", "ANO",
                "--ustni-vyhovujici", "5",
                "--ustni-celkem", "5",
                "--ustni-vysledek", "Prospěl",
                "--celkovy-vyrok", "PROSPĚL",
                "--overil-komisar", "Martin Pokorný (3404)",
                "--moodle-username", "jan.elektrikar",
                "--publish-moodle",
                "--output-dir", str(out_dir),
                "--attempts-store", str(store_file),
            ])
            with mock.patch.object(bridge, "resolve_moodle_protocol_identity", return_value=resolved_stub), \
                 mock.patch.object(bridge, "render_typst_in_reditelstvi", side_effect=fake_render), \
                 mock.patch.object(bridge, "publish_commission_protocol_to_moodle", side_effect=fake_pub):
                with self.assertRaises(ValueError):
                    bridge.handle_propose_certificate(prop_args)
            self.assertEqual(len(render_calls), 0, "Překlep v ucastnik_kod nesmí vysázet žádné PDF.")
            self.assertEqual(len(moodle_writes), 0)

            # 3) Kompenzační rollback Moodle snapshotu při selhání PG zápisu u NEPROSPĚL:
            restored_snaps: list[dict[str, object]] = []
            fail_ok_args = bridge.build_parser().parse_args([
                "publish-protocol",
                "--course", "AKAD-E2A-ELEKTRO",
                "--cislo-protokolu", "PROT-ROLLBACK-TEST",
                "--provedeno", "2026-12-14",
                "--celkovy-vyrok", "NEPROSPĚL",
                "--skore-pct", "75",
                "--spravne-odpovedi", "15",
                "--celkem-otazek", "20",
                "--oral-passed", "NE",
                "--overil-komisar", "Martin Pokorný (3404)",
                "--moodle-username", "jan.elektrikar",
                "--ucastnik-kod", "UC-2026-542",
                "--attempts-store", str(store_file),
            ])
            with mock.patch.object(bridge, "resolve_moodle_protocol_identity", return_value=resolved_stub), \
                 mock.patch.object(bridge, "publish_commission_protocol_to_moodle", side_effect=fake_pub), \
                 mock.patch.object(bridge, "record_authoritative_failed_attempt", side_effect=RuntimeError("PG transient error")), \
                 mock.patch.object(bridge, "restore_moodle_protocol_snapshot", side_effect=lambda snap, **kw: restored_snaps.append(dict(snap))):
                with self.assertRaises(RuntimeError):
                    bridge.handle_publish_protocol(fail_ok_args)
            self.assertEqual(len(restored_snaps), 1, "Při selhání PG po zápisu do Moodle musí proběhnout kompenzační obnova snapshotu.")

    def test_failed_term_id_mismatch_date_course_missing_and_code_conflict_writes_zero_changes(self) -> None:
        from unittest import mock

        state: dict[str, object] = {}
        svc = terminy.InMemoryTerminyService(state, threading.RLock())
        svc.upsert_exam_term({
            "term_id": "EXAM-E2A-2028-01-10",
            "term_code": "E2A-2028-01-10-0900",
            "course_code": "AKAD-E2A-ELEKTRO",
            "exam_date": "2028-01-10",
            "start_time": "09:00",
            "capacity": 2,
        })
        svc.upsert_exam_term({
            "term_id": "EXAM-E2A-2028-01-11-PM",
            "term_code": "E2A-2028-01-11-1600",
            "course_code": "AKAD-E2A-ELEKTRO",
            "exam_date": "2028-01-11",
            "start_time": "16:00",
            "capacity": 1,
        })
        svc.upsert_exam_term({
            "term_id": "EXAM-VED-2028-01-11",
            "term_code": "VED-2028-01-11-0900",
            "course_code": "AKAD-E2A-VEDOUCI",
            "exam_date": "2028-01-11",
            "start_time": "09:00",
            "capacity": 2,
        })
        svc.enroll_waitlist_atomic(
            term_id="EXAM-E2A-2028-01-11-PM",
            participant_email="mismatch856@priklad.cz",
            participant_name="Mismatch 856",
        )
        svc.enroll_waitlist_atomic(
            term_id="EXAM-E2A-2028-01-11-PM",
            participant_email="wait856@priklad.cz",
            participant_name="Wait 856",
        )

        # 1) Datum 2028-01-11 + omylem ID termínu z 2028-01-10 09:00 -> ValueError, 0 změn, 0 FIFO povýšení!
        with self.assertRaises(ValueError) as c1:
            svc.record_failed_exam_attempt(
                participant_email="mismatch856@priklad.cz",
                course_code="AKAD-E2A-ELEKTRO",
                failed_exam_date="2028-01-11",
                failed_term_id="EXAM-E2A-2028-01-10",
            )
        self.assertIn("POLARITA_TERM_MISMATCH", str(c1.exception))

        # 2) Rozpor kurzu (VED termín pro zkoušku E2A téhož dne) -> ValueError, 0 změn!
        with self.assertRaises(ValueError) as c2:
            svc.record_failed_exam_attempt(
                participant_email="mismatch856@priklad.cz",
                course_code="AKAD-E2A-ELEKTRO",
                failed_exam_date="2028-01-11",
                failed_term_id="EXAM-VED-2028-01-11",
            )
        self.assertIn("POLARITA_TERM_MISMATCH", str(c2.exception))

        # 3) Neexistující failed_term_id -> ValueError, 0 změn!
        with self.assertRaises(ValueError) as c3:
            svc.record_failed_exam_attempt(
                participant_email="mismatch856@priklad.cz",
                course_code="AKAD-E2A-ELEKTRO",
                failed_exam_date="2028-01-11",
                failed_term_id="EXAM-NEEXISTUJE-999",
            )
        self.assertIn("POLARITA_TERM_MISMATCH", str(c3.exception))

        # 4) Rozpor mezi failed_term_id a failed_term_code (různé termíny) -> ValueError, 0 změn!
        with self.assertRaises(ValueError) as c4:
            svc.record_failed_exam_attempt(
                participant_email="mismatch856@priklad.cz",
                course_code="AKAD-E2A-ELEKTRO",
                failed_exam_date="2028-01-11",
                failed_term_id="EXAM-E2A-2028-01-11-PM",
                failed_term_code="E2A-2028-01-10-0900",
            )
        self.assertIn("POLARITA_TERM_MISMATCH", str(c4.exception))

        # Ověř 0 zápisů do historie neúspěchů a zachovaný stav PM rezervace + čekatele!
        self.assertEqual(svc.list_failed_exam_attempts(participant_email="mismatch856@priklad.cz"), [])
        pm_st = {r["participant_email"]: r["status"] for r in svc.list_waitlist("EXAM-E2A-2028-01-11-PM")}
        self.assertEqual(pm_st["mismatch856@priklad.cz"].upper(), "CONFIRMED")
        self.assertEqual(pm_st["wait856@priklad.cz"].upper(), "WAITLISTED")

        # 5) handle_publish_protocol s rozporným --failed-term-id -> odmítnuto PŘED zápisem do Moodle (0 Moodle zápisů)!
        moodle_writes: list[dict[str, object]] = []
        pub_args = bridge.build_parser().parse_args([
            "publish-protocol",
            "--course", "AKAD-E2A-ELEKTRO",
            "--cislo-protokolu", "PROT-MISMATCH-856",
            "--provedeno", "2028-01-11",
            "--celkovy-vyrok", "NEPROSPĚL",
            "--skore-pct", "70",
            "--spravne-odpovedi", "14",
            "--celkem-otazek", "20",
            "--oral-passed", "NE",
            "--overil-komisar", "Martin Pokorný (3404)",
            "--moodle-username", "mismatch856",
            "--failed-term-id", "EXAM-E2A-2028-01-10",
        ])
        pub_args.terminy_backend = svc
        stub_id = {
            "status": "ok",
            "userid": 99,
            "user_email": "mismatch856@priklad.cz",
            "ucastnik_kod": "",
            "known_ucastnik_kody": [],
            "cert_codes": [],
        }
        with mock.patch.object(bridge, "resolve_moodle_protocol_identity", return_value=stub_id), \
             mock.patch.object(bridge, "publish_commission_protocol_to_moodle", side_effect=lambda p, **kw: moodle_writes.append(dict(p))):
            with self.assertRaises(ValueError):
                bridge.handle_publish_protocol(pub_args)
        self.assertEqual(len(moodle_writes), 0, "Rozporný failed_term_id nesmí zapsat do Moodle.")

        # 6) PG SQL builder obsahuje všechny pojistky POLARITA_TERM_MISMATCH!
        pg_sql = terminy.build_record_failed_attempt_pg_sql(
            "polarita_vlna34",
            participant_email="mismatch856@priklad.cz",
            course_code="AKAD-E2A-ELEKTRO",
            failed_exam_date="2028-01-11",
            failed_term_id="EXAM-E2A-2028-01-10",
        )
        self.assertIn("POLARITA_TERM_MISMATCH", pg_sql)
        self.assertIn("coalesce(v_term.exam_date, '') <> v_dt", pg_sql)
        self.assertIn("upper(coalesce(v_term.course_code, '')) <> upper(v_cc)", pg_sql)


if __name__ == "__main__":
    unittest.main()
