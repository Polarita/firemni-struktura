#!/usr/bin/env python3
"""Auditní ověřovací sada pro vlnu I-3 (R4 Kniha objektu a Š1–Š2 Dílenský terminál):
- P1 (1): Žádné automatické kladné razítko výstupní kontroly (AWAITING_QC -> record_label_output_qc).
- P1 (2): Žádné zkracování identifikátorů (S/N, Spis, ID), šířka levého sloupce <= 66 mm i pro široké
          znaky, URL-encoding parametrů QR a veřejné ověření konkrétní verze štítku bez úniku spisu.
- P1 (3): Přechod bez falešného schválení legacy-auto záznamů (`druh_potvrzen`) a omezení rozsahu
          přílohy (1 příloha -> 1 zařízení, případně explicitní `vice_zarizeni` + `rozsah_zarizeni`).
- P1 (4): Kompletní aplikační cesta technika přes `server.py` + `spisy.html` + `spisy.js` bez ručního SQL.
- P1 (5): Transakční serializace souběhu dvou klientů (`pg_advisory_xact_lock`), idempotence a ochrana
          proti přepsání novější opravy opožděným opakováním (`409 konflikt`).
"""

from __future__ import annotations

from datetime import date, timedelta
import hashlib
import http.client
import importlib.util
from io import BytesIO
import json
from pathlib import Path
import re
import sys
import tempfile
import threading
import unittest
from urllib.parse import parse_qs, urlsplit
import xml.etree.ElementTree as ET

ROOT = Path(__file__).resolve().parents[1]
PROD_DIR = ROOT / "nasazeni" / "produkce"
KERNEL_DIR = ROOT / "nasazeni" / "test" / "metadata-schema-kernel"


def _load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Nelze načíst modul z {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


dilna_mod = _load_module("i3_polarita_dilensky_terminal", PROD_DIR / "polarita_dilensky_terminal.py")
if str(KERNEL_DIR) not in sys.path:
    sys.path.insert(0, str(KERNEL_DIR))
kniha_mod = _load_module("i3_kniha", KERNEL_DIR / "kniha.py")


# --- Nezávislý dekodér QR matice přímo z SVG vektorů (bez sdílení kódu s kodérem) ---

_DEC_M_SPECS = {
    1: (21, 10, 1, 16, 0, 0, ()),
    2: (25, 16, 1, 28, 0, 0, (6, 18)),
    3: (29, 26, 1, 44, 0, 0, (6, 22)),
    4: (33, 18, 2, 32, 0, 0, (6, 26)),
    5: (37, 24, 2, 43, 0, 0, (6, 30)),
    6: (41, 16, 4, 27, 0, 0, (6, 34)),
    7: (45, 18, 4, 31, 0, 0, (6, 22, 38)),
    8: (49, 22, 2, 38, 2, 39, (6, 24, 42)),
    9: (53, 22, 3, 36, 2, 37, (6, 26, 46)),
    10: (57, 26, 4, 43, 1, 44, (6, 28, 50)),
}


def _gf_exp_log_tables() -> tuple[list[int], list[int]]:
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


_GF_EXP, _GF_LOG = _gf_exp_log_tables()


def _gf_mul(a: int, b: int) -> int:
    if a == 0 or b == 0:
        return 0
    return _GF_EXP[_GF_LOG[a] + _GF_LOG[b]]


def _rs_syndromes_are_zero(codeword_block: list[int], ec_len: int) -> bool:
    for i in range(ec_len):
        alpha = _GF_EXP[i]
        val = 0
        for coeff in codeword_block:
            val = _gf_mul(val, alpha) ^ coeff
        if val != 0:
            return False
    return True


def _bch15_syndrome(fmt_bits: int) -> int:
    unmasked = fmt_bits ^ 0x5412
    rem = unmasked
    for shift in range(4, -1, -1):
        if rem & (1 << (shift + 10)):
            rem ^= 0x537 << shift
    return rem & 0x3FF


def _bch18_syndrome(ver_bits: int) -> int:
    rem = ver_bits
    for shift in range(5, -1, -1):
        if rem & (1 << (shift + 12)):
            rem ^= 0x1F25 << shift
    return rem & 0xFFF


def _extract_qr_matrix_from_svg(svg_bytes: bytes) -> tuple[list[list[int]], tuple[float, float, float, float]]:
    root = ET.fromstring(svg_bytes)
    ns = "{http://www.w3.org/2000/svg}"
    qr_group = next((elem for elem in root.iter(f"{ns}g") if elem.attrib.get("id") == "qr-code"), None)
    if qr_group is None:
        raise AssertionError("V SVG chybí skupina <g id='qr-code'>.")
    n = int(qr_group.attrib["data-qr-modules"])
    quiet = int(qr_group.attrib["data-qr-quiet"])
    box_x, box_y, box_w, box_h = [float(v) for v in qr_group.attrib["data-qr-box"].split(",")]
    assert abs(box_w - box_h) < 1e-6
    mod = box_w / float(n + 2 * quiet)
    path_elem = qr_group.find(f"{ns}path")
    if path_elem is None or not path_elem.attrib.get("d"):
        raise AssertionError("V <g id='qr-code'> chybí vektorový <path>.")

    d_str = path_elem.attrib["d"]
    mat = [[0] * n for _ in range(n)]
    min_x, min_y = float("inf"), float("inf")
    max_x, max_y = float("-inf"), float("-inf")
    cmd_re = re.compile(r"M([0-9.]+)\s+([0-9.]+)h([0-9.]+)v([0-9.]+)h-([0-9.]+)z")
    matches = list(cmd_re.finditer(d_str))
    assert len(matches) > 20

    for m in matches:
        mx, my, rw, rh = float(m.group(1)), float(m.group(2)), float(m.group(3)), float(m.group(4))
        assert abs(rh - mod) < 1e-3
        min_x = min(min_x, mx)
        min_y = min(min_y, my)
        max_x = max(max_x, mx + rw)
        max_y = max(max_y, my + rh)
        r = round((my - box_y) / mod) - quiet
        c_start = round((mx - box_x) / mod) - quiet
        run_len = round(rw / mod)
        assert 0 <= r < n and 0 <= c_start and c_start + run_len <= n
        for c in range(c_start, c_start + run_len):
            mat[r][c] = 1

    return mat, (min_x, min_y, max_x, max_y)


def _decode_qr_matrix_independent(mat: list[list[int]]) -> str:
    size = len(mat)
    assert (size - 17) % 4 == 0
    version = (size - 17) // 4
    exp_size, ec_len, g1_b, g1_d, g2_b, g2_d, align = _DEC_M_SPECS[version]
    assert size == exp_size

    for top, left in ((0, 0), (0, size - 7), (size - 7, 0)):
        for dr in range(-1, 8):
            for dc in range(-1, 8):
                r, c = top + dr, left + dc
                if 0 <= r < size and 0 <= c < size:
                    in_outer = 0 <= dr <= 6 and 0 <= dc <= 6
                    expected = 1 if (in_outer and (dr in (0, 6) or dc in (0, 6) or (2 <= dr <= 4 and 2 <= dc <= 4))) else 0
                    assert mat[r][c] == expected

    for i in range(8, size - 8):
        assert mat[6][i] == (1 if i % 2 == 0 else 0)
        assert mat[i][6] == (1 if i % 2 == 0 else 0)
    assert mat[size - 8][8] == 1

    fmt1 = 0
    for r, c in (
        (8, 0), (8, 1), (8, 2), (8, 3), (8, 4), (8, 5),
        (8, 7), (8, 8), (7, 8),
        (5, 8), (4, 8), (3, 8), (2, 8), (1, 8), (0, 8),
    ):
        fmt1 = (fmt1 << 1) | mat[r][c]
    fmt2 = 0
    for i in range(14, 7, -1):
        fmt2 = (fmt2 << 1) | mat[size - 15 + i][8]
    for i in range(7, -1, -1):
        fmt2 = (fmt2 << 1) | mat[8][size - 1 - i]

    assert fmt1 == fmt2
    assert _bch15_syndrome(fmt1) == 0
    unmasked_fmt = (fmt1 ^ 0x5412) >> 10
    ecc_bits = (unmasked_fmt >> 3) & 0x3
    mask_id = unmasked_fmt & 0x7
    assert ecc_bits == 0b00

    if version >= 7:
        v1 = 0
        v2 = 0
        for i in range(18):
            a = i // 3
            b = size - 11 + (i % 3)
            v1 |= mat[a][b] << i
            v2 |= mat[b][a] << i
        assert v1 == v2 and _bch18_syndrome(v1) == 0 and (v1 >> 12) == version

    is_func = [[False] * size for _ in range(size)]
    for top, left in ((0, 0), (0, size - 7), (size - 7, 0)):
        for dr in range(-1, 8):
            for dc in range(-1, 8):
                r, c = top + dr, left + dc
                if 0 <= r < size and 0 <= c < size:
                    is_func[r][c] = True
    for i in range(size):
        is_func[6][i] = True
        is_func[i][6] = True
    for i, ar in enumerate(align):
        for j, ac in enumerate(align):
            if (i == 0 and j == 0) or (i == 0 and j == len(align) - 1) or (i == len(align) - 1 and j == 0):
                continue
            for dr in range(-2, 3):
                for dc in range(-2, 3):
                    is_func[ar + dr][ac + dc] = True
    for i in range(9):
        is_func[8][i] = True
        is_func[i][8] = True
    for i in range(size - 8, size):
        is_func[8][i] = True
        is_func[i][8] = True
    if version >= 7:
        for i in range(18):
            a = i // 3
            b = size - 11 + (i % 3)
            is_func[a][b] = True
            is_func[b][a] = True

    def mask_fn(m_id: int, r: int, c: int) -> bool:
        if m_id == 0:
            return (r + c) % 2 == 0
        if m_id == 1:
            return r % 2 == 0
        if m_id == 2:
            return c % 3 == 0
        if m_id == 3:
            return (r + c) % 3 == 0
        if m_id == 4:
            return ((r // 2) + (c // 3)) % 2 == 0
        if m_id == 5:
            return ((r * c) % 2) + ((r * c) % 3) == 0
        if m_id == 6:
            return (((r * c) % 2) + ((r * c) % 3)) % 2 == 0
        return (((r + c) % 2) + ((r * c) % 3)) % 2 == 0

    bits: list[int] = []
    upward = True
    right = size - 1
    while right >= 1:
        if right == 6:
            right = 5
        for step in range(size):
            r = (size - 1 - step) if upward else step
            for dx in range(2):
                c = right - dx
                if not is_func[r][c]:
                    bits.append(mat[r][c] ^ (1 if mask_fn(mask_id, r, c) else 0))
        upward = not upward
        right -= 2

    total_cw = g1_b * (g1_d + ec_len) + g2_b * (g2_d + ec_len)
    codewords = []
    for i in range(total_cw):
        val = 0
        for j in range(8):
            val = (val << 1) | bits[i * 8 + j]
        codewords.append(val)

    data_lens = [g1_d] * g1_b + [g2_d] * g2_b
    num_blocks = len(data_lens)
    blocks_data: list[list[int]] = [[] for _ in range(num_blocks)]
    blocks_ec: list[list[int]] = [[] for _ in range(num_blocks)]
    pos = 0
    for i in range(max(data_lens)):
        for b_idx in range(num_blocks):
            if i < data_lens[b_idx]:
                blocks_data[b_idx].append(codewords[pos])
                pos += 1
    for _ in range(ec_len):
        for b_idx in range(num_blocks):
            blocks_ec[b_idx].append(codewords[pos])
            pos += 1

    for b_idx in range(num_blocks):
        assert _rs_syndromes_are_zero(blocks_data[b_idx] + blocks_ec[b_idx], ec_len)

    data_bits: list[int] = []
    for blk in blocks_data:
        for cw in blk:
            for s in range(7, -1, -1):
                data_bits.append((cw >> s) & 1)

    def read_int(start: int, width: int) -> int:
        out = 0
        for k in range(width):
            out = (out << 1) | data_bits[start + k]
        return out

    assert read_int(0, 4) == 0b0100
    count_w = 16 if version >= 10 else 8
    byte_len = read_int(4, count_w)
    return bytes(read_int(4 + count_w + i * 8, 8) for i in range(byte_len)).decode("utf-8")


class _InMemoryR4Store:
    """Thread-safe paměťová simulace SQL funkcí R4 pro test aplikační cesty a souběhu přes server.py."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.sanony: dict[str, dict] = {}
        self.revize: list[dict] = []
        self._rev_seq = 0

    def add_sanon(self, priloha: str, case_id: str, otisk: str, dokument: int, stav: str = "ocr-hotovo",
                  druh: str | None = None, potvrzen: bool = False, zdroj: str = "neklasifikovano") -> None:
        self.sanony[priloha] = {
            "priloha": priloha,
            "case_id": case_id,
            "otisk": otisk,
            "vystup_sha256": otisk[::-1],
            "dokument": dokument,
            "stav": stav,
            "druh_dokumentu": druh,
            "druh_potvrzen": potvrzen,
            "druh_zdroj": zdroj,
            "vice_zarizeni": False,
            "rozsah_zarizeni": [],
            "prijato": "2026-12-14T10:00:00+01:00",
            "termin": "2026-12-16T10:00:00+01:00",
            "bajtu": 4200,
        }

    def query(self, _data, sql: str, **params):
        with self.lock:
            if "oznac_druh_sanonu" in sql:
                s = self.sanony.get(params["id"])
                if not s or s["case_id"] != params["kod"]:
                    return False
                vice = params.get("vice") == "true"
                rozsah = [x for x in str(params.get("rozsah_csv") or "").split(",") if x] if vice else []
                s["druh_dokumentu"] = params["druh"]
                s["druh_potvrzen"] = True
                s["druh_zdroj"] = "potvrzeno-technikem"
                s["vice_zarizeni"] = vice
                s["rozsah_zarizeni"] = rozsah
                return True
            if "FROM polarita_test_spisy.potvrzeni_sanonu" in sql and "WHERE p.priloha" in sql:
                s = self.sanony.get(params["id"])
                return dict(s) if (s and s["case_id"] == params["kod"]) else None
            if "FROM polarita_test_spisy.potvrzeni_sanonu" in sql:
                return [dict(s) for s in self.sanony.values() if s["case_id"] == params["kod"]]
            if "FROM polarita_test_spisy.kniha_objektu_historie" in sql:
                out = [dict(r) for r in self.revize if r["case_id"] == params["kod"]]
                out.sort(key=lambda r: (r["objekt"], r["zarizeni"], r["revize"], r["verze"]), reverse=True)
                return out
            if "FROM polarita_test_spisy.kniha_objektu r" in sql and "AND r.objekt=" in sql:
                for r in reversed(self.revize):
                    if r["case_id"] == params["kod"] and r["objekt"] == params["objekt"] and r["zarizeni"] == params["zarizeni"] and r["je_aktualni_verze"]:
                        return dict(r)
                return None
            if "FROM polarita_test_spisy.kniha_objektu r" in sql:
                return [dict(r) for r in self.revize if r["case_id"] == params["kod"] and r["je_aktualni_verze"]]
            if "zapis_revizi" in sql:
                return self._zapis(params)
            if "oprav_revizi" in sql:
                return self._oprav(params)
            raise AssertionError(f"Neočekávaný SQL dotaz: {sql}")

    def _valid_sanon(self, params: dict) -> dict | None:
        s = self.sanony.get(params["priloha"])
        if not s or s["case_id"] != params["kod"]:
            return None
        if s["stav"] != "ocr-hotovo" or not s["druh_potvrzen"]:
            return None
        if str(s["druh_dokumentu"] or "").lower() not in {"revizni-zprava", "revize"}:
            return None
        return s

    def _scope_ok(self, s: dict, params: dict) -> bool:
        for r in self.revize:
            other = self.sanony[r["priloha"]]
            same_doc = (
                r["priloha"] == s["priloha"]
                or other["otisk"] == s["otisk"]
                or (s.get("vystup_sha256") and other.get("vystup_sha256") == s["vystup_sha256"])
            )
            if same_doc and (r["case_id"] != params["kod"] or r["revize"] != params["revize"]):
                return False
        if s["vice_zarizeni"]:
            return params["zarizeni"] in s["rozsah_zarizeni"] or f"{params['objekt']}/{params['zarizeni']}" in s["rozsah_zarizeni"]
        for r in self.revize:
            other = self.sanony[r["priloha"]]
            same_doc = (
                r["priloha"] == s["priloha"]
                or other["otisk"] == s["otisk"]
                or (s.get("vystup_sha256") and other.get("vystup_sha256") == s["vystup_sha256"])
            )
            if same_doc and (r["objekt"], r["zarizeni"]) != (params["objekt"], params["zarizeni"]):
                return False
        return True

    def _zapis(self, params: dict) -> str:
        s = self._valid_sanon(params)
        if s is None:
            return "doklad"
        if not self._scope_ok(s, params):
            return "rozsah"
        slot = [r for r in self.revize if (r["case_id"], r["objekt"], r["zarizeni"], r["revize"]) == (params["kod"], params["objekt"], params["zarizeni"], params["revize"])]
        active = next((r for r in slot if r["je_aktualni_verze"]), None)
        if active is None:
            self._rev_seq += 1
            self.revize.append({
                "case_id": params["kod"],
                "revize_id": f"00000000-0000-4000-8000-{self._rev_seq:012d}",
                "objekt": params["objekt"],
                "zarizeni": params["zarizeni"],
                "revize": params["revize"],
                "upozornit": params["upozornit"],
                "platnost": params["platnost"],
                "priloha": params["priloha"],
                "dokument": s["dokument"],
                "verze": len(slot) + 1,
                "je_aktualni_verze": True,
                "nahrazuje_revizi_id": None,
                "duvod_opravy": "",
                "idempotency_klic": "",
                "stav": "ve-lhute",
            })
            return "ulozeno"
        if (active["priloha"], active["upozornit"], active["platnost"]) == (params["priloha"], params["upozornit"], params["platnost"]):
            return "ulozeno"
        return "kolize"

    def _oprav(self, params: dict) -> str:
        s = self._valid_sanon(params)
        if s is None:
            return "doklad"
        if not self._scope_ok(s, params):
            return "rozsah"
        slot = [r for r in self.revize if (r["case_id"], r["objekt"], r["zarizeni"], r["revize"]) == (params["kod"], params["objekt"], params["zarizeni"], params["revize"])]
        stara = next((r for r in slot if r["je_aktualni_verze"]), None)
        if stara is None:
            return "nenalezeno"
        klic = str(params.get("idempotency_klic") or "").strip()
        ocek_v = int(params["ocekavana_verze"]) if params.get("ocekavana_verze") else None
        ocek_id = params.get("ocekavana_revize_id") or None
        if klic:
            if stara["idempotency_klic"] == klic:
                return "jiz-opraveno" if (stara["priloha"], stara["upozornit"], stara["platnost"]) == (params["priloha"], params["upozornit"], params["platnost"]) else "konflikt"
            if any(r["idempotency_klic"] == klic for r in slot):
                return "konflikt"
        if ocek_v is not None and stara["verze"] != ocek_v:
            if stara["verze"] == ocek_v + 1 and (stara["priloha"], stara["upozornit"], stara["platnost"], stara["duvod_opravy"]) == (params["priloha"], params["upozornit"], params["platnost"], params["duvod_opravy"]):
                return "jiz-opraveno"
            return "konflikt"
        if ocek_id is not None and stara["revize_id"] != ocek_id:
            if stara["nahrazuje_revizi_id"] == ocek_id and (stara["priloha"], stara["upozornit"], stara["platnost"], stara["duvod_opravy"]) == (params["priloha"], params["upozornit"], params["platnost"], params["duvod_opravy"]):
                return "jiz-opraveno"
            return "konflikt"
        if (stara["priloha"], stara["upozornit"], stara["platnost"]) == (params["priloha"], params["upozornit"], params["platnost"]):
            return "jiz-opraveno"
        if ocek_v is None and ocek_id is None:
            if any((not r["je_aktualni_verze"]) and (r["priloha"], r["upozornit"], r["platnost"]) == (params["priloha"], params["upozornit"], params["platnost"]) for r in slot):
                return "konflikt"
        stara["je_aktualni_verze"] = False
        self._rev_seq += 1
        self.revize.append({
            "case_id": params["kod"],
            "revize_id": f"00000000-0000-4000-8000-{self._rev_seq:012d}",
            "objekt": params["objekt"],
            "zarizeni": params["zarizeni"],
            "revize": params["revize"],
            "upozornit": params["upozornit"],
            "platnost": params["platnost"],
            "priloha": params["priloha"],
            "dokument": s["dokument"],
            "verze": max(r["verze"] for r in slot) + 1,
            "je_aktualni_verze": True,
            "nahrazuje_revizi_id": stara["revize_id"],
            "duvod_opravy": params["duvod_opravy"],
            "idempotency_klic": klic,
            "stav": "ve-lhute",
        })
        return "opraveno"


class TestR4KnihaObjektuI3(unittest.TestCase):
    """P1 (3), (4), (5) · R4: bez výchozího typu, legacy-auto, rozsah, aplikační cesta a souběh."""

    def test_r4_sql_js_html_server_enforce_confirmation_scope_concurrency_and_ui(self) -> None:
        sanony_sql = (KERNEL_DIR / "sanony.sql").read_text(encoding="utf-8")
        kniha_sql = (KERNEL_DIR / "kniha.sql").read_text(encoding="utf-8")
        kniha_py = (KERNEL_DIR / "kniha.py").read_text(encoding="utf-8")
        server_py = (KERNEL_DIR / "server.py").read_text(encoding="utf-8")
        spisy_js = (KERNEL_DIR / "spisy.js").read_text(encoding="utf-8")
        spisy_html = (KERNEL_DIR / "spisy.html").read_text(encoding="utf-8")
        zkouska_sql = (KERNEL_DIR / "zkouska_knihy.sql").read_text(encoding="utf-8")

        self.assertNotIn("DEFAULT 'revizni-zprava'", sanony_sql)
        self.assertNotIn("DEFAULT 'revizni-zprava'", kniha_sql)
        self.assertNotIn('or "revizni-zprava"', kniha_py)
        self.assertNotIn('|| "revizni-zprava"', spisy_js)

        for needle in (
            "druh_potvrzen boolean NOT NULL DEFAULT false",
            "legacy-auto",
            "potvrzeno-technikem",
            "vice_zarizeni boolean NOT NULL DEFAULT false",
            "rozsah_zarizeni text[]",
        ):
            self.assertIn(needle, sanony_sql)
            self.assertIn(needle, kniha_sql)

        for needle in (
            "pg_advisory_xact_lock",
            "polarita.revize.sha|",
            "_over_rozsah_a_zamkni_revizi",
            "r.spis <> spis_id OR r.revize <> provedena",
            "ocekavana_verze",
            "ocekavana_revize_id",
            "idempotency_klic",
            "RETURN 'konflikt'",
            "RETURN 'jiz-opraveno'",
            "RETURN 'rozsah'",
            "PRIMARY KEY (spis,objekt,zarizeni,revize,verze)",
        ):
            self.assertIn(needle, kniha_sql)

        # P1 (4): aplikační cesta v server.py, spisy.html a spisy.js + korektní popisky historie
        self.assertIn("kniha.potvrdit_druh", server_py)
        self.assertIn("kniha.historie", server_py)
        self.assertIn('id="kniha-oprava"', spisy_html)
        self.assertIn('id="duvod-opravy"', spisy_html)
        self.assertIn('id="historie-revizi"', spisy_html)
        self.assertIn("/druh", spisy_js)
        self.assertIn("/historie", spisy_js)
        self.assertIn("r.druh_potvrzen === true", spisy_js)
        self.assertIn("čeká na potvrzení druhu — neurčuje další termín", spisy_js)
        self.assertIn("historická verze (překonána)", spisy_js)
        self.assertIn("dřívější platná revize — nahrazena novějším datem", spisy_js)
        self.assertIn("aktivniRevizeIds.has(h.revize_id)", spisy_js)
        self.assertIn("urcuje_aktivni_termin", kniha_sql)
        self.assertIn("ocekavana_verze", spisy_js)
        portal_py = (PROD_DIR / "polarita_vlna34_portal.py").read_text(encoding="utf-8")
        self.assertIn("m14b.LabelRegistryPgStore(", portal_py)
        self.assertIn("id_legacy", zkouska_sql)
        self.assertIn("id_vice", zkouska_sql)
        self.assertIn("id_cizi_stejne_sha", zkouska_sql)

    def test_r4_python_validator_rejects_unclassified_and_legacy_auto(self) -> None:
        rejected = [
            {"dokument": 100, "stav": "ocr-hotovo"},
            {"dokument": 101, "stav": "ocr-hotovo", "druh_dokumentu": None, "druh_potvrzen": False},
            {"dokument": 102, "stav": "ocr-hotovo", "druh_dokumentu": "", "druh_potvrzen": True},
            {"dokument": 103, "stav": "ocr-hotovo", "druh_dokumentu": "revizni-zprava", "druh_potvrzen": False, "druh_zdroj": "legacy-auto"},
            {"dokument": 104, "stav": "ocr-hotovo", "druh_dokumentu": "revizni-zprava"},  # chybí druh_potvrzen=True
            {"dokument": 105, "stav": "ocr-hotovo", "druh_dokumentu": "faktura", "druh_potvrzen": True},
            {"dokument": 106, "stav": "ke-kontrole", "druh_dokumentu": "revizni-zprava", "druh_potvrzen": True},
            {"dokument": 107, "stav": "ocr-hotovo", "druh_dokumentu": "revizni-zprava", "druh_potvrzen": True, "objekt": ""},
        ]
        for row in rejected:
            ok, _ = kniha_mod.over_zpusobilost_prilohy(row)
            self.assertFalse(ok, msg=f"Příloha neměla projít: {row}")

        ok, _ = kniha_mod.over_zpusobilost_prilohy(
            {
                "dokument": 200,
                "stav": "ocr-hotovo",
                "druh_dokumentu": "revizni-zprava",
                "druh_potvrzen": True,
                "druh_zdroj": "potvrzeno-technikem",
                "objekt": "OBJ-01",
            }
        )
        self.assertTrue(ok)

    def test_r4_end_to_end_technician_api_path_scope_and_two_client_concurrency(self) -> None:
        """P1 (3)+(4)+(5): kompletní průchod bez ručního SQL + souběh 2 klientů + ochrana proti přepsání v4."""
        store = _InMemoryR4Store()
        kod = "POL-2026-00910"
        p1 = "11111111-1111-4111-8111-111111111111"
        p2 = "22222222-2222-4222-8222-222222222222"
        p3 = "33333333-3333-4333-8333-333333333333"
        p4 = "44444444-4444-4444-8444-444444444444"
        p_multi = "55555555-5555-4555-8555-555555555555"

        # 1. Nová příloha po OCR bez potvrzeného druhu (druh=NULL, druh_potvrzen=False)
        store.add_sanon(p1, kod, "a" * 64, 101)
        store.add_sanon(p2, kod, "b" * 64, 102)
        store.add_sanon(p3, kod, "c" * 64, 103)
        store.add_sanon(p4, kod, "d" * 64, 104)
        store.add_sanon(p_multi, kod, "e" * 64, 105)

        orig_query = kniha_mod.query
        kniha_mod.query = store.query
        try:
            # Bez potvrzení druhu -> 409 doklad
            with self.assertRaises(kniha_mod.Problem) as err_unconf:
                kniha_mod.zaznam(None, kod, {
                    "objekt": "HALA-1", "zarizeni": "R1", "priloha": p1,
                    "revize": "2026-12-10", "upozornit": "2027-01-15", "platnost": "2027-02-01",
                })
            self.assertEqual(err_unconf.exception.status, 409)

            # 2. Technik potvrdí druh přes aplikační endpoint (potvrdit_druh) bez ručního SQL
            for pid in (p1, p2, p3, p4):
                conf = kniha_mod.potvrdit_druh(None, kod, pid, {"druh_dokumentu": "revizni-zprava"})
                self.assertTrue(conf["druh_potvrzen"])
                self.assertEqual(conf["druh_zdroj"], "potvrzeno-technikem")

            # 3. Souběžný identický zápis dvou klientů -> oba úspěch bez chyby pkey, vznikne jediná v1
            results_zapis: list = []
            barrier = threading.Barrier(2)

            def worker_zapis():
                barrier.wait()
                results_zapis.append(kniha_mod.zaznam(None, kod, {
                    "objekt": "HALA-1", "zarizeni": "R1", "priloha": p1,
                    "revize": "2026-12-10", "upozornit": "2027-01-15", "platnost": "2027-02-01",
                }))

            t1 = threading.Thread(target=worker_zapis)
            t2 = threading.Thread(target=worker_zapis)
            t1.start(); t2.start(); t1.join(); t2.join()
            self.assertEqual(results_zapis, [{"stav": "ulozeno"}, {"stav": "ulozeno"}])
            self.assertEqual(len(kniha_mod.historie(None, kod)), 1)

            # 4. Rozsah dokladu: tutéž přílohu p1 nelze použít pro jiné zařízení R2 (-> 409)
            with self.assertRaises(kniha_mod.Problem) as err_scope:
                kniha_mod.zaznam(None, kod, {
                    "objekt": "HALA-1", "zarizeni": "R2", "priloha": p1,
                    "revize": "2026-12-10", "upozornit": "2027-01-15", "platnost": "2027-02-15",
                })
            self.assertEqual(err_scope.exception.status, 409)

            # Explicitní vice_zarizeni + rozsah_zarizeni povolí M1, M2 ve STEJNÝ den, ale odmítne M3 i jiný den!
            kniha_mod.potvrdit_druh(None, kod, p_multi, {
                "druh_dokumentu": "revizni-zprava", "vice_zarizeni": True, "rozsah_zarizeni": ["M1", "M2"],
            })
            self.assertEqual(kniha_mod.zaznam(None, kod, {
                "objekt": "HALA-1", "zarizeni": "M1", "priloha": p_multi,
                "revize": "2026-12-10", "upozornit": "2027-01-15", "platnost": "2027-02-15",
            })["stav"], "ulozeno")
            self.assertEqual(kniha_mod.zaznam(None, kod, {
                "objekt": "HALA-1", "zarizeni": "M2", "priloha": p_multi,
                "revize": "2026-12-10", "upozornit": "2027-01-15", "platnost": "2027-02-15",
            })["stav"], "ulozeno")
            with self.assertRaises(kniha_mod.Problem) as err_m3:
                kniha_mod.zaznam(None, kod, {
                    "objekt": "HALA-1", "zarizeni": "M3", "priloha": p_multi,
                    "revize": "2026-12-10", "upozornit": "2027-01-15", "platnost": "2027-02-15",
                })
            self.assertEqual(err_m3.exception.status, 409)
            # Stejný vice_zarizeni doklad v jiný den (11. 12. místo 10. 12.) -> 409 rozsah!
            with self.assertRaises(kniha_mod.Problem) as err_diff_day:
                kniha_mod.zaznam(None, kod, {
                    "objekt": "HALA-1", "zarizeni": "M1", "priloha": p_multi,
                    "revize": "2026-12-11", "upozornit": "2027-01-15", "platnost": "2027-03-15",
                })
            self.assertEqual(err_diff_day.exception.status, 409)

            # Souběh dvou různých spisů se SHODNÝM SHA-256 originálu i výstupu -> jen jeden projde, druhý 409!
            kod_b = "POL-2026-00911"
            p_race_a = "66666666-6666-4666-8666-666666666661"
            p_race_b = "66666666-6666-4666-8666-666666666662"
            shared_sha = "9" * 64
            store.add_sanon(p_race_a, kod, shared_sha, 501)
            store.add_sanon(p_race_b, kod_b, shared_sha, 502)
            kniha_mod.potvrdit_druh(None, kod, p_race_a, {"druh_dokumentu": "revizni-zprava"})
            kniha_mod.potvrdit_druh(None, kod_b, p_race_b, {"druh_dokumentu": "revizni-zprava"})
            cross_outcomes: list[tuple[str, int | str]] = []
            b_cross = threading.Barrier(2)

            def worker_cross(case_code: str, obj_code: str, pid: str):
                b_cross.wait()
                try:
                    res = kniha_mod.zaznam(None, case_code, {
                        "objekt": obj_code, "zarizeni": "Z1", "priloha": pid,
                        "revize": "2026-12-10", "upozornit": "2027-01-15", "platnost": "2027-02-15",
                    })
                    cross_outcomes.append(("ok", res["stav"]))
                except kniha_mod.Problem as exc:
                    cross_outcomes.append(("err", exc.status))

            tc1 = threading.Thread(target=worker_cross, args=(kod, "OBJ-A", p_race_a))
            tc2 = threading.Thread(target=worker_cross, args=(kod_b, "OBJ-B", p_race_b))
            tc1.start(); tc2.start(); tc1.join(); tc2.join()
            self.assertEqual(cross_outcomes.count(("ok", "ulozeno")), 1)
            self.assertEqual(cross_outcomes.count(("err", 409)), 1)

            # 5. Dvě souběžné odlišné opravy ze stejného základu v1 -> jedna opraveno (v2), druhá 409 konflikt (NE 404!)
            outcomes: list[tuple[str, int | str]] = []
            b2 = threading.Barrier(2)

            def worker_oprav(pid: str, platnost: str, klic: str):
                b2.wait()
                try:
                    res = kniha_mod.zaznam(None, kod, {
                        "objekt": "HALA-1", "zarizeni": "R1", "priloha": pid,
                        "revize": "2026-12-10", "upozornit": "2027-01-20", "platnost": platnost,
                        "oprava": True, "duvod_opravy": f"Souběžná oprava {platnost}",
                        "ocekavana_verze": 1, "idempotency_klic": klic,
                    })
                    outcomes.append(("ok", res["stav"]))
                except kniha_mod.Problem as exc:
                    outcomes.append(("err", exc.status))

            ta = threading.Thread(target=worker_oprav, args=(p2, "2027-02-10", "klic-a"))
            tb = threading.Thread(target=worker_oprav, args=(p3, "2027-02-17", "klic-b"))
            ta.start(); tb.start(); ta.join(); tb.join()
            self.assertIn(("ok", "opraveno"), outcomes)
            self.assertIn(("err", 409), outcomes)
            self.assertNotIn(("err", 404), outcomes)

            # 6. Posun na v3 (2027-02-17) a pak na v4 (2027-03-01); opožděné opakování starší opravy (2027-02-17)
            #    MUSÍ vrátit 409 konflikt a ponechat platnost 2027-03-01 bez vytvoření v5!
            cur = [r for r in kniha_mod.prehled(None, kod) if r["zarizeni"] == "R1"][0]
            self.assertEqual(cur["verze"], 2)
            kniha_mod.zaznam(None, kod, {
                "objekt": "HALA-1", "zarizeni": "R1", "priloha": p3,
                "revize": "2026-12-10", "upozornit": "2027-02-01", "platnost": "2027-02-17",
                "oprava": True, "duvod_opravy": "Oprava v3 na 17.2.", "ocekavana_verze": 2, "idempotency_klic": "klic-v3",
            })
            kniha_mod.zaznam(None, kod, {
                "objekt": "HALA-1", "zarizeni": "R1", "priloha": p4,
                "revize": "2026-12-10", "upozornit": "2027-02-10", "platnost": "2027-03-01",
                "oprava": True, "duvod_opravy": "Finální oprava v4 na 1.3.", "ocekavana_verze": 3, "idempotency_klic": "klic-v4",
            })
            # Opožděné opakování v3 (i bez ocekavana_verze a i se zastaralou ocekavana_verze=2) -> 409 konflikt!
            for stale_extra in ({}, {"ocekavana_verze": 2}, {"idempotency_klic": "klic-v3"}):
                with self.assertRaises(kniha_mod.Problem) as err_stale:
                    kniha_mod.zaznam(None, kod, {
                        "objekt": "HALA-1", "zarizeni": "R1", "priloha": p3,
                        "revize": "2026-12-10", "upozornit": "2027-02-01", "platnost": "2027-02-17",
                        "oprava": True, "duvod_opravy": "Opožděné opakování v3",
                        **stale_extra,
                    })
                self.assertEqual(err_stale.exception.status, 409)

            cur_after = [r for r in kniha_mod.prehled(None, kod) if r["zarizeni"] == "R1"][0]
            self.assertEqual(cur_after["verze"], 4)
            self.assertEqual(cur_after["platnost"], "2027-03-01")
            r1_hist = [r for r in kniha_mod.historie(None, kod) if r["zarizeni"] == "R1"]
            self.assertEqual(len(r1_hist), 4)
            self.assertEqual(sum(1 for r in r1_hist if r["je_aktualni_verze"]), 1)
        finally:
            kniha_mod.query = orig_query


class TestS1S2DilenskyTerminalI3(unittest.TestCase):
    """P1 (1) & P1 (2) · Š1–Š2: žádný auto-QC, plné ID/S/N, šířka <= 66 mm, URL-encoded QR, veřejné ověření."""

    def _prepare_signed_unit(
        self,
        *,
        unit_id: str = "U-I3-01",
        serial: str = "RH-2026-901",
        type_designation: str = "ROZVADEC-NN-BYTOVY",
        manufacturer_name: str = "Polarita s.r.o.",
        product_standard: str = "vyrobkova-norma-rozvadece-nn",
        spool_dir: Path | None = None,
        label_store=None,
        is_sample_mode: bool = False,
    ) -> tuple[dilna_mod.WorkshopTerminalService, str, date]:
        today = date(2026, 12, 14)
        ws = dilna_mod.WorkshopTerminalService(
            label_spool_dir=spool_dir,
            label_store=label_store,
            is_sample_mode=is_sample_mode,
        )
        ws.set_person_competence(1001, True)
        ws.set_person_competence(1002, True)
        ws.register_instrument(
            {
                "evidencni_cislo": "MER-E2A-001",
                "stav": "aktivni",
                "kalibrace_cislo": "KL-2026-0412",
                "kalibrace_platna_do": (today + timedelta(days=180)).isoformat(),
            }
        )
        ws.register_unit(
            dilna_mod.SwitchboardUnit(
                unit_id=unit_id,
                case_id="POL-2026-00910",
                serial_number=serial,
                type_designation=type_designation,
                design_verification_ref="DES-2026-00910",
                passport_ref="PAS-2026-00910-V1",
                manufacturer_name=manufacturer_name,
                datum_vyroby="2026-12-14",
                product_standard=product_standard,
                template_version="S4-LABEL-2026.2",
            )
        )
        ver = ws.open_verification(unit_id=unit_id, verifier_person_no=1002)
        for pt in dilna_mod.VERIFICATION_POINTS:
            code = pt["code"]
            kwargs = {
                "verification_id": ver["verification_id"],
                "point_code": code,
                "verdict": "VYHOVUJE",
                "performed_by_person_no": 1002,
                "test_date": today,
            }
            if code == "SHOCK_PROTECTION_PE":
                kwargs.update(method="MEASUREMENT", instrument_code="MER-E2A-001", measured_value="0.04", measured_unit="Ohm")
            elif code == "DIELECTRIC_PROPERTIES":
                kwargs.update(method="ELECTRICAL_TEST", instrument_code="MER-E2A-001", measured_value="500", measured_unit="MOhm")
            elif code == "WIRING_FUNCTION":
                kwargs.update(method="FUNCTION_TEST")
            else:
                kwargs.update(method="VISUAL")
            ws.record_verification_point(**kwargs)
        closed = ws.close_verification(
            verification_id=ver["verification_id"],
            label_photo_keys=["garage://s4/i3/stitek.jpg"],
            test_date=today,
        )
        ws.sign_declaration_and_unlock_labels(
            declaration_id=closed["declaration"]["declaration_id"],
            signer_person_no=1001,
        )
        return ws, ver["verification_id"], today

    def _assert_svg_geometry_and_decode_qr(self, svg_bytes: bytes) -> tuple[str, list[str], list[str]]:
        svg_text = svg_bytes.decode("utf-8")
        self.assertNotIn(">QR</text>", svg_text)

        root = ET.fromstring(svg_bytes)
        ns = "{http://www.w3.org/2000/svg}"
        self.assertEqual(root.attrib.get("width"), "100mm")
        self.assertEqual(root.attrib.get("height"), "60mm")
        self.assertEqual(root.attrib.get("viewBox"), "0 0 100 60")

        left_group = next(g for g in root.iter(f"{ns}g") if g.attrib.get("id") == "label-text-left")
        left_texts: list[str] = []
        for t in left_group.findall(f"{ns}text"):
            x = float(t.attrib["x"])
            y = float(t.attrib["y"])
            fs = float(t.attrib["font-size"])
            mono = t.attrib.get("font-family") == "monospace"
            bold = t.attrib.get("font-weight") == "bold"
            est_w = dilna_mod._estimate_text_width_mm(t.text or "", fs, mono=mono, bold=bold)
            self.assertGreaterEqual(x, 4.0)
            self.assertLessEqual(x + est_w, 65.0, msg=f"Levý text přesáhl 65 mm: {t.text!r} ({x + est_w:.2f} mm)")
            self.assertGreaterEqual(y, 4.0)
            self.assertLessEqual(y, 46.5)
            left_texts.append(t.text or "")

        bottom_group = next(g for g in root.iter(f"{ns}g") if g.attrib.get("id") == "label-bottom-meta")
        bottom_texts: list[str] = []
        for t in bottom_group.findall(f"{ns}text"):
            x = float(t.attrib["x"])
            y = float(t.attrib["y"])
            fs = float(t.attrib["font-size"])
            est_w = dilna_mod._estimate_text_width_mm(t.text or "", fs, mono=True)
            self.assertGreaterEqual(x, 4.0)
            self.assertLessEqual(x + est_w, 95.0, msg=f"Spodní text přesáhl 95 mm: {t.text!r} ({x + est_w:.2f} mm)")
            self.assertGreaterEqual(y, 48.0)
            self.assertLessEqual(y, 57.5)
            bottom_texts.append(t.text or "")

        qr_mat, (min_x, min_y, max_x, max_y) = _extract_qr_matrix_from_svg(svg_bytes)
        self.assertGreater(min_x, 70.5)
        self.assertLess(max_x, 95.5)
        self.assertGreater(min_y, 8.5)
        self.assertLess(max_y, 33.5)
        decoded_url = _decode_qr_matrix_independent(qr_mat)
        return decoded_url, left_texts, bottom_texts

    def test_p1_2_no_identifier_truncation_wide_glyphs_url_encoding_and_distinct_serials(self) -> None:
        with tempfile.TemporaryDirectory(prefix="test_i3_svg_") as tmp:
            # 1. Dvě dlouhá S/N lišící se jen na konci (00987 vs 00988) MUSÍ zůstat 100 % rozlišitelná bez '…'!
            sn_a = "ROZVADEC-PRUMYSLOVY-HLAVNI-2026-HALA-SEVER-00987"
            sn_b = "ROZVADEC-PRUMYSLOVY-HLAVNI-2026-HALA-SEVER-00988"
            svgs = {}
            for tag, sn in (("a", sn_a), ("b", sn_b)):
                ws, _, _ = self._prepare_signed_unit(
                    unit_id=f"U-LONG-{tag}",
                    serial=sn,
                    type_designation="ROZVADEC-NN-PRUMYSLOVY-EXTRA-DLOUHY-NAZEV-PRO-OVERENI",
                    manufacturer_name="Elektrotechnická montážní společnost Západní Čechy a.s.",
                    spool_dir=Path(tmp),
                )
                job = ws.print_label(unit_id=f"U-LONG-{tag}", label_type="CE_NAMEPLATE", person_no=1002, output_dir=tmp)
                svg = Path(job["artwork_path"]).read_bytes()
                qr_url, left_lines, bottom_lines = self._assert_svg_geometry_and_decode_qr(svg)
                svgs[tag] = (job, left_lines, bottom_lines, qr_url)

                joined_left = " ".join(left_lines)
                joined_left_nospace = "".join(left_lines)
                joined_bottom = "".join(bottom_lines)
                self.assertNotIn("…", joined_left, f"Na štítku nesmí být výpustka '…': {left_lines}")
                self.assertNotIn("…", joined_bottom, f"Ve spodní liště nesmí být výpustka '…': {bottom_lines}")
                self.assertIn("Elektrotechnická montážní společnost Západní Čechy a.s.", joined_left)
                self.assertIn("ROZVADEC-NN-PRUMYSLOVY-EXTRA-DLOUHY-NAZEV-PRO-OVERENI", joined_left_nospace)
                self.assertIn(sn, joined_left_nospace, f"S/N bylo zkráceno v levém sloupci: {left_lines}")
                self.assertIn(job["label_id"], joined_bottom, f"ID štítku bylo zkráceno ve spodní liště: {bottom_lines}")
                self.assertTrue(qr_url.startswith("https://www.polarita.cz/dilna/stitek/overit?"))
                qs = parse_qs(urlsplit(qr_url).query)
                self.assertEqual(qs["sn"], [sn])
                self.assertEqual(qs["id"], [job["label_id"]])
                self.assertEqual(qs["verze"], ["1"])

            self.assertNotEqual("".join(svgs["a"][1]), "".join(svgs["b"][1]))
            self.assertNotEqual("".join(svgs["a"][2]), "".join(svgs["b"][2]))

            # 2. Široké znaky 'WWW MMM WWW MMM WWW MMM WWW MMM' nesmí přesáhnout 65 mm ani dostat výpustku
            ws_wide, _, _ = self._prepare_signed_unit(
                unit_id="U-WIDE",
                serial="RH-2026-901",
                manufacturer_name="WWW MMM WWW MMM WWW MMM WWW MMM",
                spool_dir=Path(tmp),
            )
            job_w = ws_wide.print_label(unit_id="U-WIDE", label_type="CE_NAMEPLATE", person_no=1002, output_dir=tmp)
            _qr_w, left_w, _bot_w = self._assert_svg_geometry_and_decode_qr(Path(job_w["artwork_path"]).read_bytes())
            self.assertNotIn("…", " ".join(left_w))
            self.assertIn("WWW MMM WWW MMM WWW MMM WWW MMM", " ".join(left_w))

            # 3. Speciální znaky v S/N ('RAD 1 + 2&3') musí přežít URL-encoding i dekódování QR!
            special_sn = "RAD 1 + 2&3"
            ws_sp, _, _ = self._prepare_signed_unit(unit_id="U-SPEC", serial=special_sn, spool_dir=Path(tmp))
            job_sp = ws_sp.print_label(unit_id="U-SPEC", label_type="CE_NAMEPLATE", person_no=1002, output_dir=tmp)
            qr_sp, left_sp, _ = self._assert_svg_geometry_and_decode_qr(Path(job_sp["artwork_path"]).read_bytes())
            self.assertIn(special_sn, "".join(left_sp))
            qs_sp = parse_qs(urlsplit(qr_sp).query)
            self.assertEqual(qs_sp["sn"], [special_sn])
            self.assertEqual(qs_sp["id"], [job_sp["label_id"]])
            st, data = ws_sp.handle_label_verify_request(qr_sp)
            self.assertEqual(st, 200)
            self.assertEqual(data["serial_number"], special_sn)
            self.assertEqual(data["stav"], "NEVYDANO")
            self.assertNotIn("case_id", data)

            # 4. Nerealisticky dlouhý identifikátor nebo výrobce -> 422 místo tichého zkrácení '…'
            ws_too_long, _, _ = self._prepare_signed_unit(
                unit_id="U-TOOBIG",
                serial="X" * 140,
                spool_dir=Path(tmp),
            )
            with self.assertRaises(dilna_mod.TerminalProblem) as err_big:
                ws_too_long.print_label(unit_id="U-TOOBIG", label_type="CE_NAMEPLATE", person_no=1002, output_dir=tmp)
            self.assertEqual(err_big.exception.status, 422)
            self.assertEqual(err_big.exception.error_code, "IDENTIFIKATOR_PRILIS_DLOUHY")

            ws_long_mfr, _, _ = self._prepare_signed_unit(
                unit_id="U-BIGMFR",
                serial="RH-2026-901",
                manufacturer_name="W" * 150,
                spool_dir=Path(tmp),
            )
            with self.assertRaises(dilna_mod.TerminalProblem) as err_mfr:
                ws_long_mfr.print_label(unit_id="U-BIGMFR", label_type="CE_NAMEPLATE", person_no=1002, output_dir=tmp)
            self.assertEqual(err_mfr.exception.status, 422)
            self.assertEqual(err_mfr.exception.error_code, "TEXT_STITKU_PRILIS_DLOUHY")

    def test_p1_1_and_p1_2_no_auto_qc_two_stage_release_and_public_version_verify_after_revoke(self) -> None:
        with tempfile.TemporaryDirectory(prefix="test_i3_qc_") as tmp:
            shared_store = dilna_mod.InMemoryLabelRegistryStore()
            ws, ver_id, today = self._prepare_signed_unit(spool_dir=Path(tmp), label_store=shared_store, is_sample_mode=True)
            job = ws.print_label(unit_id="U-I3-01", label_type="CE_NAMEPLATE", person_no=1002, output_dir=tmp)
            artwork_file = Path(job["artwork_path"])
            orig_bytes = artwork_file.read_bytes()
            orig_sha = job["artwork_sha256"]

            # (A) Smazaný / prázdný / změněný soubor a simulované printer_job_id stále tvrdě odmítnuty
            artwork_file.unlink()
            with self.assertRaises(dilna_mod.TerminalProblem) as err_del:
                ws.confirm_label_printed(
                    unit_id="U-I3-01", label_type="CE_NAMEPLATE", person_no=1002,
                    print_file_sha256=orig_sha, printer_job_id="ZEBRA-MAIN101-1001",
                )
            self.assertEqual(err_del.exception.status, 409)
            self.assertEqual(err_del.exception.error_code, "TISKOVY_SOUBOR_CHYBI")

            artwork_file.write_bytes(b"")
            with self.assertRaises(dilna_mod.TerminalProblem) as err_empty:
                ws.confirm_label_printed(
                    unit_id="U-I3-01", label_type="CE_NAMEPLATE", person_no=1002,
                    print_file_sha256=orig_sha, printer_job_id="ZEBRA-MAIN101-1002",
                )
            self.assertEqual(err_empty.exception.status, 422)

            artwork_file.write_bytes(orig_bytes.replace(b"RH-2026-901", b"RH-2026-999"))
            with self.assertRaises(dilna_mod.TerminalProblem) as err_mod:
                ws.confirm_label_printed(
                    unit_id="U-I3-01", label_type="CE_NAMEPLATE", person_no=1002,
                    print_file_sha256=orig_sha, printer_job_id="ZEBRA-MAIN101-1003",
                )
            self.assertEqual(err_mod.exception.status, 422)
            self.assertEqual(err_mod.exception.error_code, "TISKOVY_SOUBOR_ZMENEN")

            artwork_file.write_bytes(orig_bytes)
            for fake_prn in ("", "SIM-001", "SIMULATED-42", "FAKE-JOB", "MOCK-PRN", "placeholder"):
                with self.assertRaises(dilna_mod.TerminalProblem) as err_prn:
                    ws.confirm_label_printed(
                        unit_id="U-I3-01", label_type="CE_NAMEPLATE", person_no=1002,
                        print_file_sha256=orig_sha, printer_job_id=fake_prn,
                    )
                self.assertEqual(err_prn.exception.status, 422)

            # (B) P1 (1): vystupni_kontrola_ok=True BEZ kontrolor_person_no -> odmítnuto 422 CHYBI_KONTROLOR_QC!
            with self.assertRaises(dilna_mod.TerminalProblem) as err_no_qc_person:
                ws.confirm_label_printed(
                    unit_id="U-I3-01", label_type="CE_NAMEPLATE", person_no=1002,
                    print_file_sha256=orig_sha, printer_job_id="ZEBRA-MAIN101-1004",
                    vystupni_kontrola_ok=True,
                )
            self.assertEqual(err_no_qc_person.exception.status, 422)
            self.assertEqual(err_no_qc_person.exception.error_code, "CHYBI_KONTROLOR_QC")
            self.assertEqual(ws.units["U-I3-01"].label_jobs["CE_NAMEPLATE"]["status"], "READY_FOR_PRINT")

            # (C) P1 (1): potvrzení tisku BEZ QC parametrů -> ZASTAVÍ SE V AWAITING_QC, ŽÁDNÉ AUTO-RAZÍTKO!
            awaiting = ws.confirm_label_printed(
                unit_id="U-I3-01", label_type="CE_NAMEPLATE", person_no=1002,
                print_file_sha256=orig_sha, printer_job_id="ZEBRA-MAIN101-20261214-01",
            )
            self.assertEqual(awaiting["status"], "AWAITING_QC")
            self.assertFalse(awaiting["vystupni_kontrola_ok"])
            self.assertIsNone(awaiting["vystupni_kontrola"]["kontrolor_person_no"])
            self.assertNotEqual(ws.units["U-I3-01"].status, "LABELLED")

            # Veřejné ověření ve stavu AWAITING_QC hlásí CEKA_NA_VYSTUPNI_KONTROLU (valid=False)
            st_qc, pub_qc = ws.handle_label_verify_request(awaiting["verify_url"])
            self.assertEqual(st_qc, 200)
            self.assertEqual(pub_qc["stav"], "CEKA_NA_VYSTUPNI_KONTROLU")
            self.assertFalse(pub_qc["valid"])
            self.assertNotIn("case_id", pub_qc)

            # Nevyhovující QC trvale zapíše QC_FAILED s historií a zadrží štítek (veřejně ZAMITNUTO_QC)
            qc_fail_job = ws.record_label_output_qc(
                unit_id="U-I3-01", label_type="CE_NAMEPLATE",
                kontrolor_person_no=1001, vystupni_kontrola_ok=False, poznamka="Rozmazaný QR",
            )
            self.assertEqual(qc_fail_job["status"], "QC_FAILED")
            self.assertEqual(len(qc_fail_job["qc_history"]), 1)
            self.assertEqual(qc_fail_job["qc_history"][0]["note"], "Rozmazaný QR")
            st_qcf, pub_qcf = dilna_mod.handle_public_label_verify(shared_store, awaiting["verify_url"])
            self.assertEqual((st_qcf, pub_qcf["stav"], pub_qcf["valid"]), (200, "ZAMITNUTO_QC", False))

            # Prosté qc=True bez doložené nápravy nad QC_FAILED je odmítnuto 409 STITEK_ZAMITNUT_QC!
            with self.assertRaises(dilna_mod.TerminalProblem) as err_no_rem:
                ws.record_label_output_qc(
                    unit_id="U-I3-01", label_type="CE_NAMEPLATE",
                    kontrolor_person_no=1001, vystupni_kontrola_ok=True,
                )
            self.assertEqual(err_no_rem.exception.status, 409)
            self.assertEqual(err_no_rem.exception.error_code, "STITEK_ZAMITNUT_QC")

            # Výslovná kladná QC kontrolorem 1001 S doloženou nápravou -> PRINTED + LABELLED se zachováním qc_history!
            printed_v1 = ws.record_label_output_qc(
                unit_id="U-I3-01", label_type="CE_NAMEPLATE",
                kontrolor_person_no=1001, vystupni_kontrola_ok=True,
                poznamka="Rozměr 100x60 mm i QR ověřeny na kusu",
                naprava_poznamka="Vyčištěna tisková hlava a ověřen kontrast QR čtečkou",
            )
            self.assertEqual(len(printed_v1["qc_history"]), 2)
            self.assertEqual(printed_v1["qc_history"][0]["passed"], False)
            self.assertEqual(printed_v1["qc_history"][1]["passed"], True)
            v1_id = printed_v1["label_id"]
            v1_url = printed_v1["verify_url"]
            self.assertEqual(printed_v1["status"], "PRINTED")
            self.assertEqual(ws.units["U-I3-01"].status, "LABELLED")
            self.assertEqual(printed_v1["vystupni_kontrola"]["kontrolor_person_no"], 1001)

            st_v1, pub_v1 = ws.handle_label_verify_request(v1_url)
            self.assertEqual(st_v1, 200)
            self.assertEqual(pub_v1["stav"], "PLATNY")
            self.assertTrue(pub_v1["valid"])
            self.assertNotIn("case_id", pub_v1)

            # (D) Zneplatnění v1 (s interním důvodem, který NESMÍ uniknout veřejně!) + přežití restartu v úložišti!
            internal_nonpublic_reason = "Interní reklamace klienta do spisu 999"
            ws.void_passed_verification(
                verification_id=ver_id, confirmed_by_person_no=1001,
                reason=internal_nonpublic_reason,
            )
            # Ověření přímo ze sdíleného trvalého úložiště (simulace restartu procesu — nová instance!)
            st_rev, pub_rev = dilna_mod.handle_public_label_verify(shared_store, v1_url)
            self.assertEqual(st_rev, 200)
            self.assertEqual(pub_rev["stav"], "ZNEPLATNENO")
            self.assertFalse(pub_rev["valid"])
            self.assertNotIn("recall_reason", pub_rev)
            self.assertNotIn("revoke_reason", pub_rev)
            self.assertNotIn("case_id", pub_rev)
            self.assertNotIn(internal_nonpublic_reason, json.dumps(pub_rev, ensure_ascii=False))
            self.assertIn("zneplatněn", pub_rev["verejna_zprava"])
            html_rev = dilna_mod.render_label_verify_html(st_rev, pub_rev)
            self.assertIn("ZNEPLATNENO", html_rev)
            self.assertNotIn(internal_nonpublic_reason, html_rev)

            # Neznámý štítek vrátí jasnou odpověď 404 NENALEZENO v JSON i HTML
            st_404, pub_404 = dilna_mod.handle_public_label_verify(shared_store, "/dilna/stitek/overit?id=NEEXISTUJE")
            self.assertEqual(st_404, 404)
            self.assertEqual(pub_404["stav"], "NENALEZENO")
            self.assertIn("nebyl v evidenci", dilna_mod.render_label_verify_html(st_404, pub_404))

            # Nové ověření + podpis + řízený dotisk v2
            ws.units["U-I3-01"].passport_ref = "PAS-2026-00910-V2"
            ver2 = ws.open_verification(unit_id="U-I3-01", verifier_person_no=1002)
            for pt in dilna_mod.VERIFICATION_POINTS:
                code = pt["code"]
                kw = {"verification_id": ver2["verification_id"], "point_code": code, "verdict": "VYHOVUJE",
                      "performed_by_person_no": 1002, "test_date": today}
                if code == "SHOCK_PROTECTION_PE":
                    kw.update(method="MEASUREMENT", instrument_code="MER-E2A-001", measured_value="0.03", measured_unit="Ohm")
                elif code == "DIELECTRIC_PROPERTIES":
                    kw.update(method="ELECTRICAL_TEST", instrument_code="MER-E2A-001", measured_value="550", measured_unit="MOhm")
                elif code == "WIRING_FUNCTION":
                    kw.update(method="FUNCTION_TEST")
                else:
                    kw.update(method="VISUAL")
                ws.record_verification_point(**kw)
            c2 = ws.close_verification(verification_id=ver2["verification_id"], label_photo_keys=["garage://s4/v2.jpg"], test_date=today)
            ws.sign_declaration_and_unlock_labels(declaration_id=c2["declaration"]["declaration_id"], signer_person_no=1001)
            ws.authorize_controlled_reprint(
                unit_id="U-I3-01", label_type="CE_NAMEPLATE",
                duvod="Výměna štítku po úpravě jističe", autorizace="DEC-1001-I3-02",
                authorized_by_person_no=1001, nahrazuje_stitek_id=v1_id,
            )
            printed_v2 = ws.print_label(
                unit_id="U-I3-01", label_type="CE_NAMEPLATE", person_no=1002,
                output_dir=tmp, confirm_physical_print=True, printer_job_id="ZEBRA-MAIN101-20261214-02",
                vystupni_kontrola_ok=True, kontrolor_person_no=1001,
            )
            st_v1_after, pub_v1_after = dilna_mod.handle_public_label_verify(shared_store, v1_url)
            st_v2_after, pub_v2_after = dilna_mod.handle_public_label_verify(shared_store, printed_v2["verify_url"])
            self.assertEqual(st_v1_after, 200)
            self.assertEqual(pub_v1_after["stav"], "ZNEPLATNENO")
            self.assertEqual(pub_v1_after["replaced_by_label_id"], printed_v2["label_id"])
            self.assertNotIn("recall_reason", pub_v1_after)
            self.assertEqual(st_v2_after, 200)
            self.assertEqual(pub_v2_after["stav"], "PLATNY")
            self.assertEqual(pub_v2_after["nahrazuje_stitek_id"], v1_id)

    def test_p1_two_instances_same_serial_unique_qr_and_immutable_revoked(self) -> None:
        """Dvě nezávislé instance (Firma A a Firma B se stejným S/N) mají různé QR a odvolání A je neměnné."""
        with tempfile.TemporaryDirectory(prefix="test_i3_two_inst_") as tmp:
            shared_store = dilna_mod.InMemoryLabelRegistryStore()
            sn = "RAD 1 + 2&3"

            ws_a, ver_a, _ = self._prepare_signed_unit(
                unit_id="U-FIRMA-A", serial=sn, manufacturer_name="Firma A s.r.o.",
                spool_dir=Path(tmp), label_store=shared_store, is_sample_mode=True,
            )
            ja = ws_a.print_label(
                unit_id="U-FIRMA-A", label_type="CE_NAMEPLATE", person_no=1002,
                output_dir=tmp, confirm_physical_print=True, printer_job_id="ZEBRA-A-01",
                vystupni_kontrola_ok=True, kontrolor_person_no=1001,
            )
            ws_a.void_passed_verification(
                verification_id=ver_a, confirmed_by_person_no=1001,
                reason="Interní důvod Firma A",
            )

            ws_b, _ver_b, _ = self._prepare_signed_unit(
                unit_id="U-FIRMA-B", serial=sn, manufacturer_name="Firma B s.r.o.",
                spool_dir=Path(tmp), label_store=shared_store, is_sample_mode=True,
            )
            jb = ws_b.print_label(
                unit_id="U-FIRMA-B", label_type="CE_NAMEPLATE", person_no=1002,
                output_dir=tmp, confirm_physical_print=True, printer_job_id="ZEBRA-B-01",
                vystupni_kontrola_ok=True, kontrolor_person_no=1001,
            )

            self.assertNotEqual(ja["label_id"], jb["label_id"])
            self.assertNotEqual(ja["verify_url"], jb["verify_url"])

            st_a, pub_a = dilna_mod.handle_public_label_verify(shared_store, ja["verify_url"])
            st_b, pub_b = dilna_mod.handle_public_label_verify(shared_store, jb["verify_url"])
            self.assertEqual(st_a, 200)
            self.assertEqual(pub_a["stav"], "ZNEPLATNENO")
            self.assertEqual(pub_a["manufacturer_name"], "Firma A s.r.o.")
            self.assertFalse(pub_a["valid"])
            self.assertEqual(st_b, 200)
            self.assertEqual(pub_b["stav"], "PLATNY")
            self.assertEqual(pub_b["manufacturer_name"], "Firma B s.r.o.")
            self.assertTrue(pub_b["valid"])

            # Přímý pokus přepsat REVOKED záznam Firmy A nebo cizím výrobcem -> 409 STITEK_NELZE_PREPISOVAT
            with self.assertRaises(dilna_mod.TerminalProblem) as err_rev:
                shared_store.upsert_label({
                    "label_id": ja["label_id"], "label_version": 1, "unit_id": "U-FIRMA-A",
                    "manufacturer_name": "Firma A s.r.o.", "serial_number": sn, "status": "PRINTED",
                    "vystupni_kontrola_ok": True,
                })
            self.assertEqual(err_rev.exception.status, 409)
            self.assertEqual(err_rev.exception.error_code, "STITEK_NELZE_PREPISOVAT")

            with self.assertRaises(dilna_mod.TerminalProblem) as err_other:
                shared_store.upsert_label({
                    "label_id": ja["label_id"], "label_version": 1, "unit_id": "U-FIRMA-B",
                    "manufacturer_name": "Firma B s.r.o.", "serial_number": sn, "status": "PRINTED",
                    "vystupni_kontrola_ok": True,
                })
            self.assertEqual(err_other.exception.status, 409)
            self.assertEqual(err_other.exception.error_code, "STITEK_NELZE_PREPISOVAT")

    def test_p1_persist_first_fail_closed_on_store_outage_and_clean_retry(self) -> None:
        """Výpadek registru při QC i při REVOKED ponechá lokální stav nedotčený a po zotavení lze opakovat."""
        class _FlakyStore(dilna_mod.InMemoryLabelRegistryStore):
            def __init__(self) -> None:
                super().__init__()
                self.fail_writes = False

            def upsert_labels_atomic(self, records) -> None:
                if self.fail_writes:
                    raise RuntimeError("PG temporarily unavailable")
                super().upsert_labels_atomic(records)

            def upsert_label(self, record: dict) -> None:
                self.upsert_labels_atomic([record])

        with tempfile.TemporaryDirectory(prefix="test_i3_outage_") as tmp:
            store = _FlakyStore()
            ws, ver_id, _ = self._prepare_signed_unit(
                unit_id="U-OUTAGE", serial="TEST-QC-VOID", manufacturer_name="Firma C s.r.o.",
                spool_dir=Path(tmp), label_store=store, is_sample_mode=True,
            )
            job = ws.print_label(unit_id="U-OUTAGE", label_type="CE_NAMEPLATE", person_no=1002, output_dir=tmp)
            ws.confirm_label_printed(
                unit_id="U-OUTAGE", label_type="CE_NAMEPLATE", person_no=1002,
                print_file_sha256=job["artwork_sha256"], printer_job_id="ZEBRA-C-01",
            )

            # 1. Výpadek DB při QC -> fail-closed: lokálně zůstává AWAITING_QC (NE LABELLED/PRINTED!)
            store.fail_writes = True
            with self.assertRaises(RuntimeError):
                ws.record_label_output_qc(
                    unit_id="U-OUTAGE", label_type="CE_NAMEPLATE",
                    kontrolor_person_no=1001, vystupni_kontrola_ok=True,
                )
            self.assertEqual(ws.units["U-OUTAGE"].label_jobs["CE_NAMEPLATE"]["status"], "AWAITING_QC")
            self.assertNotEqual(ws.units["U-OUTAGE"].status, "LABELLED")
            st_mid, pub_mid = dilna_mod.handle_public_label_verify(store, job["verify_url"])
            self.assertEqual((st_mid, pub_mid["stav"]), (200, "CEKA_NA_VYSTUPNI_KONTROLU"))

            # Zotavení DB -> opakování QC uspěje čistě!
            store.fail_writes = False
            printed = ws.record_label_output_qc(
                unit_id="U-OUTAGE", label_type="CE_NAMEPLATE",
                kontrolor_person_no=1001, vystupni_kontrola_ok=True,
            )
            self.assertEqual(printed["status"], "PRINTED")
            self.assertEqual(ws.units["U-OUTAGE"].status, "LABELLED")
            st_ok, pub_ok = dilna_mod.handle_public_label_verify(store, job["verify_url"])
            self.assertEqual((st_ok, pub_ok["stav"]), (200, "PLATNY"))

            # 2. Výpadek DB při void_passed_verification -> fail-closed: lokálně zůstává CLOSED_PASS + PRINTED!
            store.fail_writes = True
            with self.assertRaises(RuntimeError):
                ws.void_passed_verification(
                    verification_id=ver_id, confirmed_by_person_no=1001,
                    reason="Zneplatnění během výpadku DB",
                )
            self.assertEqual(ws.verifications[ver_id]["status"], "CLOSED_PASS")
            self.assertEqual(ws.units["U-OUTAGE"].label_jobs["CE_NAMEPLATE"]["status"], "PRINTED")
            self.assertEqual(ws.units["U-OUTAGE"].status, "LABELLED")
            st_still, pub_still = dilna_mod.handle_public_label_verify(store, job["verify_url"])
            self.assertEqual((st_still, pub_still["stav"]), (200, "PLATNY"))

            # Zotavení DB -> opakování void_passed_verification uspěje a zapíše REVOKED do obou!
            store.fail_writes = False
            voided = ws.void_passed_verification(
                verification_id=ver_id, confirmed_by_person_no=1001,
                reason="Zneplatnění po zotavení DB",
            )
            self.assertEqual(voided["verification_status"], "VOIDED")
            self.assertEqual(ws.units["U-OUTAGE"].label_jobs["CE_NAMEPLATE"]["status"], "REVOKED")
            st_rev, pub_rev = dilna_mod.handle_public_label_verify(store, job["verify_url"])
            self.assertEqual((st_rev, pub_rev["stav"]), (200, "ZNEPLATNENO"))

    def test_p1_atomic_multi_label_void_and_reprint_qc_rollback_on_second_record(self) -> None:
        """Selhání na 2. záznamu v multi-label void (CE+PHE) i v reprint QC ([V2, V1]) se vrátí 100 % atomicky."""
        class _FailOnSecondRecordStore(dilna_mod.InMemoryLabelRegistryStore):
            def __init__(self) -> None:
                super().__init__()
                self.fail_on_batch_gt_1 = False
                self.batch_calls: list[int] = []

            def upsert_labels_atomic(self, records) -> None:
                recs = list(records)
                self.batch_calls.append(len(recs))
                if self.fail_on_batch_gt_1 and len(recs) >= 2:
                    # Simulace selhání při 2. záznamu v transakci -> celá transakce musí být vrácena (0 změn)!
                    raise RuntimeError("simulated outage on 2nd record in transaction")
                super().upsert_labels_atomic(recs)

        with tempfile.TemporaryDirectory(prefix="test_i3_atomic_") as tmp:
            # (A) Multi-label void: CE_NAMEPLATE + PHE_BASIS v jedné atomické transakci
            store = _FailOnSecondRecordStore()
            ws, ver_id, today = self._prepare_signed_unit(
                unit_id="U-MULTI", serial="TEST-QC-DVOJI", manufacturer_name="Firma E s.r.o.",
                spool_dir=Path(tmp), label_store=store, is_sample_mode=True,
            )
            j_ce = ws.print_label(
                unit_id="U-MULTI", label_type="CE_NAMEPLATE", person_no=1002, output_dir=tmp,
                confirm_physical_print=True, printer_job_id="ZEBRA-E-CE",
                vystupni_kontrola_ok=True, kontrolor_person_no=1001,
            )
            j_phe = ws.print_label(
                unit_id="U-MULTI", label_type="PHE_BASIS", person_no=1002, output_dir=tmp,
                confirm_physical_print=True, printer_job_id="ZEBRA-E-PHE",
                vystupni_kontrola_ok=True, kontrolor_person_no=1001,
            )
            store.fail_on_batch_gt_1 = True
            with self.assertRaises(RuntimeError):
                ws.void_passed_verification(
                    verification_id=ver_id, confirmed_by_person_no=1001,
                    reason="Atomické zneplatnění obou štítků při výpadku 2. záznamu",
                )
            # Nulový částečný zápis: v registru i lokálně zůstávají OBA štítky PLATNY / PRINTED!
            self.assertEqual(ws.units["U-MULTI"].label_jobs["CE_NAMEPLATE"]["status"], "PRINTED")
            self.assertEqual(ws.units["U-MULTI"].label_jobs["PHE_BASIS"]["status"], "PRINTED")
            self.assertEqual(dilna_mod.handle_public_label_verify(store, j_ce["verify_url"])[1]["stav"], "PLATNY")
            self.assertEqual(dilna_mod.handle_public_label_verify(store, j_phe["verify_url"])[1]["stav"], "PLATNY")
            self.assertIn(2, store.batch_calls)

            # Po zotavení retry uspěje a OBA přejdou atomicky na ZNEPLATNENO
            store.fail_on_batch_gt_1 = False
            ws.void_passed_verification(
                verification_id=ver_id, confirmed_by_person_no=1001,
                reason="Atomické zneplatnění po zotavení DB",
            )
            self.assertEqual(dilna_mod.handle_public_label_verify(store, j_ce["verify_url"])[1]["stav"], "ZNEPLATNENO")
            self.assertEqual(dilna_mod.handle_public_label_verify(store, j_phe["verify_url"])[1]["stav"], "ZNEPLATNENO")

            # (B) Controlled reprint QC: [V2 -> PRINTED, V1 -> replaced_by_label_id=V2] v jedné atomické transakci
            ws.units["U-MULTI"].passport_ref = "PAS-MULTI-V2"
            ver2 = ws.open_verification(unit_id="U-MULTI", verifier_person_no=1002)
            for pt in dilna_mod.VERIFICATION_POINTS:
                code = pt["code"]
                kw = {"verification_id": ver2["verification_id"], "point_code": code, "verdict": "VYHOVUJE",
                      "performed_by_person_no": 1002, "test_date": today}
                if code == "SHOCK_PROTECTION_PE":
                    kw.update(method="MEASUREMENT", instrument_code="MER-E2A-001", measured_value="0.03", measured_unit="Ohm")
                elif code == "DIELECTRIC_PROPERTIES":
                    kw.update(method="ELECTRICAL_TEST", instrument_code="MER-E2A-001", measured_value="520", measured_unit="MOhm")
                elif code == "WIRING_FUNCTION":
                    kw.update(method="FUNCTION_TEST")
                else:
                    kw.update(method="VISUAL")
                ws.record_verification_point(**kw)
            c2 = ws.close_verification(verification_id=ver2["verification_id"], label_photo_keys=["garage://s4/v2.jpg"], test_date=today)
            ws.sign_declaration_and_unlock_labels(declaration_id=c2["declaration"]["declaration_id"], signer_person_no=1001)
            ws.authorize_controlled_reprint(
                unit_id="U-MULTI", label_type="CE_NAMEPLATE",
                duvod="Dotisk V2 po opravě", autorizace="DEC-1001-REPRINT-2",
                authorized_by_person_no=1001, nahrazuje_stitek_id=j_ce["label_id"],
            )
            j_v2 = ws.print_label(unit_id="U-MULTI", label_type="CE_NAMEPLATE", person_no=1002, output_dir=tmp)
            ws.confirm_label_printed(
                unit_id="U-MULTI", label_type="CE_NAMEPLATE", person_no=1002,
                print_file_sha256=j_v2["artwork_sha256"], printer_job_id="ZEBRA-E-CE-V2",
            )

            store.fail_on_batch_gt_1 = True
            with self.assertRaises(RuntimeError):
                ws.record_label_output_qc(
                    unit_id="U-MULTI", label_type="CE_NAMEPLATE",
                    kontrolor_person_no=1001, vystupni_kontrola_ok=True,
                )
            # Nulový částečný zápis: V2 zůstává CEKA_NA_VYSTUPNI_KONTROLU a V1 bez replaced_by_label_id!
            self.assertEqual(ws.units["U-MULTI"].label_jobs["CE_NAMEPLATE"]["status"], "AWAITING_QC")
            p_v2_mid = dilna_mod.handle_public_label_verify(store, j_v2["verify_url"])[1]
            p_v1_mid = dilna_mod.handle_public_label_verify(store, j_ce["verify_url"])[1]
            self.assertEqual(p_v2_mid["stav"], "CEKA_NA_VYSTUPNI_KONTROLU")
            self.assertIsNone(p_v1_mid["replaced_by_label_id"])

            # Po zotavení retry zapíše atomicky V2=PLATNY i V1.replaced_by_label_id=V2
            store.fail_on_batch_gt_1 = False
            ws.record_label_output_qc(
                unit_id="U-MULTI", label_type="CE_NAMEPLATE",
                kontrolor_person_no=1001, vystupni_kontrola_ok=True,
            )
            p_v2_ok = dilna_mod.handle_public_label_verify(store, j_v2["verify_url"])[1]
            p_v1_ok = dilna_mod.handle_public_label_verify(store, j_ce["verify_url"])[1]
            self.assertEqual(p_v2_ok["stav"], "PLATNY")
            self.assertEqual(p_v1_ok["stav"], "ZNEPLATNENO")
            self.assertEqual(p_v1_ok["replaced_by_label_id"], j_v2["label_id"])

    def test_p2_immutable_replaced_by_label_id_and_readonly_get_label(self) -> None:
        """Jednou zapsané replaced_by_label_id u REVOKED nelze přepsat a get_label() je čistě READ-ONLY bez DDL."""
        store = dilna_mod.InMemoryLabelRegistryStore()
        rec_v1 = {
            "label_id": "LBL-IMMUT-CE-V1-AAAA1111", "label_version": 1, "unit_id": "U-IMM",
            "manufacturer_name": "Firma F s.r.o.", "serial_number": "SN-IMM-1",
            "status": "REVOKED", "vystupni_kontrola_ok": False,
            "replaced_by_label_id": "LBL-IMMUT-CE-V2-BBBB2222",
        }
        store.upsert_label(rec_v1)
        # Identické opakování projde idempotentně
        store.upsert_label(dict(rec_v1))
        self.assertEqual(store.get_label(rec_v1["label_id"])["replaced_by_label_id"], "LBL-IMMUT-CE-V2-BBBB2222")

        # Pokus změnit replaced_by_label_id na jiný štítek -> 409 STITEK_NELZE_PREPISOVAT!
        bad = dict(rec_v1, replaced_by_label_id="JINY-DOTISK")
        with self.assertRaises(dilna_mod.TerminalProblem) as err:
            store.upsert_label(bad)
        self.assertEqual(err.exception.status, 409)
        self.assertEqual(err.exception.error_code, "STITEK_NELZE_PREPISOVAT")
        self.assertEqual(store.get_label(rec_v1["label_id"])["replaced_by_label_id"], "LBL-IMMUT-CE-V2-BBBB2222")

        # SQL kontrola LabelRegistryPgStore: čistě read-only get_label bez ensure_table + jedna atomická transakce
        executed_sql: list[str] = []
        pg = dilna_mod.LabelRegistryPgStore()
        pg._run_psql = lambda sql: (executed_sql.append(sql) or "")  # type: ignore[method-assign]
        self.assertIsNone(pg.get_label("NEEXISTUJE"))
        self.assertEqual(len(executed_sql), 1)
        self.assertNotIn("CREATE ", executed_sql[0].upper())
        self.assertIn("SELECT ", executed_sql[0].upper())

        # Simulace neexistující tabulky pod read-only -> vrací čisté None bez DDL
        def _missing_rel(sql: str) -> str:
            raise RuntimeError('ERROR:  relation "polarita_vlna34.dilna_stitky" does not exist')

        pg._run_psql = _missing_rel  # type: ignore[method-assign]
        self.assertIsNone(pg.get_label("NEEXISTUJE"))

        # Atomická dávka 2 záznamů musí být jedna SQL transakce BEGIN; DO ... GET DIAGNOSTICS ... COMMIT;
        tx_sqls: list[str] = []
        pg2 = dilna_mod.LabelRegistryPgStore()
        pg2._table_ready = True
        pg2._run_psql = lambda sql: (tx_sqls.append(sql) or "")  # type: ignore[method-assign]
        pg2.upsert_labels_atomic([rec_v1, dict(rec_v1, label_id="LBL-IMMUT-PHE-V1-CCCC3333")])
        self.assertEqual(len(tx_sqls), 1)
        self.assertIn("BEGIN;", tx_sqls[0])
        self.assertIn("COMMIT;", tx_sqls[0])
        self.assertIn("GET DIAGNOSTICS v_rc = ROW_COUNT", tx_sqls[0])
        self.assertIn("STITEK_NELZE_PREPISOVAT", tx_sqls[0])
        self.assertIn("NULLIF(polarita_vlna34.dilna_stitky.replaced_by_label_id, '')", tx_sqls[0])

    def test_p1_portal_dilna_stitek_full_e2e_lifecycle(self) -> None:
        """Celá cesta obsluhy v polarita_vlna34_portal: /dilna/zkouska -> /dilna/stitek (print/confirm/qc/void/reprint) -> veřejné ověření."""
        import base64
        import os
        portal_spec = importlib.util.spec_from_file_location(
            "polarita_vlna34_portal_i3_test",
            str(ROOT / "nasazeni" / "produkce" / "polarita_vlna34_portal.py"),
        )
        assert portal_spec and portal_spec.loader
        portal_mod = importlib.util.module_from_spec(portal_spec)
        portal_spec.loader.exec_module(portal_mod)

        with tempfile.TemporaryDirectory(prefix="test_i3_portal_e2e_") as tmp:
            old_dir = os.environ.get("POLARITA_DILNA_STORAGE_DIR")
            os.environ["POLARITA_DILNA_STORAGE_DIR"] = tmp
            try:
                backend = portal_mod.InMemoryVlna34Backend()
                prof_1001 = {"employee_id": "1001", "full_name": "Jednatel", "is_executive": True, "workshop_competent": True}
                prof_3403 = {"employee_id": "3403", "full_name": "Elektrikář", "is_executive": False, "workshop_competent": True}

                photo_raw = b"\xff\xd8\xff\xe0" + b"JFIF-TEST-LABEL-PHOTO-BYTES-2026"
                photo_b64 = base64.b64encode(photo_raw).decode("ascii")
                photo_sha = hashlib.sha256(photo_raw).hexdigest()
                zkouska_payload = {
                    "spis_id": "POL-2026-00910",
                    "switchboard_sn": "RH-PORTAL-E2E-01",
                    "instrument_code": "MER-E2A-001",
                    "pe_resistance_ohm": "0.04",
                    "insulation_resistance_mohm": "480.0",
                    "label_photo_ref": "stitky/rh-portal-e2e-01.jpg",
                    "label_photo_b64": photo_b64,
                    "label_photo_sha256": photo_sha,
                    "points": {pt["code"]: "VYHOVUJE" for pt in dilna_mod.VERIFICATION_POINTS},
                }

                # 1. Kusové ověření a podpis prohlášení (1001)
                st_z, _ct, _body = portal_mod.dispatch_post(
                    "/dilna/zkouska", json.dumps(zkouska_payload).encode(), "application/json", prof_1001, db=backend
                )
                self.assertEqual(st_z, 200)

                def _post_stitek(payload: dict, prof: dict) -> tuple[int, dict]:
                    p = dict(payload)
                    p.setdefault("switchboard_sn", "RH-PORTAL-E2E-01")
                    p.setdefault("format", "json")
                    st_c, _ct2, raw_b = portal_mod.dispatch_post(
                        "/dilna/stitek", json.dumps(p).encode(), "application/json", prof, db=backend
                    )
                    return st_c, json.loads(raw_b.decode("utf-8"))

                # 2. Tisk (3403) -> READY_FOR_PRINT, veřejně NEVYDANO
                st_p, d_p = _post_stitek({"action": "print", "is_sample": True}, prof_3403)
                self.assertEqual(st_p, 200, d_p)
                v1_id = d_p["label"]["label_id"]
                v1_url = d_p["label"]["verify_url"]
                v1_sha = d_p["label"]["artwork_sha256"]
                self.assertEqual(d_p["label"]["status"], "READY_FOR_PRINT")
                self.assertEqual(dilna_mod.handle_public_label_verify(backend.get_label_store(), v1_url)[1]["stav"], "NEVYDANO")

                # 3. Potvrzení tisku (3403) s povinným spárováním -> AWAITING_QC, veřejně CEKA_NA_VYSTUPNI_KONTROLU
                st_c, d_c = _post_stitek({
                    "action": "confirm", "printer_job_id": "ZEBRA-PORTAL-01",
                    "label_id": v1_id, "label_version": "1", "print_file_sha256": v1_sha,
                }, prof_3403)
                self.assertEqual(st_c, 200, d_c)
                self.assertEqual(d_c["label"]["status"], "AWAITING_QC")
                self.assertEqual(dilna_mod.handle_public_label_verify(backend.get_label_store(), v1_url)[1]["stav"], "CEKA_NA_VYSTUPNI_KONTROLU")

                # 4. Výslovná QC (3403) s povinným spárováním -> PRINTED, veřejně PLATNY
                st_q, d_q = _post_stitek({
                    "action": "qc", "vystupni_kontrola_ok": True, "kontrolor_person_no": "3403",
                    "label_id": v1_id, "label_version": "1", "print_file_sha256": v1_sha,
                }, prof_3403)
                self.assertEqual(st_q, 200, d_q)
                self.assertEqual(d_q["label"]["status"], "PRINTED")
                self.assertEqual(dilna_mod.handle_public_label_verify(backend.get_label_store(), v1_url)[1]["stav"], "PLATNY")

                # 5. Neoprávněné void technikem 3403 -> 403 VYHRAZENO_1001
                st_v_no, d_v_no = _post_stitek({"action": "void", "reason": "Nepovolený pokus technika"}, prof_3403)
                self.assertEqual(st_v_no, 403, d_v_no)
                self.assertEqual(d_v_no["error_code"], "VYHRAZENO_1001")

                # 6. Oprávněné void jednatelem 1001 -> ZNEPLATNENO bez úniku důvodu
                st_v, d_v = _post_stitek({"action": "void", "reason": "INTERNI-DUVOD-PORTAL-99"}, prof_1001)
                self.assertEqual(st_v, 200, d_v)
                pub_v1_rev = dilna_mod.handle_public_label_verify(backend.get_label_store(), v1_url)[1]
                self.assertEqual(pub_v1_rev["stav"], "ZNEPLATNENO")
                self.assertNotIn("INTERNI-DUVOD-PORTAL-99", json.dumps(pub_v1_rev))

                # 7. Druhé kusové ověření (VER-2) + řízený dotisk V2 -> print -> confirm -> qc
                st_z2, _ct3, _body3 = portal_mod.dispatch_post(
                    "/dilna/zkouska", json.dumps(zkouska_payload).encode(), "application/json", prof_1001, db=backend
                )
                self.assertEqual(st_z2, 200)
                st_r, d_r = _post_stitek({
                    "action": "reprint", "nahrazuje_stitek_id": v1_id,
                    "duvod": "Řízený dotisk po opravě rozváděče", "autorizace": "DEC-PORTAL-R2",
                }, prof_1001)
                self.assertEqual(st_r, 200, d_r)
                self.assertEqual(d_r["label_job"]["version"], 2)

                st_p2, d_p2 = _post_stitek({"action": "print"}, prof_3403)
                self.assertEqual(st_p2, 200, d_p2)
                v2_id = d_p2["label"]["label_id"]
                v2_url = d_p2["label"]["verify_url"]
                v2_sha = d_p2["label"]["artwork_sha256"]
                st_c2, _ = _post_stitek({
                    "action": "confirm", "printer_job_id": "ZEBRA-PORTAL-02",
                    "label_id": v2_id, "label_version": "2", "print_file_sha256": v2_sha,
                }, prof_3403)
                self.assertEqual(st_c2, 200)
                st_q2, d_q2 = _post_stitek({
                    "action": "qc", "vystupni_kontrola_ok": True,
                    "label_id": v2_id, "label_version": "2", "print_file_sha256": v2_sha,
                }, prof_3403)
                self.assertEqual(st_q2, 200, d_q2)

                pub_v1_fin = dilna_mod.handle_public_label_verify(backend.get_label_store(), v1_url)[1]
                pub_v2_fin = dilna_mod.handle_public_label_verify(backend.get_label_store(), v2_url)[1]
                self.assertEqual(pub_v1_fin["stav"], "ZNEPLATNENO")
                self.assertEqual(pub_v1_fin["replaced_by_label_id"], v2_id)
                self.assertEqual(pub_v2_fin["stav"], "PLATNY")
                self.assertEqual(pub_v2_fin["nahrazuje_stitek_id"], v1_id)

                # 8. GET /dilna zobrazí tabulku štítků, tlačítko SVG i obslužný formulář /dilna/stitek
                st_g, _ctg, html_b = portal_mod.dispatch_get("/dilna", {}, prof_3403, db=backend)
                self.assertEqual(st_g, 200)
                html_s = html_b.decode("utf-8")
                self.assertIn("/dilna/stitek", html_s)
                self.assertIn("/dilna/stitek/soubor", html_s)
                self.assertIn(v2_id, html_s)
            finally:
                if old_dir is None:
                    os.environ.pop("POLARITA_DILNA_STORAGE_DIR", None)
                else:
                    os.environ["POLARITA_DILNA_STORAGE_DIR"] = old_dir

    def test_r5_p0_and_p1_portal_tx_isolation_fail_revocation_concurrency_svg_and_qc_failed(self) -> None:
        """Regresní test pro portal/portal2/portal4/portal5/portal6/portal7 scénáře."""
        import base64
        import os

        portal_spec = importlib.util.spec_from_file_location(
            "polarita_vlna34_portal_r5_test",
            str(ROOT / "nasazeni" / "produkce" / "polarita_vlna34_portal.py"),
        )
        assert portal_spec and portal_spec.loader
        portal_mod = importlib.util.module_from_spec(portal_spec)
        portal_spec.loader.exec_module(portal_mod)

        with tempfile.TemporaryDirectory(prefix="test_i3_r5_") as tmp:
            old_dir = os.environ.get("POLARITA_DILNA_STORAGE_DIR")
            os.environ["POLARITA_DILNA_STORAGE_DIR"] = tmp
            try:
                backend = portal_mod.InMemoryVlna34Backend()
                prof_1001 = {"employee_id": "1001", "full_name": "Jednatel", "is_executive": True, "workshop_competent": True}
                prof_3403 = {"employee_id": "3403", "full_name": "Elektrikář", "is_executive": False, "workshop_competent": True}
                prof_anon = {"uid": "public", "employee_id": ""}

                photo_raw = b"\xff\xd8\xff\xe0" + b"JFIF-R5-TEST-PHOTO-BYTES-2026"
                photo_b64 = base64.b64encode(photo_raw).decode("ascii")
                photo_sha = hashlib.sha256(photo_raw).hexdigest()

                def _zk_payload(sn: str, spis: str = "POL-2026-00910", mfr: str = "Firma A s.r.o.", fail: bool = False) -> dict:
                    pts = {pt["code"]: "VYHOVUJE" for pt in dilna_mod.VERIFICATION_POINTS}
                    if fail:
                        pts["WIRING_FUNCTION"] = "NEVYHOVUJE"
                    return {
                        "spis_id": spis,
                        "switchboard_sn": sn,
                        "manufacturer_name": mfr,
                        "instrument_code": "MER-E2A-001",
                        "pe_resistance_ohm": "0.04",
                        "insulation_resistance_mohm": "480.0",
                        "label_photo_ref": f"stitky/{sn.lower()}.jpg",
                        "label_photo_b64": photo_b64,
                        "label_photo_sha256": photo_sha,
                        "defect_note": "Závada jističe" if fail else "",
                        "points": pts,
                    }

                def _stitek(payload: dict, prof: dict = prof_1001) -> tuple[int, dict]:
                    p = dict(payload, format="json")
                    st_c, _ct, raw_b = portal_mod.dispatch_post(
                        "/dilna/stitek", json.dumps(p).encode(), "application/json", prof, db=backend
                    )
                    return st_c, json.loads(raw_b.decode("utf-8"))

                # --- (1) P1 (2) Izolace dvou firem / spisů se stejným S/N (portal2) ---
                self.assertEqual(portal_mod.dispatch_post("/dilna/zkouska", json.dumps(_zk_payload("RH-PORT-02", "POL-2026-00910", "Firma A s.r.o.")).encode(), "application/json", prof_1001, db=backend)[0], 200)
                st_pa, d_pa = _stitek({"action": "print", "switchboard_sn": "RH-PORT-02", "spis_id": "POL-2026-00910", "manufacturer_name": "Firma A s.r.o.", "is_sample": True})
                self.assertEqual(st_pa, 200, d_pa)
                uid_a = d_pa["unit_id"]
                lid_a = d_pa["label"]["label_id"]
                sha_a = d_pa["label"]["artwork_sha256"]
                url_a = d_pa["label"]["verify_url"]
                self.assertEqual(_stitek({"action": "confirm", "unit_id": uid_a, "label_id": lid_a, "label_version": "1", "print_file_sha256": sha_a, "printer_job_id": "ZEBRA-A1"})[0], 200)
                self.assertEqual(_stitek({"action": "qc", "unit_id": uid_a, "label_id": lid_a, "label_version": "1", "print_file_sha256": sha_a, "vystupni_kontrola_ok": True})[0], 200)

                # Firma B se stejným S/N a jiným spisem založí zcela oddělený unit_id a vytiskne vlastní V1!
                self.assertEqual(portal_mod.dispatch_post("/dilna/zkouska", json.dumps(_zk_payload("RH-PORT-02", "POL-2026-00911", "Firma B s.r.o.")).encode(), "application/json", prof_1001, db=backend)[0], 200)
                # Nejednoznačný dotaz pouze se switchboard_sn bez unit_id/spis_id/výrobce -> 409 NEJEDNOZNACNY_ROZVADEC
                st_amb, d_amb = _stitek({"action": "print", "switchboard_sn": "RH-PORT-02"})
                self.assertEqual(st_amb, 409, d_amb)
                self.assertEqual(d_amb["error_code"], "NEJEDNOZNACNY_ROZVADEC")

                st_pb, d_pb = _stitek({"action": "print", "switchboard_sn": "RH-PORT-02", "spis_id": "POL-2026-00911", "manufacturer_name": "Firma B s.r.o.", "is_sample": True})
                self.assertEqual(st_pb, 200, d_pb)
                uid_b = d_pb["unit_id"]
                self.assertNotEqual(uid_a, uid_b)
                self.assertNotEqual(lid_a, d_pb["label"]["label_id"])
                # Firma A zůstává 100 % nedotčená a PLATNY
                pub_a = dilna_mod.handle_public_label_verify(backend.get_label_store(), url_a)[1]
                self.assertEqual((pub_a["stav"], pub_a["manufacturer_name"]), ("PLATNY", "Firma A s.r.o."))

                # --- (2) P0: SIGNED -> NEVYHOVUJE/BLOCKED okamžitě blokuje print/confirm/QC i veřejný QR (portal5 + portal6) ---
                # RH-PORT-05 (READY -> BLOCKED): print odmítnut 422
                self.assertEqual(portal_mod.dispatch_post("/dilna/zkouska", json.dumps(_zk_payload("RH-PORT-05")).encode(), "application/json", prof_1001, db=backend)[0], 200)
                self.assertEqual(portal_mod.dispatch_post("/dilna/zkouska", json.dumps(_zk_payload("RH-PORT-05", fail=True)).encode(), "application/json", prof_1001, db=backend)[0], 422)
                st_p5, d_p5 = _stitek({"action": "print", "switchboard_sn": "RH-PORT-05"})
                self.assertEqual(st_p5, 422, d_p5)
                self.assertEqual(d_p5["error_code"], "NEJNOVJESI_OVERENI_NEVYHOVUJE")

                # RH-PORT-06 (READY_FOR_PRINT -> BLOCKED): štítek REVOKED, confirm odmítnut, QR ZNEPLATNENO
                self.assertEqual(portal_mod.dispatch_post("/dilna/zkouska", json.dumps(_zk_payload("RH-PORT-06")).encode(), "application/json", prof_1001, db=backend)[0], 200)
                st_p6, d_p6 = _stitek({"action": "print", "switchboard_sn": "RH-PORT-06"})
                self.assertEqual(st_p6, 200)
                self.assertEqual(portal_mod.dispatch_post("/dilna/zkouska", json.dumps(_zk_payload("RH-PORT-06", fail=True)).encode(), "application/json", prof_1001, db=backend)[0], 422)
                self.assertEqual(dilna_mod.handle_public_label_verify(backend.get_label_store(), d_p6["label"]["verify_url"])[1]["stav"], "ZNEPLATNENO")
                st_c6, _ = _stitek({"action": "confirm", "switchboard_sn": "RH-PORT-06", "printer_job_id": "ZEBRA-06"})
                self.assertIn(st_c6, (409, 422))

                # RH-PORT-07 (PRINTED -> BLOCKED): veřejný QR okamžitě ZNEPLATNENO + předchozí prohlášení REVOKED
                self.assertEqual(portal_mod.dispatch_post("/dilna/zkouska", json.dumps(_zk_payload("RH-PORT-07")).encode(), "application/json", prof_1001, db=backend)[0], 200)
                st_p7, d_p7 = _stitek({"action": "print", "switchboard_sn": "RH-PORT-07"})
                l7 = d_p7["label"]
                self.assertEqual(_stitek({"action": "confirm", "switchboard_sn": "RH-PORT-07", "label_id": l7["label_id"], "label_version": "1", "print_file_sha256": l7["artwork_sha256"], "printer_job_id": "ZEBRA-07"})[0], 200)
                self.assertEqual(_stitek({"action": "qc", "switchboard_sn": "RH-PORT-07", "label_id": l7["label_id"], "label_version": "1", "print_file_sha256": l7["artwork_sha256"], "vystupni_kontrola_ok": True})[0], 200)
                self.assertEqual(dilna_mod.handle_public_label_verify(backend.get_label_store(), d_p7["label"]["verify_url"])[1]["stav"], "PLATNY")
                self.assertEqual(portal_mod.dispatch_post("/dilna/zkouska", json.dumps(_zk_payload("RH-PORT-07", fail=True)).encode(), "application/json", prof_1001, db=backend)[0], 422)
                self.assertEqual(dilna_mod.handle_public_label_verify(backend.get_label_store(), d_p7["label"]["verify_url"])[1]["stav"], "ZNEPLATNENO")

                # Unikátní declaration_id napříč 2 vyhovujícími ověřeními (portal6)
                self.assertEqual(portal_mod.dispatch_post("/dilna/zkouska", json.dumps(_zk_payload("RH-PORT-07")).encode(), "application/json", prof_1001, db=backend)[0], 200)
                u7 = backend.get_dilna_unit_state(d_p7["unit_id"])
                self.assertEqual(len(u7["declarations"]), 2)
                self.assertEqual(len(set(u7["declarations"].keys())), 2)

                # --- (3) P1 (4) Souběžný 2× print přes stale state_version -> 409 KONFLIKT_SOUBEZNEHO_TISKU (portal4) ---
                self.assertEqual(portal_mod.dispatch_post("/dilna/zkouska", json.dumps(_zk_payload("RH-PORT-04")).encode(), "application/json", prof_1001, db=backend)[0], 200)
                u4_id = portal_mod._make_dilna_unit_id("POL-2026-00910", "Firma A s.r.o.", "RH-PORT-04")
                st_p4, d_p4 = _stitek({"action": "print", "unit_id": u4_id})
                self.assertEqual(st_p4, 200)
                # Simulace souběžného vlákna se zastaralou expected_state_version=1
                with self.assertRaises(portal_mod.m14b.TerminalProblem) as err_conc:
                    backend.commit_dilna_stitek_tx(
                        unit_id=u4_id,
                        label_records=[],
                        unit_state=backend.get_dilna_unit_state(u4_id),
                        expected_state_version=1,
                    )
                self.assertEqual(err_conc.exception.status, 409)
                self.assertEqual(err_conc.exception.error_code, "KONFLIKT_SOUBEZNEHO_TISKU")

                # --- (4) P1 (5) Autentizovaný GET /dilna/stitek/soubor + párování label_id/version/sha ---
                st_svg_anon, _, _ = portal_mod.dispatch_get("/dilna/stitek/soubor", {"label_id": [d_p4["label"]["label_id"]]}, prof_anon, db=backend)
                self.assertEqual(st_svg_anon, 403)
                st_svg, ct_svg, body_svg = portal_mod.dispatch_get("/dilna/stitek/soubor", {"label_id": [d_p4["label"]["label_id"]]}, prof_3403, db=backend)
                self.assertEqual(st_svg, 200)
                self.assertIn("image/svg+xml", ct_svg)
                self.assertEqual(hashlib.sha256(body_svg).hexdigest(), d_p4["label"]["artwork_sha256"])

                # Chybějící povinné párování -> 422 CHYBI_PAROVANI_STITKU
                st_miss_pair, d_mp = _stitek({"action": "confirm", "unit_id": u4_id, "printer_job_id": "ZEBRA-04"})
                self.assertEqual((st_miss_pair, d_mp["error_code"]), (422, "CHYBI_PAROVANI_STITKU"))

                l4_id = d_p4["label"]["label_id"]
                l4_sha = d_p4["label"]["artwork_sha256"]
                st_bad_lid, d_bl = _stitek({"action": "confirm", "unit_id": u4_id, "label_id": "LBL-JINY", "label_version": "1", "print_file_sha256": l4_sha, "printer_job_id": "ZEBRA-04"})
                self.assertEqual((st_bad_lid, d_bl["error_code"]), (409, "STITEK_ID_NESOUHLASI"))
                st_bad_ver, d_bv = _stitek({"action": "confirm", "unit_id": u4_id, "label_id": l4_id, "label_version": "9", "print_file_sha256": l4_sha, "printer_job_id": "ZEBRA-04"})
                self.assertEqual((st_bad_ver, d_bv["error_code"]), (409, "STITEK_VERZE_NESOUHLASI"))

                # --- (5) P1 (6) Perzistence zamítnuté QC (QC_FAILED + qc_history) a blokace prostého qc=True (portal7) ---
                self.assertEqual(_stitek({"action": "confirm", "unit_id": u4_id, "label_id": l4_id, "label_version": "1", "print_file_sha256": l4_sha, "printer_job_id": "ZEBRA-04"}, prof_3403)[0], 200)
                st_qcf, d_qcf = _stitek({"action": "qc", "unit_id": u4_id, "label_id": l4_id, "label_version": "1", "print_file_sha256": l4_sha, "vystupni_kontrola_ok": False, "poznamka": "PRINT DEFECT"}, prof_3403)
                self.assertEqual(st_qcf, 200, d_qcf)
                self.assertEqual(d_qcf["qc_status"], "FAILED")
                self.assertEqual(d_qcf["label"]["status"], "QC_FAILED")
                reloaded_u4 = backend.get_dilna_unit_state(u4_id)
                ce_job_u4 = reloaded_u4["unit"]["label_jobs"]["CE_NAMEPLATE"]
                self.assertEqual(ce_job_u4["status"], "QC_FAILED")
                self.assertEqual(ce_job_u4["vystupni_kontrola"]["kontrolor_person_no"], 3403)
                self.assertEqual(ce_job_u4["vystupni_kontrola"]["poznamka"], "PRINT DEFECT")
                self.assertEqual(ce_job_u4["qc_history"][0]["note"], "PRINT DEFECT")
                self.assertEqual(dilna_mod.handle_public_label_verify(backend.get_label_store(), d_p4["label"]["verify_url"])[1]["stav"], "ZAMITNUTO_QC")

                # Prosté qc=True bez nápravy -> 409 STITEK_ZAMITNUT_QC
                st_q_no, d_q_no = _stitek({"action": "qc", "unit_id": u4_id, "label_id": l4_id, "label_version": "1", "print_file_sha256": l4_sha, "vystupni_kontrola_ok": True}, prof_3403)
                self.assertEqual((st_q_no, d_q_no["error_code"]), (409, "STITEK_ZAMITNUT_QC"))

                # Doložená náprava -> PRINTED při plném zachování původního zamítnutí v qc_history!
                st_q_rem, d_q_rem = _stitek({"action": "qc", "unit_id": u4_id, "label_id": l4_id, "label_version": "1", "print_file_sha256": l4_sha, "vystupni_kontrola_ok": True, "naprava_poznamka": "Vyměněn termotransferový pás a přetisknuto"}, prof_3403)
                self.assertEqual(st_q_rem, 200, d_q_rem)
                self.assertEqual(len(d_q_rem["label"]["qc_history"]), 2)
                self.assertEqual(d_q_rem["label"]["qc_history"][0]["note"], "PRINT DEFECT")
                self.assertEqual(dilna_mod.handle_public_label_verify(backend.get_label_store(), d_p4["label"]["verify_url"])[1]["stav"], "PLATNY")

                # --- (6) P1 (1) Kontrola 1-TX SQL struktury PgLhutnikBackend přes všechny 3 tabulky ---
                captured_tx: list[str] = []
                pg_b = portal_mod.PgLhutnikBackend()
                pg_b._dilna_stitek_stav_ready = True
                fake_pg_store = dilna_mod.LabelRegistryPgStore()
                fake_pg_store._table_ready = True
                fake_pg_store._run_psql = lambda sql: (captured_tx.append(sql) or "")  # type: ignore[method-assign]
                pg_b.get_label_store = lambda: fake_pg_store  # type: ignore[method-assign]
                pg_b.commit_dilna_stitek_tx(
                    unit_id=u4_id,
                    label_records=[{"label_id": "LBL-1", "label_version": 1, "unit_id": u4_id, "manufacturer_name": "Firma A s.r.o.", "serial_number": "RH-PORT-04", "status": "REVOKED"}],
                    unit_state=reloaded_u4,
                    expected_state_version=2,
                    verification_decl_updates=[("VER-S4-0001", "REVOKED")],
                )
                self.assertEqual(len(captured_tx), 1)
                self.assertIn("BEGIN;", captured_tx[0])
                self.assertIn("pg_advisory_xact_lock", captured_tx[0])
                self.assertIn("polarita_vlna34.dilna_stitky", captured_tx[0])
                self.assertIn("polarita_vlna34.dilna_stitek_stav", captured_tx[0])
                self.assertIn("polarita_vlna34.dilna_overeni", captured_tx[0])
                self.assertIn("COMMIT;", captured_tx[0])
            finally:
                if old_dir is None:
                    os.environ.pop("POLARITA_DILNA_STORAGE_DIR", None)
                else:
                    os.environ["POLARITA_DILNA_STORAGE_DIR"] = old_dir

    def test_r6_limit50_legacy_migration_p0_first_create_race_and_immutable_manufacturer(self) -> None:
        """Regresní test pro kolo 6: 55+ záznamů bez LIMIT 50, migrace UNIT-<SN>, P0 souběh v obou pořadích, neměnný výrobce, HTML pole."""
        import base64
        import os

        portal_spec = importlib.util.spec_from_file_location(
            "polarita_vlna34_portal_r6_test",
            str(ROOT / "nasazeni" / "produkce" / "polarita_vlna34_portal.py"),
        )
        assert portal_spec and portal_spec.loader
        portal_mod = importlib.util.module_from_spec(portal_spec)
        portal_spec.loader.exec_module(portal_mod)

        with tempfile.TemporaryDirectory(prefix="test_i3_r6_") as tmp:
            old_dir = os.environ.get("POLARITA_DILNA_STORAGE_DIR")
            os.environ["POLARITA_DILNA_STORAGE_DIR"] = tmp
            try:
                backend = portal_mod.InMemoryVlna34Backend()
                # Simulace LIMIT 50 na UI seznamu list_dilna_unit_states (jako v PG!), zatímco přímé dotazy jsou neomezené!
                orig_list = backend.list_dilna_unit_states
                backend.list_dilna_unit_states = lambda: orig_list()[-50:]  # type: ignore[method-assign]

                prof_1001 = {"employee_id": "1001", "full_name": "Jednatel", "is_executive": True, "workshop_competent": True}
                prof_3403 = {"employee_id": "3403", "full_name": "Elektrikář", "is_executive": False, "workshop_competent": True}
                photo_raw = b"\xff\xd8\xff\xe0" + b"JFIF-R6-TEST-PHOTO-BYTES-2026"
                photo_b64 = base64.b64encode(photo_raw).decode("ascii")
                photo_sha = hashlib.sha256(photo_raw).hexdigest()

                def _zk(sn: str, spis: str = "POL-2026-00910", mfr: str = "Firma A s.r.o.", fail: bool = False, sw_type: str = "ROZVADEC-R6") -> dict:
                    pts = {pt["code"]: "VYHOVUJE" for pt in dilna_mod.VERIFICATION_POINTS}
                    if fail:
                        pts["WIRING_FUNCTION"] = "NEVYHOVUJE"
                    return {
                        "spis_id": spis, "switchboard_sn": sn, "manufacturer_name": mfr,
                        "switchboard_type": sw_type, "instrument_code": "MER-E2A-001",
                        "pe_resistance_ohm": "0.04", "insulation_resistance_mohm": "480.0",
                        "label_photo_ref": f"stitky/{sn.lower()}.jpg",
                        "label_photo_b64": photo_b64, "label_photo_sha256": photo_sha,
                        "defect_note": "Závada v testu R6" if fail else "", "points": pts,
                    }

                def _stitek(payload: dict, prof: dict = prof_1001) -> tuple[int, dict]:
                    p = dict(payload, format="json")
                    st_c, _ct, raw_b = portal_mod.dispatch_post(
                        "/dilna/stitek", json.dumps(p).encode(), "application/json", prof, db=backend
                    )
                    return st_c, json.loads(raw_b.decode("utf-8"))

                # --- (1) 55 záznamů (Firma A na pozici 1 mimo LIMIT 50!) -> SVG 200 i nejednoznačné S/N 409 ---
                self.assertEqual(portal_mod.dispatch_post("/dilna/zkouska", json.dumps(_zk("RH-PAGE-10", "POL-2026-00910", "Firma A")).encode(), "application/json", prof_1001, db=backend)[0], 200)
                st_p1, d_p1 = _stitek({"action": "print", "switchboard_sn": "RH-PAGE-10", "spis_id": "POL-2026-00910", "manufacturer_name": "Firma A"})
                self.assertEqual(st_p1, 200, d_p1)
                lid_page_a = d_p1["label"]["label_id"]
                sha_page_a = d_p1["label"]["artwork_sha256"]

                for idx in range(54):
                    filler_uid = f"UNIT-POL-2026-00999-FILL{idx:04d}-RH-FILL-{idx:03d}"
                    backend.save_dilna_unit_state(filler_uid, {
                        "unit": {"unit_id": filler_uid, "case_id": "POL-2026-00999", "serial_number": f"RH-FILL-{idx:03d}", "manufacturer_name": "Filler", "label_jobs": {}, "label_history": []},
                        "verifications": {}, "declarations": {}, "revoked_labels": [], "state_version": 1,
                    })
                self.assertEqual(portal_mod.dispatch_post("/dilna/zkouska", json.dumps(_zk("RH-PAGE-10", "POL-2026-00911", "Firma B")).encode(), "application/json", prof_1001, db=backend)[0], 200)
                # Firma A vypadla z LIMIT 50, ale přímý lookup ji stále najde:
                st_svg_55, ct_55, body_55 = portal_mod.dispatch_get("/dilna/stitek/soubor", {"label_id": [lid_page_a]}, prof_3403, db=backend)
                self.assertEqual(st_svg_55, 200)
                self.assertIn("image/svg+xml", ct_55)
                self.assertEqual(hashlib.sha256(body_55).hexdigest(), sha_page_a)
                st_amb_55, d_amb_55 = _stitek({"action": "print", "switchboard_sn": "RH-PAGE-10"})
                self.assertEqual((st_amb_55, d_amb_55["error_code"]), (409, "NEJEDNOZNACNY_ROZVADEC"))

                # --- (2) Legacy migrace UNIT-<SN> -> nové NEVYHOVUJE atomicky zneplatní i starý QR ---
                leg_uid = "UNIT-RH-MIG-09"
                leg_lid = "LBL-RH-MIG-09-CE_NAMEPLATE-V1-LEGACY11"
                leg_url = dilna_mod._build_label_verify_url(label_id=leg_lid, version=1, serial_number="RH-MIG-09")
                backend.get_label_store().upsert_label({
                    "label_id": leg_lid, "label_version": 1, "label_type": "CE_NAMEPLATE",
                    "unit_id": leg_uid, "serial_number": "RH-MIG-09", "manufacturer_name": "Firma A",
                    "status": "PRINTED", "vystupni_kontrola_ok": True, "is_sample": True,
                })
                backend.save_dilna_verification({
                    "verification_id": "VER-LEGACY-09", "spis_id": "POL-2026-00910", "switchboard_sn": "RH-MIG-09",
                    "points_checked": 9, "verdict": "VYHOVUJE", "protocol_sha256": "a" * 64,
                    "declaration_status": "SIGNED", "verifier_id": "1001", "instrument_code": "MER-E2A-001",
                    "payload_json": {"manufacturer_name": "Firma A"},
                })
                backend.save_dilna_unit_state(leg_uid, {
                    "unit": {
                        "unit_id": leg_uid, "case_id": "POL-2026-00910", "serial_number": "RH-MIG-09",
                        "manufacturer_name": "Firma A", "status": "LABELLED", "passport_ref": "PAS-LEG-09",
                        "label_jobs": {"CE_NAMEPLATE": {"label_id": leg_lid, "label_type": "CE_NAMEPLATE", "version": 1, "status": "PRINTED", "vystupni_kontrola_ok": True, "manufacturer_name": "Firma A"}},
                        "label_history": [],
                    },
                    "verifications": {"VER-LEGACY-09": {"verification_id": "VER-LEGACY-09", "unit_id": leg_uid, "status": "CLOSED_PASS"}},
                    "declarations": {"DECL-LEG-09": {"declaration_id": "DECL-LEG-09", "unit_id": leg_uid, "verification_id": "VER-LEGACY-09", "status": "SIGNED"}},
                    "revoked_labels": [], "latest_verification_id": "VER-LEGACY-09", "latest_declaration_id": "DECL-LEG-09",
                    "state_version": 1, "is_sample": True,
                })
                self.assertEqual(dilna_mod.handle_public_label_verify(backend.get_label_store(), leg_url)[1]["stav"], "PLATNY")
                # Nové NEVYHOVUJE pro tutéž (POL-2026-00910, Firma A, RH-MIG-09) -> starý QR okamžitě ZNEPLATNENO!
                self.assertEqual(portal_mod.dispatch_post("/dilna/zkouska", json.dumps(_zk("RH-MIG-09", "POL-2026-00910", "Firma A", fail=True)).encode(), "application/json", prof_1001, db=backend)[0], 422)
                self.assertEqual(dilna_mod.handle_public_label_verify(backend.get_label_store(), leg_url)[1]["stav"], "ZNEPLATNENO")
                self.assertEqual(backend.get_dilna_verification("VER-LEGACY-09")["declaration_status"], "REVOKED")
                self.assertEqual(backend.get_dilna_unit_state(leg_uid)["unit"]["label_jobs"]["CE_NAMEPLATE"]["status"], "REVOKED")

                # --- (3) P0 souběh prvního založení (expected_state_version=None) v OBOU pořadích ---
                # Směr A: NEVYHOVUJE commituje první, starší VYHOVUJE s expected_state_version=None -> 409 rollback!
                self.assertEqual(portal_mod.dispatch_post("/dilna/zkouska", json.dumps(_zk("RH-RACE-A", "POL-2026-00910", "Firma A", fail=True)).encode(), "application/json", prof_1001, db=backend)[0], 422)
                uid_ra = portal_mod._make_dilna_unit_id("POL-2026-00910", "Firma A", "RH-RACE-A")
                with self.assertRaises(portal_mod.m14b.TerminalProblem) as err_ra:
                    backend.commit_dilna_zkouska_tx(
                        verification_row={"verification_id": "VER-STALE-PASS-A", "spis_id": "POL-2026-00910", "switchboard_sn": "RH-RACE-A", "points_checked": 9, "verdict": "VYHOVUJE", "protocol_sha256": "b" * 64, "declaration_status": "SIGNED", "payload_json": {"unit_id": uid_ra, "manufacturer_name": "Firma A"}},
                        unit_id=uid_ra,
                        unit_state=backend.get_dilna_unit_state(uid_ra),
                        expected_state_version=None,
                    )
                self.assertEqual(err_ra.exception.status, 409)
                self.assertIsNone(backend.get_dilna_verification("VER-STALE-PASS-A"))
                self.assertEqual(_stitek({"action": "print", "unit_id": uid_ra})[0], 422)

                # Směr B: VYHOVUJE commituje první, souběžné NEVYHOVUJE (které poprvé vidí None) se samo reloadne a zapíše BLOCKED navrch!
                uid_rb = portal_mod._make_dilna_unit_id("POL-2026-00910", "Firma A", "RH-RACE-B")
                self.assertEqual(portal_mod.dispatch_post("/dilna/zkouska", json.dumps(_zk("RH-RACE-B", "POL-2026-00910", "Firma A", fail=False)).encode(), "application/json", prof_1001, db=backend)[0], 200)
                orig_get_state = backend.get_dilna_unit_state
                stale_once = {"hit": False}
                def _stale_first_read(u: str):
                    if u == uid_rb and not stale_once["hit"]:
                        stale_once["hit"] = True
                        return None  # Simulace souběžného NEVYHOVUJE, které načetlo None před commitem VYHOVUJE!
                    return orig_get_state(u)
                backend.get_dilna_unit_state = _stale_first_read  # type: ignore[method-assign]
                try:
                    st_rb = portal_mod.dispatch_post("/dilna/zkouska", json.dumps(_zk("RH-RACE-B", "POL-2026-00910", "Firma A", fail=True)).encode(), "application/json", prof_1001, db=backend)[0]
                finally:
                    backend.get_dilna_unit_state = orig_get_state  # type: ignore[method-assign]
                self.assertEqual(st_rb, 422)
                self.assertTrue(stale_once["hit"])
                st_rb_final = backend.get_dilna_unit_state(uid_rb)
                self.assertEqual(len(st_rb_final["verifications"]), 2)
                self.assertEqual(_stitek({"action": "print", "unit_id": uid_rb})[0], 422)

                # --- (4) P1 Neměnná identita výrobce při tisku + HTML pole /dilna ---
                self.assertEqual(portal_mod.dispatch_post("/dilna/zkouska", json.dumps(_zk("RH-MFR-13", "POL-2026-00910", "Firma A", sw_type="ROZVADEC-NN-SPEC")).encode(), "application/json", prof_1001, db=backend)[0], 200)
                uid_m13 = portal_mod._make_dilna_unit_id("POL-2026-00910", "Firma A", "RH-MFR-13")
                st_bad_mfr, d_bm = _stitek({"action": "print", "unit_id": uid_m13, "manufacturer_name": "Firma B"})
                self.assertEqual((st_bad_mfr, d_bm["error_code"]), (409, "ROZPOR_IDENTITY_KUSU"))
                st_ok_mfr, d_om = _stitek({"action": "print", "unit_id": uid_m13})
                self.assertEqual(st_ok_mfr, 200, d_om)
                svg_m13 = Path(d_om["label"]["artwork_path"]).read_text(encoding="utf-8")
                self.assertIn("Firma A", svg_m13)
                self.assertNotIn("Firma B", svg_m13)
                self.assertIn("ROZVADEC-NN-SPEC", svg_m13)

                # HTML stránka /dilna má pole manufacturer_name, switchboard_type i předvyplněné formuláře confirm/qc
                st_g, _ctg, html_b = portal_mod.dispatch_get("/dilna", {}, prof_3403, db=backend)
                self.assertEqual(st_g, 200)
                html_s = html_b.decode("utf-8")
                self.assertIn('name="manufacturer_name"', html_s)
                self.assertIn('name="switchboard_type"', html_s)
                self.assertIn("Potvrdit tisk", html_s)
                self.assertIn(d_om["label"]["artwork_sha256"], html_s)

                # Inline QC ve stavu AWAITING_QC: žádná přednastavená kladná volba (povinná prázdná výchozí volba!)
                lid_m13 = d_om["label"]["label_id"]
                sha_m13 = d_om["label"]["artwork_sha256"]
                self.assertEqual(_stitek({
                    "action": "confirm", "unit_id": uid_m13, "label_id": lid_m13,
                    "label_version": "1", "print_file_sha256": sha_m13, "printer_job_id": "ZEBRA-M13-1",
                }, prof_3403)[0], 200)
                html_aw = portal_mod.dispatch_get("/dilna", {}, prof_3403, db=backend)[2].decode("utf-8")
                self.assertIn("<option value='' selected disabled>-- Vyberte výsledek QC --</option>", html_aw)
                self.assertNotIn("<option value='true'>QC OK</option>", html_aw)

                # Inline QC_FAILED: přímo v řádku formulář nápravy (naprava_poznamka + hidden párování + prázdný select) i řízený dotisk!
                self.assertEqual(_stitek({
                    "action": "qc", "unit_id": uid_m13, "label_id": lid_m13, "label_version": "1",
                    "print_file_sha256": sha_m13, "vystupni_kontrola_ok": False, "poznamka": "Odřený roh štítku",
                }, prof_3403)[0], 200)
                html_qcf = portal_mod.dispatch_get("/dilna", {}, prof_3403, db=backend)[2].decode("utf-8")
                self.assertIn("name='naprava_poznamka'", html_qcf)
                self.assertIn("Uvolnit po nápravě QC", html_qcf)
                self.assertIn(f"name='nahrazuje_stitek_id' value='{lid_m13}'", html_qcf)
                self.assertIn("Řízený dotisk (1001)", html_qcf)
                self.assertIn("<option value='' selected disabled>-- Vyberte výsledek QC --</option>", html_qcf)
            finally:
                if old_dir is None:
                    os.environ.pop("POLARITA_DILNA_STORAGE_DIR", None)
                else:
                    os.environ["POLARITA_DILNA_STORAGE_DIR"] = old_dir


if __name__ == "__main__":
    unittest.main()
