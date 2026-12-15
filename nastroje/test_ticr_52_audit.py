#!/usr/bin/env python3
"""Adversariální testy hloubkového měsíčního monitoru TIČR pro Polarita 5.2 (Wave G-2).

Ověřuje všech 5 auditních vad z Polarita-audit-5.1.pdf (str. 6):
  1. Otisk sad z obsahu ZIP archivů (detekuje změnu uvnitř ZIPu i při identické URL).
  2. Čistá extrakce kontextu a dat platnosti sad (včetně HTML s <sup>[ZIP]</sup> - platné do/od ...).
  3. Vždy stahuje ZIP archivy i při nezměněné URL, počítá SHA-256 a vnitřní soubory EZ1–EZ7 + otázky.
  4. Oddělené uchování posledního úspěšného stavu: obnova po výpadku (HTTP 503 i prázdná HTTP 200)
     porovnává s posledním dobrým snímkem a NIKDY nehlásí chybně 'initial_baseline' / 'první záznam'.
  5. Prázdná stránka HTTP 200 i stránka bez archivů selže (ok=False, nenulový exit) a nepřepíše baseline.
"""

from __future__ import annotations

import ast
from datetime import datetime, timezone
import hashlib
import importlib.util
import io
import json
from pathlib import Path
import re
import sys
import tempfile
import unittest
import zipfile

ROOT = Path(__file__).resolve().parents[1]
NASTROJE_DIR = ROOT / "nastroje"
TICR_PATH = NASTROJE_DIR / "ticr_mesicni_kontrola.py"


def _load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Nelze načíst modul {path}")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


ticr = _load_module("ticr_mesicni_kontrola_52", TICR_PATH)


def _make_zip_bytes(members: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for name, data in members.items():
            zf.writestr(name, data)
    return buf.getvalue()


LIVE_LIKE_TICR_HTML = """
<html><head><title>EZ testové otázky / TIČR</title></head><body>
<div class="">
  <p>EZ - Testové otázky</p>
  <p><a href="/soubor/ez-testove-otazky-2025-zip/">Testy pro písemnou část zkoušky</a> <sup style="font-size: 0.8em;">[ZIP]</sup> - platné do 31.12.2026</p>
  <p><a href="/soubor/ez-testove-otazky-od-2027-01-01-zip/" target="_blank" rel="noopener">Testy pro písemnou část zkoušky</a> <sup style="font-size: 0.8em;">[ZIP]</sup> - platné od 1.1.2027</p>
</div>
</body></html>
"""

URL_2025 = "https://www.ticr.eu/soubor/ez-testove-otazky-2025-zip/"
URL_2027 = "https://www.ticr.eu/soubor/ez-testove-otazky-od-2027-01-01-zip/"


class TestDeepMonthlyTicrMonitor52(unittest.TestCase):
    """Kompletní adversariální ověření oprav TIČR monitoru pro Polarita 5.2."""

    def _sample_zips_v1(self) -> dict[str, bytes]:
        zip_2025 = _make_zip_bytes(
            {
                "ez1_obecny.txt": (
                    "EZ1 obecný test\n"
                    "01) Co zahrnuje pravidelná kontrola elektrického zařízení?\n"
                    "02) Kdy se provádí výchozí revize elektrické instalace?\n"
                ).encode("utf-8"),
                "ez2_ochrana.txt": (
                    "EZ2 ochrana před úrazem\n"
                    "1) Jaké jsou základní zásady ochrany před nebezpečným dotykem?\n"
                    "2) Jakou funkci plní proudový chránič v instalaci nízkého napětí?\n"
                ).encode("utf-8"),
            }
        )
        zip_2027 = _make_zip_bytes(
            {
                "1_ez1_otazky_2027.txt": (
                    "EZ1 obecný test\n"
                    "1) Jaké povinnosti má provozovatel vyhrazeného zařízení?\n"
                    "2) Jak se dokumentuje předání revizní zprávy provozovateli?\n"
                    "3/ Co musí být zajištěno před uvedením zařízení do provozu?\n"
                ).encode("utf-8"),
                "1_ez4_lps_2027.txt": (
                    "EZ4 ochrana před bleskem\n"
                    "Jak je charakterizována doba trvání blesku?\n"
                    "Jak lze charakterizovat chráněnou stavbu?\n"
                    "3) Jaká je funkce uzemňovací soustavy hromosvodu?\n"
                ).encode("utf-8"),
            }
        )
        return {URL_2025: zip_2025, URL_2027: zip_2027}

    def test_extracts_non_empty_validity_context_and_iso_dates_across_sup_tags(self) -> None:
        extracted = ticr.extract_ticr_packages(LIVE_LIKE_TICR_HTML)
        self.assertEqual(len(extracted["packages"]), 2)
        by_url = {p["url"]: p for p in extracted["packages"]}

        p2025 = by_url[URL_2025]
        self.assertNotEqual(p2025["kontext"], "")
        self.assertIn("31. 12. 2026", p2025["kontext"])
        self.assertEqual(p2025["platnost_popisek"], "do 31. 12. 2026")
        self.assertEqual(p2025["platnost_do"], "2026-12-31")
        self.assertIsNone(p2025["platnost_od"])

        p2027 = by_url[URL_2027]
        self.assertNotEqual(p2027["kontext"], "")
        self.assertIn("1. 1. 2027", p2027["kontext"])
        self.assertEqual(p2027["platnost_popisek"], "od 1. 1. 2027")
        self.assertEqual(p2027["platnost_od"], "2027-01-01")
        self.assertIsNone(p2027["platnost_do"])

    def test_always_downloads_zips_and_detects_in_place_zip_change_at_same_url(self) -> None:
        zips = self._sample_zips_v1()
        download_log: list[str] = []

        def arc_fetch(u: str) -> dict[str, object]:
            download_log.append(u)
            return {"ok": True, "http_status": 200, "content": zips[u], "error": ""}

        with tempfile.TemporaryDirectory() as tmp:
            state_dir = Path(tmp)
            # 1. Výchozí běh (initial_baseline) stáhne oba ZIPy a spočítá SHA-256 i otázky (včetně '3/' a auto-čísel v EZ4).
            rec1 = ticr.run_monthly_ticr_check(
                state_dir=state_dir,
                now_utc=datetime(2026, 12, 11, 7, 30, tzinfo=timezone.utc),
                fetcher=lambda _u: {"ok": True, "http_status": 200, "html": LIVE_LIKE_TICR_HTML, "error": ""},
                archive_fetcher=arc_fetch,
            )
            self.assertTrue(rec1["ok"])
            self.assertEqual(rec1["stav_zmeny"], "initial_baseline")
            self.assertEqual(len(download_log), 2)
            by_url1 = {p["url"]: p for p in rec1["detekovane_sady"]}
            self.assertEqual(by_url1[URL_2027]["zip_sha256"], hashlib.sha256(zips[URL_2027]).hexdigest())
            self.assertEqual(by_url1[URL_2027]["pocet_souboru"], 2)
            self.assertEqual(by_url1[URL_2027]["celkem_otazek"], 6)
            ez_counts = {f["sada_kod"]: f["otazky_pocet"] for f in by_url1[URL_2027]["soubory"]}
            self.assertEqual(ez_counts, {"EZ1": 3, "EZ4": 3})

            # 2. Druhý běh se STEJNOU URL i obsahem -> MUSÍ znovu stáhnout oba ZIPy a vrátit unchanged!
            rec2 = ticr.run_monthly_ticr_check(
                state_dir=state_dir,
                now_utc=datetime(2027, 1, 1, 7, 30, tzinfo=timezone.utc),
                fetcher=lambda _u: {"ok": True, "http_status": 200, "html": LIVE_LIKE_TICR_HTML, "error": ""},
                archive_fetcher=arc_fetch,
            )
            self.assertTrue(rec2["ok"])
            self.assertEqual(rec2["stav_zmeny"], "unchanged")
            self.assertFalse(rec2["zmena_detekovana"])
            self.assertEqual(len(download_log), 4, "Kontrola musí vždy stáhnout oba ZIPy i při stejné URL.")

            # 3. Změna obsahu jedné otázky + přidání č. 4 uvnitř 2027 ZIPu pod PŘESNĚ STEJNOU URL!
            zips[URL_2027] = _make_zip_bytes(
                {
                    "1_ez1_otazky_2027.txt": (
                        "EZ1 obecný test\n"
                        "1) Jaké povinnosti má provozovatel vyhrazeného zařízení?\n"
                        "2) Jak se dokumentuje předání revizní zprávy provozovateli v aktualizovaném znění?\n"
                        "3/ Co musí být zajištěno před uvedením zařízení do provozu?\n"
                        "4) Jaká je nová povinnost při kontrole elektrického rozvaděče?\n"
                    ).encode("utf-8"),
                    "1_ez4_lps_2027.txt": (
                        "EZ4 ochrana před bleskem\n"
                        "Jak je charakterizována doba trvání blesku?\n"
                        "Jak lze charakterizovat chráněnou stavbu?\n"
                        "3) Jaká je funkce uzemňovací soustavy hromosvodu?\n"
                    ).encode("utf-8"),
                }
            )
            rec3 = ticr.run_monthly_ticr_check(
                state_dir=state_dir,
                now_utc=datetime(2027, 2, 1, 7, 30, tzinfo=timezone.utc),
                fetcher=lambda _u: {"ok": True, "http_status": 200, "html": LIVE_LIKE_TICR_HTML, "error": ""},
                archive_fetcher=arc_fetch,
            )
            self.assertTrue(rec3["ok"])
            self.assertEqual(rec3["stav_zmeny"], "changed")
            self.assertTrue(rec3["zmena_detekovana"])
            self.assertEqual(rec3["schvaleni_garant"]["stav"], "vyzaduje_schvaleni_zmeny")
            self.assertNotEqual(rec3["otisk_sad_sha256"], rec2["otisk_sad_sha256"])

            changed_archives = rec3["zmeny_detail"]["zmenene_sady"]
            self.assertEqual(len(changed_archives), 1)
            self.assertEqual(changed_archives[0]["url"], URL_2027)
            mod_files = changed_archives[0]["zmenene_soubory"]
            self.assertEqual(len(mod_files), 1)
            self.assertEqual(mod_files[0]["sada_kod"], "EZ1")
            self.assertEqual(mod_files[0]["zmenene_otazky"], [2])
            self.assertEqual(mod_files[0]["pridane_otazky"], [4])
            self.assertEqual(mod_files[0]["odebrane_otazky"], [])

            tasks = rec3["ukoly_pro_garanta"]
            self.assertEqual(len(tasks), 1)
            self.assertEqual(tasks[0]["garant_id"], "3404")
            self.assertEqual(tasks[0]["sada_kod"], "EZ1")
            self.assertIn("2", tasks[0]["popis"])
            self.assertIn("4", tasks[0]["popis"])

    def test_empty_http_200_and_outage_preserve_last_good_baseline(self) -> None:
        zips = self._sample_zips_v1()
        arc_fetch = lambda u: {"ok": True, "http_status": 200, "content": zips[u], "error": ""}

        with tempfile.TemporaryDirectory() as tmp:
            state_dir = Path(tmp)
            # 1. Úspěšný výchozí běh.
            rec1 = ticr.run_monthly_ticr_check(
                state_dir=state_dir,
                now_utc=datetime(2026, 12, 11, 7, 30, tzinfo=timezone.utc),
                fetcher=lambda _u: {"ok": True, "http_status": 200, "html": LIVE_LIKE_TICR_HTML, "error": ""},
                archive_fetcher=arc_fetch,
            )
            self.assertTrue(rec1["ok"])
            baseline_sha = rec1["otisk_sad_sha256"]
            good_file = state_dir / "posledni-uspesna-kontrola.json"
            self.assertTrue(good_file.is_file())

            # 2. Prázdná stránka HTTP 200 -> MUSÍ selhat (ok=False) a NESMÍ přepsat poslední úspěšný stav!
            rec_empty = ticr.run_monthly_ticr_check(
                state_dir=state_dir,
                now_utc=datetime(2027, 1, 1, 7, 30, tzinfo=timezone.utc),
                fetcher=lambda _u: {"ok": True, "http_status": 200, "html": "", "error": ""},
                archive_fetcher=arc_fetch,
            )
            self.assertFalse(rec_empty["ok"])
            self.assertEqual(rec_empty["stav_zmeny"], "empty_or_invalid_page")
            self.assertEqual(rec_empty["pocet_sad"], 0)
            self.assertEqual(json.loads(good_file.read_text(encoding="utf-8"))["otisk_sad_sha256"], baseline_sha)

            # 3. Stránka HTTP 200 bez jediného platného odkazu na ZIP -> MUSÍ selhat!
            rec_no_links = ticr.run_monthly_ticr_check(
                state_dir=state_dir,
                now_utc=datetime(2027, 1, 2, 7, 30, tzinfo=timezone.utc),
                fetcher=lambda _u: {"ok": True, "http_status": 200, "html": "<html><body>Údržba webu</body></html>", "error": ""},
                archive_fetcher=arc_fetch,
            )
            self.assertFalse(rec_no_links["ok"])
            self.assertEqual(rec_no_links["stav_zmeny"], "empty_or_invalid_page")

            # 4. Výpadek HTTP 503 -> MUSÍ selhat a NESMÍ zničit poslední úspěšný stav!
            rec_503 = ticr.run_monthly_ticr_check(
                state_dir=state_dir,
                now_utc=datetime(2027, 1, 3, 7, 30, tzinfo=timezone.utc),
                fetcher=lambda _u: {"ok": False, "http_status": 503, "html": "", "error": "HTTP 503"},
                archive_fetcher=arc_fetch,
            )
            self.assertFalse(rec_503["ok"])
            self.assertEqual(rec_503["stav_zmeny"], "fetch_error")
            self.assertEqual(rec_503["posledni_uspesny_stav"]["otisk_sad_sha256"], baseline_sha)

            # 5. Výpadek stahování ZIPu (HTTP 502 na jeden z archivů) -> MUSÍ selhat a NESMÍ zničit baseline!
            rec_bad_zip = ticr.run_monthly_ticr_check(
                state_dir=state_dir,
                now_utc=datetime(2027, 1, 4, 7, 30, tzinfo=timezone.utc),
                fetcher=lambda _u: {"ok": True, "http_status": 200, "html": LIVE_LIKE_TICR_HTML, "error": ""},
                archive_fetcher=lambda _u: {"ok": False, "http_status": 502, "content": b"", "error": "HTTP 502"},
            )
            self.assertFalse(rec_bad_zip["ok"])
            self.assertEqual(rec_bad_zip["stav_zmeny"], "archive_fetch_error")

            # 6. Následný úspěšný běh po sérii výpadků -> MUSÍ porovnat proti původnímu baseline -> 'unchanged' (NIKDY 'initial_baseline'!)
            rec_recovered = ticr.run_monthly_ticr_check(
                state_dir=state_dir,
                now_utc=datetime(2027, 1, 5, 7, 30, tzinfo=timezone.utc),
                fetcher=lambda _u: {"ok": True, "http_status": 200, "html": LIVE_LIKE_TICR_HTML, "error": ""},
                archive_fetcher=arc_fetch,
            )
            self.assertTrue(rec_recovered["ok"])
            self.assertEqual(rec_recovered["stav_zmeny"], "unchanged")
            self.assertNotEqual(rec_recovered["stav_zmeny"], "initial_baseline")
            self.assertEqual(rec_recovered["predchozi_datum"], "2026-12-11")
            self.assertEqual(rec_recovered["predchozi_otisk_sad_sha256"], baseline_sha)

    def test_90_and_7_question_archives_under_changed_url_preserve_650_approved_set(self) -> None:
        """Regrese P1-09 (Polarita-5.4): 90 (1 část) ani 7 (7×1 otázka) nesmí přepsat schválených 650 ani při změně URL téže edice."""
        counts = {"EZ1": 90, "EZ2": 100, "EZ3": 140, "EZ4": 100, "EZ5": 100, "EZ6": 40, "EZ7": 80}
        zip_650 = _make_zip_bytes(
            {
                f"1_{code.lower()}_2027.txt": (
                    "\n".join([f"{code} sada"] + [f"{i}) Odborná otázka {code} č. {i}?" for i in range(1, n + 1)]) + "\n"
                ).encode("utf-8")
                for code, n in counts.items()
            }
        )
        zip_90_only = _make_zip_bytes(
            {
                "1_ez1_2027.txt": (
                    "\n".join(["EZ1 sada"] + [f"{i}) Odborná otázka EZ1 č. {i}?" for i in range(1, 91)]) + "\n"
                ).encode("utf-8")
            }
        )
        zip_7_stub = _make_zip_bytes(
            {
                f"1_{code.lower()}_2027.txt": f"{code} sada\n1) Jediná ukázková otázka {code}?\n".encode("utf-8")
                for code in counts
            }
        )
        html_v1 = (
            "<html><body><p><a href=\"/soubor/ez-testove-otazky-od-2027-01-01-zip/\">Testy</a> - platné od 1.1.2027</p></body></html>"
        )
        html_changed_url = (
            "<html><body><p><a href=\"/soubor/ez-testove-otazky-od-2027-01-01-v2-zip/\">Testy</a> - platné od 1.1.2027</p></body></html>"
        )

        with tempfile.TemporaryDirectory() as tmp:
            state_dir = Path(tmp)
            rec_ok = ticr.run_monthly_ticr_check(
                state_dir=state_dir,
                now_utc=datetime(2027, 1, 1, 7, 30, tzinfo=timezone.utc),
                fetcher=lambda _u: {"ok": True, "http_status": 200, "html": html_v1, "error": ""},
                archive_fetcher=lambda _u: {"ok": True, "http_status": 200, "content": zip_650, "error": ""},
            )
            self.assertTrue(rec_ok["ok"])
            self.assertEqual(rec_ok["schvalena_sada"]["celkem_otazek"], 650)

            # 1. Změna URL téže edice 2027 s pouze 1 částí (90 otázek) -> odmítnuto, schvalena_sada=650 zachována, otevřen úkol 3404!
            rec_90 = ticr.run_monthly_ticr_check(
                state_dir=state_dir,
                now_utc=datetime(2027, 2, 1, 7, 30, tzinfo=timezone.utc),
                fetcher=lambda _u: {"ok": True, "http_status": 200, "html": html_changed_url, "error": ""},
                archive_fetcher=lambda _u: {"ok": True, "http_status": 200, "content": zip_90_only, "error": ""},
            )
            self.assertFalse(rec_90["ok"])
            self.assertEqual(rec_90["stav_zmeny"], "incomplete_archive")
            self.assertEqual(rec_90["schvalena_sada"]["celkem_otazek"], 650)
            self.assertEqual(rec_90["nove_zjistena_sada"]["celkem_otazek"], 90)
            self.assertGreaterEqual(len(rec_90["ukoly_pro_garanta"]), 1)
            good_90 = json.loads((state_dir / "posledni-uspesna-kontrola.json").read_text(encoding="utf-8"))
            self.assertEqual(good_90["detekovane_sady"][0]["celkem_otazek"], 650)

            # 2. Změna URL téže edice 2027 se 7 jednopoložkovými částmi (7 otázek) -> odmítnuto, schvalena_sada=650 zachována!
            rec_7 = ticr.run_monthly_ticr_check(
                state_dir=state_dir,
                now_utc=datetime(2027, 2, 1, 8, 30, tzinfo=timezone.utc),
                fetcher=lambda _u: {"ok": True, "http_status": 200, "html": html_changed_url, "error": ""},
                archive_fetcher=lambda _u: {"ok": True, "http_status": 200, "content": zip_7_stub, "error": ""},
            )
            self.assertFalse(rec_7["ok"])
            self.assertEqual(rec_7["stav_zmeny"], "incomplete_archive")
            self.assertEqual(rec_7["schvalena_sada"]["celkem_otazek"], 650)
            self.assertEqual(rec_7["nove_zjistena_sada"]["celkem_otazek"], 7)
            self.assertGreaterEqual(len(rec_7["ukoly_pro_garanta"]), 1)
            good_7 = json.loads((state_dir / "posledni-uspesna-kontrola.json").read_text(encoding="utf-8"))
            self.assertEqual(good_7["detekovane_sady"][0]["celkem_otazek"], 650)

    def test_repo_invariants_for_ticr_monitor(self) -> None:
        canon = json.loads((NASTROJE_DIR / "kanon.json").read_text(encoding="utf-8"))
        for path in (TICR_PATH, Path(__file__)):
            src = path.read_text(encoding="utf-8")
            for rule in canon["forbidden"]:
                if rule.get("scope") == "core":
                    continue
                self.assertIsNone(
                    re.search(rule["pattern"], src),
                    f"{path.name} porušuje kanon.json: {rule['reason']}",
                )
            tree = ast.parse(src, filename=str(path))
            for node in ast.walk(tree):
                if isinstance(node, ast.Name) and node.id.startswith("db_"):
                    self.fail(f"{path.name}:{node.lineno} používá zakázanou proměnnou {node.id!r}")
                if isinstance(node, ast.arg) and node.arg.startswith("db_"):
                    self.fail(f"{path.name}:{node.lineno} používá zakázaný parametr {node.arg!r}")


if __name__ == "__main__":
    unittest.main(verbosity=2)
