#!/usr/bin/env python3
"""Jednotkové testy (unittest, čistý Python 3 stdlib) pro živý router Vlny 3+4
(`polarita_vlna34_portal.py`), nasazovací skript (`nasad-vlna34-portal.py`)
a SQL schéma (`vlna34_schema.sql`).
"""

from __future__ import annotations

import html
import importlib.util
import json
from pathlib import Path
import subprocess
import sys
import unittest
from unittest.mock import patch
from urllib.parse import urlencode
import xml.etree.ElementTree as ET

ROOT = Path(__file__).resolve().parents[1]
PROD_DIR = ROOT / "nasazeni" / "produkce"
PORTAL_PATH = PROD_DIR / "polarita_vlna34_portal.py"
DEPLOY_PATH = PROD_DIR / "nasad-vlna34-portal.py"
SCHEMA_PATH = PROD_DIR / "vlna34_schema.sql"
PROFIL_PATH = PROD_DIR / "polarita-muj-profil.py"


def _load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Nelze načíst modul {path}")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


portal = _load_module("polarita_vlna34_portal_test", PORTAL_PATH)
deploy = _load_module("nasad_vlna34_portal_test", DEPLOY_PATH)

EXEC_PROFILE = {
    "uid": "vaclav.sercl",
    "email": "vaclav.sercl@polarita.cz",
    "full_name": "Václav Šercl",
    "employee_id": "1001",
    "offices": ["11"],
    "groups": ["11-vedeni"],
    "is_executive": True,
    "is_partner": False,
}


class TestVlna34PortalGetRoutes(unittest.TestCase):
    """Ověření všech 11 modulových GET obrazovek a vedlejších GET rout."""

    def setUp(self) -> None:
        self.db = portal.InMemoryVlna34Backend()

    def test_all_eleven_main_get_routes_return_200_html(self) -> None:
        routes = (
            "/teren",
            "/van-wms",
            "/dilna",
            "/svj",
            "/jednoklik",
            "/verejny-asistent",
            "/ocr-faktur",
            "/cashflow",
            "/bom",
            "/skoleni",
            "/prirucka",
        )
        for route in routes:
            with self.subTest(route=route):
                self.assertTrue(portal.handles_get(route))
                self.assertTrue(portal.handles_get("/muj-profil" + route))
                st, ct, body = portal.dispatch_get(route, {}, EXEC_PROFILE, prefix="/muj-profil", db=self.db)
                self.assertEqual(st, 200)
                self.assertIn("text/html", ct)
                text = body.decode("utf-8")
                self.assertIn("Polarita s.r.o.", text)
                self.assertIn("/muj-profil/", text)

    def test_pwa_assets_and_api_vyjezdy(self) -> None:
        st_off, ct_off, b_off = portal.dispatch_get("/teren/offline", {}, EXEC_PROFILE, db=self.db)
        self.assertEqual(st_off, 200)
        self.assertIn("text/html", ct_off)
        self.assertIn("Offline", b_off.decode("utf-8"))

        st_man, ct_man, b_man = portal.dispatch_get("/teren/manifest.webmanifest", {}, EXEC_PROFILE, db=self.db)
        self.assertEqual(st_man, 200)
        self.assertIn("manifest+json", ct_man)
        manifest = json.loads(b_man.decode("utf-8"))
        self.assertIn("name", manifest)

        st_sw, ct_sw, b_sw = portal.dispatch_get("/teren/sw.js", {}, EXEC_PROFILE, db=self.db)
        self.assertEqual(st_sw, 200)
        self.assertIn("javascript", ct_sw)
        self.assertGreater(len(b_sw), 50)

        st_api, ct_api, b_api = portal.dispatch_get("/api/teren/vyjezdy", {}, EXEC_PROFILE, db=self.db)
        self.assertEqual(st_api, 200)
        self.assertIn("application/json", ct_api)
        payload = json.loads(b_api.decode("utf-8"))
        self.assertTrue(payload["ok"])
        self.assertGreaterEqual(len(payload["protocols"]), 2)

    def test_svj_acl_audit_18_of_18_pass(self) -> None:
        st, ct, body = portal.dispatch_get("/svj/acl-audit", {"format": ["json"]}, EXEC_PROFILE, db=self.db)
        self.assertEqual(st, 200)
        self.assertIn("application/json", ct)
        report = json.loads(body.decode("utf-8"))
        self.assertEqual(report["passed_checks"], 18)
        self.assertEqual(report["total_checks"], 18)

        st_h, ct_h, body_h = portal.dispatch_get("/svj/acl-audit", {}, EXEC_PROFILE, db=self.db)
        self.assertEqual(st_h, 200)
        self.assertIn("text/html", ct_h)
        self.assertIn("18 / 18", body_h.decode("utf-8"))

    def test_kokpit_vlna34_cards_contain_all_11_links(self) -> None:
        html_cards = portal.render_kokpit_vlna34_cards(prefix="/muj-profil")
        for route, title, _desc in portal.KOKPIT_VLNA34_CARDS:
            self.assertIn(f'href="/muj-profil{route}"', html_cards)
            self.assertIn(html.escape(title, quote=True), html_cards)


class TestVlna34PortalMutationsAndDownloads(unittest.TestCase):
    """Ověření POST mutací, stavů 410/422 a binárních výstupů PDF/XML/VTT."""

    def setUp(self) -> None:
        self.db = portal.InMemoryVlna34Backend()

    def test_m13_teren_sync_persists_and_deduplicates(self) -> None:
        form = urlencode({
            "spis_id": "POL-2026-00413",
            "idempotency_key": "idem-unit-test-m13-01",
            "meter_code": "MER-E2A-001",
            "technician_id": "3403",
        }).encode("utf-8")
        st1, ct1, b1 = portal.dispatch_post("/api/teren/sync", form, "application/x-www-form-urlencoded", EXEC_PROFILE, db=self.db)
        self.assertEqual(st1, 200)
        self.assertIn("application/json", ct1)
        res1 = json.loads(b1.decode("utf-8"))
        self.assertTrue(res1["ok"])
        self.assertEqual(res1["inserted"], 1)

        # Opakované odeslání stejného klíče idempotence nevytvoří duplikát v DB
        st2, _ct2, b2 = portal.dispatch_post("/api/teren/sync", form, "application/x-www-form-urlencoded", EXEC_PROFILE, db=self.db)
        self.assertEqual(st2, 200)
        res2 = json.loads(b2.decode("utf-8"))
        self.assertEqual(res2["inserted"], 0)

    def test_m14_van_wms_issue_piece_and_cable_drum_mm(self) -> None:
        form_drum = urlencode({
            "van_code": "VAN-01",
            "spis_id": "POL-2026-00101",
            "sku": "CYKY-J-3X25",
            "qty": "2.5",
            "length_mm": "2500",
        }).encode("utf-8")
        st, ct, body = portal.dispatch_post("/van-wms/vydat", form_drum, "application/x-www-form-urlencoded", EXEC_PROFILE, db=self.db)
        self.assertEqual(st, 200)
        self.assertIn("text/html", ct)
        self.assertIn("CYKY-J-3X25", body.decode("utf-8"))
        drum = next(r for r in self.db.list_van_stock("VAN-01") if r["sku"] == "CYKY-J-3X25")
        self.assertEqual(drum["remaining_mm"], 47500)
        self.assertAlmostEqual(drum["qty"], 47.5)

    def test_m14_dilna_and_pujcovna_calibration_lock_422(self) -> None:
        # Validní přístroj projde
        ok_form = urlencode({
            "spis_id": "POL-2026-00101",
            "switchboard_sn": "RH-2026-099",
            "instrument_code": "MER-E2A-001",
        }).encode("utf-8")
        st_ok, _, body_ok = portal.dispatch_post("/dilna/zkouska", ok_form, "application/x-www-form-urlencoded", EXEC_PROFILE, db=self.db)
        self.assertEqual(st_ok, 200)
        self.assertIn("RH-2026-099", body_ok.decode("utf-8"))

        # Expirovaný přístroj MER-E2A-EXP musí vrátit 422 KALIBRACE_PROPADLA (dílna i půjčovna)
        bad_workshop = urlencode({
            "spis_id": "POL-2026-00101",
            "switchboard_sn": "RH-2026-100",
            "instrument_code": "MER-E2A-EXP",
        }).encode("utf-8")
        st_bad_w, _, body_bad_w = portal.dispatch_post("/dilna/zkouska", bad_workshop, "application/x-www-form-urlencoded", EXEC_PROFILE, db=self.db)
        self.assertEqual(st_bad_w, 422)
        self.assertIn("KALIBRACE_PROPADLA", body_bad_w.decode("utf-8"))

        bad_rental = urlencode({
            "asset_code": "MER-E2A-EXP",
            "tenant_name": "Elektro Partner",
        }).encode("utf-8")
        st_bad_r, _, body_bad_r = portal.dispatch_post("/dilna/pujcovna", bad_rental, "application/x-www-form-urlencoded", EXEC_PROFILE, db=self.db)
        self.assertEqual(st_bad_r, 422)
        self.assertIn("KALIBRACE_PROPADLA", body_bad_r.decode("utf-8"))

    def test_m15_svj_create_request_and_xss_escaping(self) -> None:
        xss_title = '<script>alert("xss-svj")</script>'
        form = urlencode({
            "building_id": "BLD-SLUNECNI-14",
            "org_id": "ORG-SVJ-SLUNECNI",
            "spis_id": "POL-2026-00101",
            "priority": "HIGH",
            "title": xss_title,
            "description": "Popis s <img src=x onerror=alert(1)>",
        }).encode("utf-8")
        st, _, body = portal.dispatch_post("/svj/pozadavek", form, "application/x-www-form-urlencoded", EXEC_PROFILE, db=self.db)
        self.assertEqual(st, 200)
        html_out = body.decode("utf-8")
        self.assertNotIn("<script>alert(", html_out)
        self.assertNotIn("<img src=x", html_out)
        self.assertIn("&lt;script&gt;alert(&quot;xss-svj&quot;)&lt;/script&gt;", html_out)

    def test_m16_jednoklik_confirm_returns_200_then_410_gone_and_nabidka(self) -> None:
        tok = "tok-slunecni-2026-active-01"
        st1, _, b1 = portal.dispatch_get("/jednoklik/potvrdit", {"token": [tok]}, EXEC_PROFILE, db=self.db)
        self.assertEqual(st1, 200)
        self.assertIn("potvrzen", b1.decode("utf-8").lower())

        st2, _, b2 = portal.dispatch_get("/jednoklik/potvrdit", {"token": [tok]}, EXEC_PROFILE, db=self.db)
        self.assertEqual(st2, 410)
        self.assertIn("410 Gone", b2.decode("utf-8"))

        # Vytvoření nového tokenu + výběr S3 nabídky
        f_tok = urlencode({"spis_id": "POL-2026-00103", "building_id": "BLD-KVETNOVA-4", "scheduled_term": "2026-12-23 08:00"}).encode("utf-8")
        st_cr, _, _ = portal.dispatch_post("/jednoklik/vytvorit", f_tok, "application/x-www-form-urlencoded", EXEC_PROFILE, db=self.db)
        self.assertEqual(st_cr, 200)

        f_nab = urlencode({
            "spis_id": "POL-2026-00103",
            "client_name": "Bytový dům Květnová 4",
            "variant_code": "ELEKTRO_SPRAVA_MRR",
            "contact_name": "Pavel Svoboda",
            "contact_email": "svoboda@kvetnova4.example",
        }).encode("utf-8")
        st_nab, _, b_nab = portal.dispatch_post("/jednoklik/nabidka", f_nab, "application/x-www-form-urlencoded", EXEC_PROFILE, db=self.db)
        self.assertEqual(st_nab, 200)
        self.assertIn("ELEKTRO_SPRAVA_MRR", b_nab.decode("utf-8"))

    def test_m19_ocr_four_eyes_and_valid_isdoc_xml_download(self) -> None:
        form = urlencode({"invoice_id": "FAC-2026-001", "action": "approve"}).encode("utf-8")
        st, _, body = portal.dispatch_post("/ocr-faktur/schvalit", form, "application/x-www-form-urlencoded", EXEC_PROFILE, db=self.db)
        self.assertEqual(st, 200)
        self.assertIn("schvalit_k_uhrade", body.decode("utf-8"))
        inv = self.db.get_ocr_invoice("FAC-2026-001")
        self.assertEqual(inv["liquidity_status"], "uvolnit_k_uhrade")
        self.assertTrue(inv["uol_xml_sha256"])

        st_xml, ct_xml, b_xml = portal.dispatch_get("/ocr-faktur/xml", {"invoice_id": ["FAC-2026-001"]}, EXEC_PROFILE, db=self.db)
        self.assertEqual(st_xml, 200)
        self.assertIn("application/xml", ct_xml)
        root = ET.fromstring(b_xml.decode("utf-8"))
        self.assertTrue(root.tag.endswith("Invoice"))

    def test_m20_cashflow_four_axis_update_and_unbilled_detection(self) -> None:
        st_get, _, b_get = portal.dispatch_get("/cashflow", {}, EXEC_PROFILE, db=self.db)
        self.assertEqual(st_get, 200)
        html_get = b_get.decode("utf-8")
        self.assertIn("<svg", html_get)
        self.assertIn("NEVYFAKTUROVÁNO!", html_get)

        form = urlencode({
            "spis_id": "POL-2026-00101",
            "axis": "fakturacni",
            "new_state": "vyfakturovano",
            "billed_amount_czk": "148500.00",
        }).encode("utf-8")
        st_post, _, b_post = portal.dispatch_post("/cashflow/osa", form, "application/x-www-form-urlencoded", EXEC_PROFILE, db=self.db)
        self.assertEqual(st_post, 200)
        self.assertIn("vyfakturovano", b_post.decode("utf-8"))

    def test_m21_bom_revision_and_ce_passport_pdf(self) -> None:
        form = urlencode({
            "bom_id": "BOM-2026-021",
            "sku": "JISTIC-B16-1P",
            "qty": "16",
            "change_reason": "Navýšení počtu jističů v3",
        }).encode("utf-8")
        st, _, body = portal.dispatch_post("/bom/revize", form, "application/x-www-form-urlencoded", EXEC_PROFILE, db=self.db)
        self.assertEqual(st, 200)
        self.assertIn("v3", body.decode("utf-8"))
        self.assertEqual(len(self.db.list_bom_versions("BOM-2026-021")), 3)

        st_pdf, ct_pdf, b_pdf = portal.dispatch_get("/bom/pas-ce.pdf", {"bom_id": ["BOM-2026-021"]}, EXEC_PROFILE, db=self.db)
        self.assertEqual(st_pdf, 200)
        self.assertEqual(ct_pdf, "application/pdf")
        self.assertTrue(b_pdf.startswith(b"%PDF-1.4"))

    def test_m22_skoleni_waitlist_fifo_and_vtt_download(self) -> None:
        # Termín TERM-2026-01 je plný (2/2 CONFIRMED) -> nový zápis jde do WAITLISTED
        f_enr = urlencode({
            "term_code": "TERM-2026-01",
            "action": "enroll",
            "participant_name": "Ondřej Nový",
            "participant_email": "ondrej.novy@partner.example",
        }).encode("utf-8")
        st1, _, b1 = portal.dispatch_post("/skoleni/waitlist", f_enr, "application/x-www-form-urlencoded", EXEC_PROFILE, db=self.db)
        self.assertEqual(st1, 200)
        self.assertIn("WAITLISTED", b1.decode("utf-8"))

        # Odhlášení jednoho CONFIRMED účastníka povýší první WAITLISTED osobu (jana.svobodova)
        f_can = urlencode({
            "term_code": "TERM-2026-01",
            "action": "cancel",
            "participant_email": "karel.novak@partner.example",
        }).encode("utf-8")
        st2, _, b2 = portal.dispatch_post("/skoleni/waitlist", f_can, "application/x-www-form-urlencoded", EXEC_PROFILE, db=self.db)
        self.assertEqual(st2, 200)
        self.assertIn("FIFO povýšení: jana.svobodova@partner.example", b2.decode("utf-8"))

        st_vtt, ct_vtt, b_vtt = portal.dispatch_get("/skoleni/titulky.vtt", {}, EXEC_PROFILE, db=self.db)
        self.assertEqual(st_vtt, 200)
        self.assertIn("text/vtt", ct_vtt)
        self.assertTrue(b_vtt.decode("utf-8").startswith("WEBVTT"))

    def test_m23_prirucka_manual_pdf_v14(self) -> None:
        st, ct, b_pdf = portal.dispatch_get("/prirucka/manual.pdf", {}, EXEC_PROFILE, db=self.db)
        self.assertEqual(st, 200)
        self.assertEqual(ct, "application/pdf")
        self.assertTrue(b_pdf.startswith(b"%PDF-1.4"))


class TestSecuritySqlAndDeploy(unittest.TestCase):
    """Ověření SQL escapování, PgLhutnikBackend příkazu a idempotence nasad-vlna34-portal.py."""

    def test_sql_literal_and_pg_backend_invocation(self) -> None:
        self.assertEqual(portal._sql_lit("O'Reilly -- ; DROP TABLE"), "'O''Reilly -- ; DROP TABLE'")
        with self.assertRaises(ValueError):
            portal._sql_lit("abc\x00def")
        with self.assertRaises(ValueError):
            portal._sql_id("bad; DROP TABLE")
        with self.assertRaises(ValueError):
            portal._sql_date("2026-13-45")

        pg = portal.PgLhutnikBackend()
        fake_proc = subprocess.CompletedProcess(
            args=["incus"],
            returncode=0,
            stdout='[{"spis_id":"POL-2026-00101"}]',
            stderr="",
        )
        with patch.object(portal.subprocess, "run", return_value=fake_proc) as run_mock:
            rows = pg.list_four_axis_cases()
        self.assertEqual(rows, [{"spis_id": "POL-2026-00101"}])
        cmd = run_mock.call_args[0][0]
        self.assertEqual(
            cmd[:11],
            ["incus", "exec", "-T", "postgres-test", "--", "runuser", "-u", "postgres", "--", "psql", "-XqAt"],
        )
        self.assertIn("db_erp_lhutnik", cmd)

    def test_patch_muj_profil_py_is_idempotent_with_live_anchors(self) -> None:
        synthetic_live = '''from pathlib import Path
from urllib.parse import parse_qs, urlparse
import html

CMDK_JS_FILE = Path("/usr/local/lib/polarita-portal/kokpit-cmdk.js")
import kokpit_hlas

def render_profile_page(profile, prefix=""):
    cockpit_top = f"""
        <div class="card">
          <h2>Obchodní a provozní KPI</h2>
        </div>
    """
    return cockpit_top

class ProfilHandler:
    def do_GET(self):
        parsed = urlparse(self.path)
        origin, prefix = self.host_context()
        path = self.normalize_route(parsed.path)
        if path == "/api/kpi":
            return

    def do_POST(self):
        parsed = urlparse(self.path)
        origin, prefix = self.host_context()
        path = self.normalize_route(parsed.path)
        profile = self.current_profile()
        if path in ("/api/hlas/token", "/api/hlas/tool"):
            return
'''
        once = deploy.patch_muj_profil_py(synthetic_live)
        twice = deploy.patch_muj_profil_py(once)
        self.assertEqual(once, twice)
        self.assertEqual(once.count("import polarita_vlna34_portal"), 1)
        self.assertEqual(once.count("polarita_vlna34_portal.handles_get(path)"), 1)
        self.assertEqual(once.count("polarita_vlna34_portal.handles_post(path)"), 1)
        self.assertEqual(once.count("polarita_vlna34_portal.render_kokpit_vlna34_cards"), 1)
        compile(once, "synthetic_polarita_muj_profil.py", "exec")

        # Ověření i na repo kopii polarita-muj-profil.py
        repo_once = deploy.patch_muj_profil_py(PROFIL_PATH.read_text(encoding="utf-8"))
        repo_twice = deploy.patch_muj_profil_py(repo_once)
        self.assertEqual(repo_once, repo_twice)
        compile(repo_once, str(PROFIL_PATH), "exec")

    def test_schema_sql_contains_all_required_tables(self) -> None:
        sql = SCHEMA_PATH.read_text(encoding="utf-8")
        self.assertIn("CREATE SCHEMA IF NOT EXISTS polarita_vlna34;", sql)
        for tbl in (
            "pwa_protokol",
            "van_sklad",
            "van_pohyb",
            "dilna_overeni",
            "pujcovna_rezervace",
            "svj_pozadavek",
            "jednoklik_token",
            "nabidka_vyber",
            "prijata_faktura_ocr",
            "spis_ctyri_osy",
            "bom_verze",
            "skoleni_waitlist",
        ):
            self.assertIn(f"CREATE TABLE IF NOT EXISTS polarita_vlna34.{tbl}", sql)


if __name__ == "__main__":
    unittest.main()
