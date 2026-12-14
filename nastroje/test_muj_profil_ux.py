#!/usr/bin/env python3
"""Jednotkové testy (unittest, čistý Python 3 stdlib) pro UX karty jednatele
a zaměstnanců v `nasazeni/produkce/polarita-muj-profil.py`.

Ověřuje:
  - 0 duplicitních `href` na celé kartě `/vaclav-sercl-1001` (banner + KPI + 8 oddělení 11–18 + akordeony),
  - všech 8 kanonických oddělení (`11`–`18`) a dynamicky zobrazených všech 20 `ai` kolegů z `AI_DIRECTORY`,
  - přítomnost všech 7 klíčových nových modulů (`/posta`, `/hovory`, `/ocr-faktur`,
    `/van-wms`, `/svj`, `/cashflow`, `/bom-ce`) i `/prehled`,
  - povinný atribut `target="_blank"` a `rel="noopener noreferrer"` u všech aplikačních odkazů
    (kromě `Odhlásit se`),
  - sbalitelné `<details>` akordeony (ve výchozím stavu sbalené, při `flash`/`qr`/`invite` otevřené),
  - bezchybný chod profilu pro běžného zaměstnance (`EMP`) i externího partnera (`SUB`).
"""

from __future__ import annotations

from collections import Counter
from html.parser import HTMLParser
import importlib.util
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
PROFIL_PATH = ROOT / "nasazeni" / "produkce" / "polarita-muj-profil.py"


def _load_profil_module():
    spec = importlib.util.spec_from_file_location("polarita_muj_profil_ux_test", PROFIL_PATH)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Nelze načíst modul {PROFIL_PATH}")
    mod = importlib.util.module_from_spec(spec)
    sys.modules["polarita_muj_profil_ux_test"] = mod
    spec.loader.exec_module(mod)
    return mod


profil = _load_profil_module()


class _LinkAndDetailsParser(HTMLParser):
    """Extrahuje všechny tagy `<a>` a `<details>` včetně jejich atributů a textů."""

    def __init__(self) -> None:
        super().__init__()
        self.links: list[dict[str, str]] = []
        self.details: list[dict[str, object]] = []
        self._in_summary = False
        self._summary_buf: list[str] = []
        self._cur_details: dict[str, object] | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attr_map = {k: ("" if v is None else v) for k, v in attrs}
        if tag == "a":
            self.links.append(attr_map)
        elif tag == "details":
            self._cur_details = {"open": "open" in attr_map, "summary": ""}
            self.details.append(self._cur_details)
        elif tag == "summary" and self._cur_details is not None:
            self._in_summary = True
            self._summary_buf = []

    def handle_data(self, data: str) -> None:
        if self._in_summary:
            self._summary_buf.append(data)

    def handle_endtag(self, tag: str) -> None:
        if tag == "summary" and self._in_summary:
            self._in_summary = False
            if self._cur_details is not None:
                self._cur_details["summary"] = "".join(self._summary_buf).strip()


EXEC_PROFILE = {
    "uid": "uid-1001",
    "email": "vaclav.sercl@polarita.cz",
    "username": "vaclav.sercl",
    "full_name": "Václav Šercl",
    "employee_id": "1001",
    "branch_id": "CZ-101",
    "employment_type": "STAT",
    "groups": ["/kancelare/11-vedeni"],
    "offices": ["11"],
    "is_partner": False,
    "is_executive": True,
    "has_webauthn": True,
}

EMP_PROFILE = {
    "uid": "uid-1002",
    "email": "jan.novak@polarita.cz",
    "username": "jan.novak",
    "full_name": "Jan Novák",
    "employee_id": "1002",
    "branch_id": "CZ-101",
    "employment_type": "EMP",
    "groups": ["/kancelare/14-elektro-revize"],
    "offices": ["14"],
    "is_partner": False,
    "is_executive": False,
    "has_webauthn": True,
}

SUB_PROFILE = {
    "uid": "uid-5501",
    "email": "externista@partner.example",
    "username": "externista",
    "full_name": "Petr Partner",
    "employee_id": "5501",
    "branch_id": "CZ-101",
    "employment_type": "SUB",
    "groups": ["/partneri/externi"],
    "offices": [],
    "is_partner": True,
    "is_executive": False,
    "has_webauthn": False,
}

SAMPLE_METRICS = {
    "decisions_pending": 2,
    "ai_total": 20,
    "ai_live": 20,
    "ai_running": 1,
    "routines_active": 7,
    "vm9999_msgs": 3,
    "sip_avail": 2,
    "chk_ok": 18,
    "chk_warn": 0,
    "chk_down": 0,
    "chk_total": 18,
}

SAMPLE_BKPI = {
    "rozsah_opravneni": "plny",
    "aktivni_mrr_czk": 145000,
    "aktivni_mrr_pocet": 12,
    "klienti_pocet": 28,
    "po_splatnosti_pocet": 1,
    "po_splatnosti_czk": 18500,
    "revize_do_30_dnu": 4,
    "revize_po_lhute": 0,
    "spisy_celkem": 64,
    "query_ms": 11,
}

SAMPLE_USERS = [
    {"employee_id": "1001", "email": "vaclav.sercl@polarita.cz", "full_name": "Václav Šercl", "employment_type": "STAT"},
    {"employee_id": "1002", "email": "jan.novak@polarita.cz", "full_name": "Jan Novák", "employment_type": "EMP"},
]


def _render_mocked(profile: dict, *, bkpi=None, **kwargs) -> str:
    with (
        patch.object(profil, "get_consent", return_value="2026-12-01T10:00:00+00:00"),
        patch.object(profil, "list_active_kc_users", return_value=SAMPLE_USERS),
        patch.object(profil, "next_free_employee_id", return_value="1003"),
        patch.object(profil, "get_executive_metrics", return_value=SAMPLE_METRICS),
        patch.object(profil, "get_business_kpi", return_value=bkpi),
    ):
        return profil.render_profile_page(profile, **kwargs)


class TestExecutiveProfileUx(unittest.TestCase):
    """Ověření čistého designu karty jednatele `/vaclav-sercl-1001` bez duplicit."""

    def test_zero_duplicate_hrefs_and_all_new_modules_present(self) -> None:
        for bkpi_val in (None, SAMPLE_BKPI):
            for prefix in ("", "/muj-profil"):
                with self.subTest(prefix=prefix, has_bkpi=bool(bkpi_val)):
                    html_out = _render_mocked(EXEC_PROFILE, prefix=prefix, bkpi=bkpi_val)
                    parser = _LinkAndDetailsParser()
                    parser.feed(html_out)

                    hrefs = [lnk.get("href", "") for lnk in parser.links]
                    dups = {u: c for u, c in Counter(hrefs).items() if c > 1}
                    self.assertEqual(dups, {}, f"Nalezeny duplicitní URL na kartě jednatele: {dups}")
                    self.assertEqual(len(hrefs), len(set(hrefs)))

                    tile_hrefs = [
                        lnk.get("href", "")
                        for lnk in parser.links
                        if "app-tile" in (lnk.get("class") or "").split()
                    ]
                    self.assertEqual(len(tile_hrefs), len(set(tile_hrefs)))

                    p = prefix.rstrip("/")
                    expected_modules = [
                        f"{p}/prehled" if p else "/prehled",
                        f"{p}/posta" if p else "/posta",
                        f"{p}/hovory" if p else "/hovory",
                        f"{p}/ocr-faktur" if p else "/ocr-faktur",
                        f"{p}/van-wms" if p else "/van-wms",
                        f"{p}/svj" if p else "/svj",
                        f"{p}/cashflow" if p else "/cashflow",
                        f"{p}/bom-ce" if p else "/bom-ce",
                        f"{p}/dohled" if p else "/dohled",
                        f"{p}/planovac" if p else "/planovac",
                    ]
                    for mod_url in expected_modules:
                        self.assertIn(mod_url, hrefs, f"Chybí odkaz na klíčový modul {mod_url}")

                    # PDF nesmí být duplicitně na kartě jednatele (je přímo v hlavičce /telefon)
                    self.assertNotIn("/telefon.pdf", hrefs)
                    self.assertNotIn("/muj-profil/telefon/seznam.pdf", hrefs)

                    # Ověření všech 8 kanonických oddělení (11–18) a všech 20 ai kolegů
                    self.assertEqual([d for d, _, _ in profil.EXEC_APP_GROUPS], ["11", "12", "13", "14", "15", "16", "17", "18"])
                    for dept_title in (
                        "Oddělení 11 — Vedení a strategie",
                        "Oddělení 12 — Marketing, obsah a GEO",
                        "Oddělení 13 — E-shop a nákup",
                        "Oddělení 14 — Elektro zakázky, revize, sklad a Akademie",
                        "Oddělení 15 — Právo, normy a dokumenty",
                        "Oddělení 16 — Finance, pošta a kancelář",
                        "Oddělení 17 — IT, bezpečnost a dohled",
                        "Oddělení 18 — HR, flotila a terén",
                    ):
                        self.assertIn(dept_title, html_out)
                    for ext, name, _sysid, _role, _dept in profil.AI_DIRECTORY:
                        self.assertIn(f"<code>{ext}</code> ai {name}", html_out)

    def test_all_app_links_open_in_new_tab_except_signout(self) -> None:
        html_out = _render_mocked(EXEC_PROFILE, prefix="")
        parser = _LinkAndDetailsParser()
        parser.feed(html_out)
        self.assertGreaterEqual(len(parser.links), 25)

        for lnk in parser.links:
            href = lnk.get("href", "")
            if "sign_out" in href:
                self.assertNotEqual(lnk.get("target"), "_blank")
                continue
            self.assertEqual(
                lnk.get("target"),
                "_blank",
                f"Odkaz {href} musí mít target=\"_blank\", aby karta jednatele zůstala otevřená.",
            )
            rel_tokens = set((lnk.get("rel") or "").split())
            self.assertIn("noopener", rel_tokens, f"Odkaz {href} postrádá rel=noopener")
            self.assertIn("noreferrer", rel_tokens, f"Odkaz {href} postrádá rel=noreferrer")

    def test_accordions_collapsed_by_default_and_open_on_flash_or_qr(self) -> None:
        default_html = _render_mocked(EXEC_PROFILE, prefix="")
        p_def = _LinkAndDetailsParser()
        p_def.feed(default_html)
        self.assertEqual(len(p_def.details), 3)
        for det in p_def.details:
            self.assertFalse(det["open"], f"Sekce '{det['summary']}' má být ve výchozím stavu sbalená.")

        # Po vygenerování QR kódu se automaticky otevře Linphone akordeon
        qr_html = _render_mocked(
            EXEC_PROFILE,
            prefix="",
            qr_url="https://firma.polarita.cz/telefon/provision/tok123.xml",
            qr_svg_html="<img src='data:image/png;base64,AAA'>",
            open_section="phone",
        )
        p_qr = _LinkAndDetailsParser()
        p_qr.feed(qr_html)
        self.assertTrue(p_qr.details[0]["open"])
        self.assertFalse(p_qr.details[1]["open"])
        self.assertFalse(p_qr.details[2]["open"])

        # Po založení/deaktivaci zaměstnance se automaticky otevře HR akordeon
        hr_html = _render_mocked(
            EXEC_PROFILE,
            prefix="",
            flash="Účet EMP-1003 byl úspěšně založen v Keycloaku, Zulipu i Asterisku.",
        )
        p_hr = _LinkAndDetailsParser()
        p_hr.feed(hr_html)
        self.assertFalse(p_hr.details[0]["open"])
        self.assertFalse(p_hr.details[1]["open"])
        self.assertTrue(p_hr.details[2]["open"])

    def test_non_executive_and_partner_profiles_render_cleanly_without_duplicates(self) -> None:
        for prof in (EMP_PROFILE, SUB_PROFILE):
            with self.subTest(emp_type=prof["employment_type"]):
                html_out = _render_mocked(prof, prefix="")
                parser = _LinkAndDetailsParser()
                parser.feed(html_out)

                hrefs = [lnk.get("href", "") for lnk in parser.links]
                dups = {u: c for u, c in Counter(hrefs).items() if c > 1}
                self.assertEqual(dups, {}, f"Duplicitní odkazy pro {prof['employment_type']}: {dups}")
                self.assertEqual(len(parser.details), 2)
                self.assertNotIn("Správa zaměstnanců a partnerů", html_out)
                self.assertIn("Moje firemní aplikace", html_out)
                for lnk in parser.links:
                    if "sign_out" in lnk.get("href", ""):
                        continue
                    self.assertEqual(lnk.get("target"), "_blank")

    def test_business_kpi_cards_are_clickable_unique_links_and_logo_present(self) -> None:
        html_out = _render_mocked(EXEC_PROFILE, bkpi=SAMPLE_BKPI, prefix="")
        parser = _LinkAndDetailsParser()
        parser.feed(html_out)
        hrefs = [lnk.get("href", "") for lnk in parser.links]
        self.assertEqual({u: c for u, c in Counter(hrefs).items() if c > 1}, {})
        links_by_href = {lnk.get("href", ""): lnk for lnk in parser.links}
        for expected in ("/spisy?pohled=pausaly", "/cashflow#po-splatnosti", "/lhutnik/?filtr=do-30-dnu"):
            self.assertIn(expected, links_by_href, f"Chybí klikací KPI karta s odkazem {expected}")
            lnk = links_by_href[expected]
            self.assertEqual(lnk.get("target"), "_blank")
            rel_tokens = set((lnk.get("rel") or "").split())
            self.assertIn("noopener", rel_tokens)
            self.assertIn("noreferrer", rel_tokens)
        self.assertIn("/brand/polarita-logo.jpg", html_out)

    def test_planovac_page_renders_timers_routines_and_watched_portals(self) -> None:
        fake_snap = {
            "generated_at": "2026-12-11T08:00:00+00:00",
            "host_timers": [
                {
                    "host": "polarita-hq",
                    "unit": "polarita-ticr-mesicni-kontrola.timer",
                    "activates": "polarita-ticr-mesicni-kontrola.service",
                    "schedule": "*-*-01 07:30:00 Europe/Prague",
                    "active": "active",
                    "result": "success",
                    "next_run": "Fri 2027-01-01 07:30:00 CET",
                    "last_run": "—",
                    "desc": "Měsíční kontrola zkušebních sad TIČR",
                }
            ],
            "container_timers": [
                {
                    "host": "akademie-test",
                    "unit": "polarita-moodle-cron.timer",
                    "activates": "polarita-moodle-cron.service",
                    "schedule": "každou minutu",
                    "active": "active",
                    "result": "success",
                    "next_run": "Fri 2026-12-11 08:01:00 UTC",
                    "last_run": "Fri 2026-12-11 08:00:00 UTC",
                    "desc": "Pravidelný cron Moodle Akademie",
                }
            ],
            "paperclip_routines": [
                {
                    "title": "HLIDKA-3602-RANNI-PREHLED",
                    "status": "active",
                    "cron": "0 7 * * 1-5",
                    "enabled": "true",
                }
            ],
            "ticr_receipt": {
                "datum_kontroly": "2026-12-11",
                "pocet_sad": 2,
                "stav_zmeny": "initial_baseline",
            },
        }
        with patch.object(profil, "get_scheduled_tasks_snapshot", return_value=fake_snap):
            html_out = profil.render_planovac_page(EXEC_PROFILE, prefix="")
        self.assertIn("Živý plánovač pravidelných úloh", html_out)
        self.assertIn("/planovac?obnovit=1", html_out)
        self.assertIn("/planovac/web-pridat", html_out)
        self.assertIn("polarita-ticr-mesicni-kontrola.timer", html_out)
        self.assertIn("polarita-moodle-cron.timer", html_out)
        self.assertIn("HLIDKA-3602-RANNI-PREHLED", html_out)
        self.assertIn("https://www.ticr.eu/inpage/testove-otazky-ez/", html_out)
        self.assertIn("https://www.e-sbirka.cz/", html_out)
        self.assertIn("https://www.agentura-cas.cz/", html_out)
        self.assertIn("initial_baseline", html_out)

    def test_it_3701_card_includes_planovac_tile_without_duplicates(self) -> None:
        it_profile = {
            "uid": "uid-3701",
            "email": "ondrej.nemec@polarita.cz",
            "username": "ondrej.nemec",
            "full_name": "Ondřej Němec",
            "employee_id": "3701",
            "branch_id": "CZ-101",
            "employment_type": "EMP",
            "groups": ["/kancelare/17-it-secops"],
            "offices": ["17"],
            "is_partner": False,
            "is_executive": False,
            "has_webauthn": True,
        }
        for prefix, expected_href in (("", "/planovac"), ("/muj-profil", "/muj-profil/planovac")):
            with self.subTest(prefix=prefix):
                html_out = _render_mocked(it_profile, prefix=prefix)
                parser = _LinkAndDetailsParser()
                parser.feed(html_out)
                hrefs = [lnk.get("href", "") for lnk in parser.links]
                dups = {u: c for u, c in Counter(hrefs).items() if c > 1}
                self.assertEqual(dups, {}, f"Duplicitní URL na IT kartě 3701: {dups}")
                plan_links = [lnk for lnk in parser.links if lnk.get("href") == expected_href]
                self.assertEqual(len(plan_links), 1, f"Chybí odkaz {expected_href} na kartě IT 3701")
                self.assertEqual(plan_links[0].get("target"), "_blank")
                rel_tokens = set((plan_links[0].get("rel") or "").split())
                self.assertIn("noopener", rel_tokens)
                self.assertIn("noreferrer", rel_tokens)


if __name__ == "__main__":
    unittest.main()
