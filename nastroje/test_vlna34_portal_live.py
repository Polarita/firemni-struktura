#!/usr/bin/env python3
"""Jednotkové testy (unittest, čistý Python 3 stdlib) pro živý router Vlny 3+4
(`polarita_vlna34_portal.py`), nasazovací skript (`nasad-vlna34-portal.py`)
a SQL schéma (`vlna34_schema.sql`).
"""

from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal
import hashlib
import html
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import importlib.util
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import threading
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

TECH_PROFILE = {
    "uid": "lukas.kral",
    "email": "lukas.kral@polarita.cz",
    "full_name": "Lukáš Král",
    "employee_id": "3403",
    "offices": ["14"],
    "groups": ["14-provoz"],
    "is_executive": False,
    "is_partner": False,
    "workshop_competent": True,
}

SUBSTANTIVE_APPROVER_PROFILE = {
    "uid": "ondrej.nemec",
    "email": "ondrej.nemec@polarita.cz",
    "full_name": "Ondřej Němec",
    "employee_id": "3701",
    "offices": ["15"],
    "groups": ["15-technika"],
    "is_executive": False,
    "is_partner": False,
}

SVJ_TENANT_A_PROFILE = {
    "uid": "svj-slunecni-user",
    "email": "vybor@slunecni14.example",
    "full_name": "Výbor SVJ Sluneční 14",
    "employee_id": "",
    "offices": [],
    "groups": ["svj-vybor"],
    "is_executive": False,
    "is_partner": True,
}

SVJ_TENANT_B_PROFILE = {
    "uid": "svj-lipova-user",
    "email": "spravce@lipova8.example",
    "full_name": "Správce SVJ Lipová 8",
    "employee_id": "",
    "offices": [],
    "groups": ["spravce-objektu"],
    "is_executive": False,
    "is_partner": True,
}


def _valid_workshop_form(**overrides: str) -> bytes:
    payload: dict[str, str] = {
        "spis_id": "POL-2026-00101",
        "switchboard_sn": "RH-2026-099",
        "instrument_code": "MER-E2A-001",
        "pe_resistance_ohm": "0.04",
        "insulation_resistance_mohm": "485.0",
        "label_photo_ref": "stitky/RH-2026-099-stitek-01.jpg",
        "label_photo_sha256": hashlib.sha256(b"real-switchboard-label-photo").hexdigest(),
    }
    for pt in portal.m14b.VERIFICATION_POINTS:
        payload[f"point_{pt['code']}"] = "VYHOVUJE"
    payload.update(overrides)
    return urlencode(payload).encode("utf-8")


class TestVlna34PortalGetRoutes(unittest.TestCase):
    """Ověření všech 11 modulových GET obrazovek a vedlejších GET rout."""

    def setUp(self) -> None:
        self.store = portal.InMemoryVlna34Backend()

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
                st, ct, body = portal.dispatch_get(route, {}, EXEC_PROFILE, prefix="/muj-profil", db=self.store)
                self.assertEqual(st, 200)
                self.assertIn("text/html", ct)
                text = body.decode("utf-8")
                self.assertIn("Polarita s.r.o.", text)
                self.assertIn("/muj-profil/", text)

    def test_n35_dilna_form_fields_have_matching_label_for_and_id(self) -> None:
        st, _ct, body = portal.dispatch_get("/dilna", {}, EXEC_PROFILE, db=self.store)
        self.assertEqual(st, 200)
        html_txt = body.decode("utf-8")
        labels_for = set(re.findall(r'<label\b[^>]*\bfor="([^"]+)"', html_txt))
        control_ids = re.findall(r'<(?:input|select|textarea)\b[^>]*\bid="([^"]+)"', html_txt)
        all_controls = re.findall(r'<(?:input|select|textarea)\b[^>]*>', html_txt)
        self.assertEqual(len(control_ids), len(all_controls), "Každý ovládací prvek v /dilna musí mít atribut id.")
        for cid in control_ids:
            self.assertIn(cid, labels_for, f"Chybí <label for=\"{cid}\"> na stránce /dilna.")

    def test_pwa_assets_and_api_vyjezdy(self) -> None:
        st_off, ct_off, b_off = portal.dispatch_get("/teren/offline", {}, EXEC_PROFILE, db=self.store)
        self.assertEqual(st_off, 200)
        self.assertIn("text/html", ct_off)
        self.assertIn("Offline", b_off.decode("utf-8"))

        st_man, ct_man, b_man = portal.dispatch_get("/teren/manifest.webmanifest", {}, EXEC_PROFILE, db=self.store)
        self.assertEqual(st_man, 200)
        self.assertIn("manifest+json", ct_man)
        manifest = json.loads(b_man.decode("utf-8"))
        self.assertIn("name", manifest)

        st_sw, ct_sw, b_sw = portal.dispatch_get("/teren/sw.js", {}, EXEC_PROFILE, db=self.store)
        self.assertEqual(st_sw, 200)
        self.assertIn("javascript", ct_sw)
        self.assertGreater(len(b_sw), 50)

        st_api, ct_api, b_api = portal.dispatch_get("/api/teren/vyjezdy", {}, EXEC_PROFILE, db=self.store)
        self.assertEqual(st_api, 200)
        self.assertIn("application/json", ct_api)
        payload = json.loads(b_api.decode("utf-8"))
        self.assertTrue(payload["ok"])
        self.assertGreaterEqual(len(payload["protocols"]), 2)

    def test_svj_acl_audit_18_of_18_pass(self) -> None:
        st, ct, body = portal.dispatch_get("/svj/acl-audit", {"format": ["json"]}, EXEC_PROFILE, db=self.store)
        self.assertEqual(st, 200)
        self.assertIn("application/json", ct)
        report = json.loads(body.decode("utf-8"))
        self.assertEqual(report["passed_checks"], 18)
        self.assertEqual(report["total_checks"], 18)

        st_h, ct_h, body_h = portal.dispatch_get("/svj/acl-audit", {}, EXEC_PROFILE, db=self.store)
        self.assertEqual(st_h, 200)
        self.assertIn("text/html", ct_h)
        self.assertIn("18 / 18", body_h.decode("utf-8"))

    def test_kokpit_vlna34_cards_contain_all_11_links(self) -> None:
        html_cards = portal.render_kokpit_vlna34_cards(prefix="/muj-profil")
        for route, title, _desc in portal.KOKPIT_VLNA34_CARDS:
            self.assertIn(f'href="/muj-profil{route}"', html_cards)
            self.assertIn(html.escape(title, quote=True), html_cards)


class TestVlna34PortalMutationsAndDownloads(unittest.TestCase):
    """Ověření POST mutací, P0/P1/P2 nálezů, souběhu a binárních výstupů PDF/XML/VTT."""

    def setUp(self) -> None:
        self.store = portal.InMemoryVlna34Backend()

    def test_n02_m13_teren_sync_persists_pdf_survives_restart_and_deduplicates(self) -> None:
        with tempfile.TemporaryDirectory(prefix="polarita_n02_store_") as storage_tmp, \
                tempfile.TemporaryDirectory(prefix="polarita_n02_paperless_") as plx_tmp:
            env = {
                "POLARITA_TERENNI_STORAGE_DIR": storage_tmp,
                "POLARITA_PAPERLESS_CONSUME_DIR": plx_tmp,
            }
            with patch.dict(os.environ, env, clear=False):
                form = urlencode({
                    "spis_id": "POL-2026-00413",
                    "idempotency_key": "idem-unit-test-m13-01",
                    "meter_code": "MER-E2A-001",
                    "technician_id": "3403",
                }).encode("utf-8")
                st1, ct1, b1 = portal.dispatch_post(
                    "/api/teren/sync", form, "application/x-www-form-urlencoded", EXEC_PROFILE, db=self.store
                )
                self.assertEqual(st1, 200)
                self.assertIn("application/json", ct1)
                res1 = json.loads(b1.decode("utf-8"))
                self.assertTrue(res1["ok"])
                self.assertTrue(res1["persisted"])
                self.assertEqual(res1["inserted"], 1)
                pdf_path = Path(res1["pdf_path"])
                self.assertTrue(pdf_path.is_file(), "Podepsané PDF musí zůstat uloženo po ukončení požadavku.")
                expected_sha = res1["protocol_sha256"]
                self.assertEqual(hashlib.sha256(pdf_path.read_bytes()).hexdigest(), expected_sha)
                # Kopie pro archiv Paperless musí existovat v consume adresáři se shodným SHA-256
                plx_pdfs = list(Path(plx_tmp).glob("*.pdf"))
                self.assertEqual(len(plx_pdfs), 1)
                self.assertEqual(hashlib.sha256(plx_pdfs[0].read_bytes()).hexdigest(), expected_sha)

                # Simulace restartu procesu: nová instance backendu s uloženým řádkem z DB
                persisted_row = self.store.get_pwa_protocol_by_idempotency("idem-unit-test-m13-01")
                self.assertIsNotNone(persisted_row)
                restarted_store = portal.InMemoryVlna34Backend()
                restarted_store.save_pwa_protocol(persisted_row)

                # Přihlášený uživatel si PDF otevře a server ověří jeho SHA-256
                proto_id = res1["protocol_id"]
                st_pdf, ct_pdf, pdf_bytes = portal.dispatch_get(
                    f"/terenni-pwa/protokol/{proto_id}/pdf", {}, TECH_PROFILE, db=restarted_store
                )
                self.assertEqual(st_pdf, 200)
                self.assertEqual(ct_pdf, "application/pdf")
                self.assertTrue(pdf_bytes.startswith(b"%PDF-1.4"))
                self.assertEqual(hashlib.sha256(pdf_bytes).hexdigest(), expected_sha)

                # Nepřihlášený přístup ke stažení PDF musí být zamítnut (403)
                st_anon, _, _ = portal.dispatch_get(
                    f"/terenni-pwa/protokol/{proto_id}/pdf",
                    {},
                    {"uid": "public", "email": "", "employee_id": ""},
                    db=restarted_store,
                )
                self.assertEqual(st_anon, 403)

                # Opakované odeslání stejného klíče idempotence nevytvoří duplikát ani nepřepíše PDF
                count_before = len(self.store.list_pwa_protocols())
                st2, _ct2, b2 = portal.dispatch_post(
                    "/api/teren/sync", form, "application/x-www-form-urlencoded", EXEC_PROFILE, db=self.store
                )
                self.assertEqual(st2, 200)
                res2 = json.loads(b2.decode("utf-8"))
                self.assertEqual(res2["inserted"], 0)
                self.assertTrue(res2["deduplicated"])
                self.assertEqual(len(self.store.list_pwa_protocols()), count_before)
                self.assertEqual(hashlib.sha256(pdf_path.read_bytes()).hexdigest(), expected_sha)

                # Poškození souboru na disku musí selhat kontrolou integrity (HTTP 500)
                pdf_path.write_bytes(b"%PDF-1.4 tampered")
                st_bad, _, b_bad = portal.dispatch_get(
                    f"/terenni-pwa/protokol/{proto_id}/pdf", {}, TECH_PROFILE, db=restarted_store
                )
                self.assertEqual(st_bad, 500)
                self.assertIn("PDF_INTEGRITA_SELHALA", b_bad.decode("utf-8"))

    def test_m14_van_wms_issue_piece_and_cable_drum_mm(self) -> None:
        form_drum = urlencode({
            "van_code": "VAN-01",
            "spis_id": "POL-2026-00101",
            "sku": "CYKY-J-3X25",
            "qty": "2.5",
            "length_mm": "2500",
        }).encode("utf-8")
        st, ct, body = portal.dispatch_post("/van-wms/vydat", form_drum, "application/x-www-form-urlencoded", EXEC_PROFILE, db=self.store)
        self.assertEqual(st, 200)
        self.assertIn("text/html", ct)
        self.assertIn("CYKY-J-3X25", body.decode("utf-8"))
        drum = next(r for r in self.store.list_van_stock("VAN-01") if r["sku"] == "CYKY-J-3X25")
        self.assertEqual(drum["remaining_mm"], 47500)
        self.assertAlmostEqual(drum["qty"], 47.5)

    def test_n12_van_wms_concurrent_issues_never_go_negative_and_match_ledger(self) -> None:
        # CHRANIC-40A-30MA má na začátku 6.0 ks -> dva souběžné výdeje po 4.0 ks: projde právě 1!
        initial = next(r for r in self.store.list_van_stock("VAN-01") if r["sku"] == "CHRANIC-40A-30MA")["qty"]
        self.assertAlmostEqual(initial, 6.0)
        barrier = threading.Barrier(2)
        statuses: list[int] = []
        lock = threading.Lock()

        def worker(idx: int) -> None:
            form = urlencode({
                "van_code": "VAN-01",
                "spis_id": f"POL-2026-0010{idx}",
                "sku": "CHRANIC-40A-30MA",
                "qty": "4",
                "length_mm": "0",
            }).encode("utf-8")
            barrier.wait()
            st, _ct, _body = portal.dispatch_post(
                "/van-wms/vydat", form, "application/x-www-form-urlencoded", TECH_PROFILE, db=self.store
            )
            with lock:
                statuses.append(st)

        t1 = threading.Thread(target=worker, args=(1,))
        t2 = threading.Thread(target=worker, args=(2,))
        t1.start()
        t2.start()
        t1.join()
        t2.join()

        self.assertEqual(sorted(statuses), [200, 422])
        final_qty = next(r for r in self.store.list_van_stock("VAN-01") if r["sku"] == "CHRANIC-40A-30MA")["qty"]
        issued_total = sum(
            m["qty"] for m in self.store.list_van_movements(50) if m["sku"] == "CHRANIC-40A-30MA"
        )
        self.assertAlmostEqual(final_qty, 2.0)
        self.assertAlmostEqual(initial - issued_total, final_qty)
        self.assertGreaterEqual(final_qty, 0.0)

        # Ověření atomického relativního SQL příkazu v PgLhutnikBackend
        pg = portal.PgLhutnikBackend()
        fake_proc = subprocess.CompletedProcess(
            args=["incus"],
            returncode=0,
            stdout='[{"qty":2.0,"remaining_mm":0,"issued_qty":4.0,"length_mm":0,"batch_cost_czk":3560.00,"movement_id":99}]',
            stderr="",
        )
        with patch.object(portal.subprocess, "run", return_value=fake_proc) as run_mock:
            pg.apply_van_issue(
                van_code="VAN-01",
                sku="CHRANIC-40A-30MA",
                spis_id="POL-2026-00101",
                issued_qty=Decimal("4"),
                length_mm=0,
                batch_cost_czk=Decimal("3560.00"),
                issued_by="3403",
                is_cable_drum=False,
            )
        sql_sent = run_mock.call_args.kwargs["input"]
        self.assertIn("qty = qty - 4", sql_sent)
        self.assertIn("qty >= 4", sql_sent)
        self.assertIn("RETURNING", sql_sent)
        self.assertIn("INSERT INTO polarita_vlna34.van_pohyb", sql_sent)

    def test_n01_dilna_requires_real_measurements_competence_calibration_and_blocks_signed_on_fail(self) -> None:
        # 1. Chybějící měření a body -> 422 (nesmí vzniknout PASSED/SIGNED bez měření!)
        bare_form = urlencode({
            "spis_id": "POL-2026-00101",
            "switchboard_sn": "RH-2026-EMPTY",
            "instrument_code": "MER-E2A-001",
        }).encode("utf-8")
        st_bare, _, b_bare = portal.dispatch_post(
            "/dilna/zkouska", bare_form, "application/x-www-form-urlencoded", EXEC_PROFILE, db=self.store
        )
        self.assertEqual(st_bare, 422)
        self.assertIn("CHYBI_HODNOTA_MERENI", b_bare.decode("utf-8"))
        self.assertFalse(any(v["switchboard_sn"] == "RH-2026-EMPTY" for v in self.store.list_dilna_verifications()))

        # 2. Vzorová fotografie stitky/demo-1.jpg musí být odmítnuta
        demo_photo = _valid_workshop_form(switchboard_sn="RH-2026-DEMO", label_photo_ref="stitky/demo-1.jpg")
        st_demo, _, b_demo = portal.dispatch_post(
            "/dilna/zkouska", demo_photo, "application/x-www-form-urlencoded", EXEC_PROFILE, db=self.store
        )
        self.assertEqual(st_demo, 422)
        self.assertIn("CHYBI_FOTO_STITKU", b_demo.decode("utf-8"))

        # 3. Nevyhovující naměřený odpor PE (> 0.10 Ohm) MUST block SIGNED i pro jednatele 1001!
        fail_pe = _valid_workshop_form(switchboard_sn="RH-2026-FAILPE", pe_resistance_ohm="0.25")
        st_fail, _, b_fail = portal.dispatch_post(
            "/dilna/zkouska", fail_pe, "application/x-www-form-urlencoded", EXEC_PROFILE, db=self.store
        )
        self.assertEqual(st_fail, 422)
        self.assertIn("BLOCKED", b_fail.decode("utf-8"))
        saved_fail = next(v for v in self.store.list_dilna_verifications() if v["switchboard_sn"] == "RH-2026-FAILPE")
        self.assertEqual(saved_fail["verdict"], "NEVYHOVUJE")
        self.assertEqual(saved_fail["declaration_status"], "BLOCKED")

        # 4. Nezpůsobilý technik musí být odmítnut (žádné pevné 1002!)
        unqualified = {**TECH_PROFILE, "workshop_competent": False}
        st_unq, _, b_unq = portal.dispatch_post(
            "/dilna/zkouska", _valid_workshop_form(switchboard_sn="RH-2026-UNQ"), "application/x-www-form-urlencoded", unqualified, db=self.store
        )
        self.assertEqual(st_unq, 422)
        self.assertIn("NEZPUSTILY_TECHNIK", b_unq.decode("utf-8"))

        # 5. Platné 9bodové ověření technikem 3403 -> PASSED/VYHOVUJE, stav DRAFT (nikoli SIGNED), reálné verifier_id=3403
        st_tech, _, body_tech = portal.dispatch_post(
            "/dilna/zkouska", _valid_workshop_form(switchboard_sn="RH-2026-TECH"), "application/x-www-form-urlencoded", TECH_PROFILE, db=self.store
        )
        self.assertEqual(st_tech, 200)
        self.assertIn("RH-2026-TECH", body_tech.decode("utf-8"))
        saved_tech = next(v for v in self.store.list_dilna_verifications() if v["switchboard_sn"] == "RH-2026-TECH")
        self.assertEqual(saved_tech["verifier_id"], "3403")
        self.assertEqual(saved_tech["declaration_status"], "DRAFT")

        # 6. Platné 9bodové ověření jednatelem 1001 -> SIGNED
        st_ok, _, body_ok = portal.dispatch_post(
            "/dilna/zkouska", _valid_workshop_form(switchboard_sn="RH-2026-099"), "application/x-www-form-urlencoded", EXEC_PROFILE, db=self.store
        )
        self.assertEqual(st_ok, 200)
        saved_exec = next(v for v in self.store.list_dilna_verifications() if v["switchboard_sn"] == "RH-2026-099")
        self.assertEqual(saved_exec["declaration_status"], "SIGNED")
        self.assertEqual(saved_exec["verifier_id"], "1001")

        # 7. Expirovaný přístroj MER-E2A-EXP musí vrátit 422 KALIBRACE_PROPADLA (dílna i půjčovna)
        bad_workshop = _valid_workshop_form(switchboard_sn="RH-2026-100", instrument_code="MER-E2A-EXP")
        st_bad_w, _, body_bad_w = portal.dispatch_post(
            "/dilna/zkouska", bad_workshop, "application/x-www-form-urlencoded", EXEC_PROFILE, db=self.store
        )
        self.assertEqual(st_bad_w, 422)
        self.assertIn("KALIBRACE_PROPADLA", body_bad_w.decode("utf-8"))

        bad_rental = urlencode({
            "asset_code": "MER-E2A-EXP",
            "tenant_name": "Elektro Partner",
        }).encode("utf-8")
        st_bad_r, _, body_bad_r = portal.dispatch_post(
            "/dilna/pujcovna", bad_rental, "application/x-www-form-urlencoded", EXEC_PROFILE, db=self.store
        )
        self.assertEqual(st_bad_r, 422)
        self.assertIn("KALIBRACE_PROPADLA", body_bad_r.decode("utf-8"))

        # 8. PgLhutnikBackend při výpadku registru měřidel NESMÍ podstrčit vzorové měřidlo!
        pg = portal.PgLhutnikBackend()
        with patch.object(pg, "query_json", side_effect=RuntimeError("DB nedostupná")):
            with self.assertRaises(RuntimeError):
                pg.get_meridlo("MER-E2A-001")
            with self.assertRaises(RuntimeError):
                pg.list_meridla()

    def test_n13_pujcovna_concurrent_overlap_rejected_and_adjacent_or_other_meter_allowed(self) -> None:
        today = date.today()
        # Přidáme druhé platné měřidlo pro test odlišného přístroje
        self.store.state["meridla"]["MER-E2A-002"] = {
            "evidencni_cislo": "MER-E2A-002",
            "nazev": "Fluke 1664 FC",
            "vyrobni_cislo": "FL1664-2026-002",
            "kalibrace_cislo": "KL-2026-0499",
            "kalibrace_platna_do": (today + timedelta(days=180)).isoformat(),
            "stav": "aktivni",
        }
        d_start = (today + timedelta(days=10)).isoformat()
        d_end = (today + timedelta(days=14)).isoformat()
        d_adj_end = (today + timedelta(days=17)).isoformat()

        barrier = threading.Barrier(2)
        statuses: list[int] = []
        lock = threading.Lock()

        def reserve_worker(tenant: str) -> None:
            form = urlencode({
                "asset_code": "MER-E2A-001",
                "tenant_name": tenant,
                "date_from": d_start,
                "date_to": d_end,
            }).encode("utf-8")
            barrier.wait()
            st, _ct, _body = portal.dispatch_post(
                "/dilna/pujcovna", form, "application/x-www-form-urlencoded", EXEC_PROFILE, db=self.store
            )
            with lock:
                statuses.append(st)

        t1 = threading.Thread(target=reserve_worker, args=("Elektro A s.r.o.",))
        t2 = threading.Thread(target=reserve_worker, args=("Elektro B s.r.o.",))
        t1.start()
        t2.start()
        t1.join()
        t2.join()
        self.assertEqual(sorted(statuses), [200, 409])

        # Sousední nepřekrývající se termín [d_end, d_adj_end) na tomtéž přístroji musí projít
        adj_form = urlencode({
            "asset_code": "MER-E2A-001",
            "tenant_name": "Elektro Soused s.r.o.",
            "date_from": d_end,
            "date_to": d_adj_end,
        }).encode("utf-8")
        st_adj, _, _ = portal.dispatch_post(
            "/dilna/pujcovna", adj_form, "application/x-www-form-urlencoded", EXEC_PROFILE, db=self.store
        )
        self.assertEqual(st_adj, 200)

        # Stejný termín na JINÉM přístroji MER-E2A-002 musí projít
        other_form = urlencode({
            "asset_code": "MER-E2A-002",
            "tenant_name": "Elektro Jiný Přístroj s.r.o.",
            "date_from": d_start,
            "date_to": d_end,
        }).encode("utf-8")
        st_other, _, _ = portal.dispatch_post(
            "/dilna/pujcovna", other_form, "application/x-www-form-urlencoded", EXEC_PROFILE, db=self.store
        )
        self.assertEqual(st_other, 200)

    def test_n07_svj_multi_tenant_acl_isolation_and_xss_escaping(self) -> None:
        # 1. Tenant A vidí POUZE BLD-SLUNECNI-14, NIKDY BLD-LIPOVA-8
        st_a, _, b_a = portal.dispatch_get("/svj", {}, SVJ_TENANT_A_PROFILE, db=self.store)
        self.assertEqual(st_a, 200)
        html_a = b_a.decode("utf-8")
        self.assertIn("BLD-SLUNECNI-14", html_a)
        self.assertNotIn("BLD-LIPOVA-8", html_a)
        self.assertNotIn("REQ-2026-002", html_a)

        # 2. Tenant A zkouší zobrazit objekt B přes query -> 403
        st_a_cross_get, _, _ = portal.dispatch_get(
            "/svj", {"building_id": ["BLD-LIPOVA-8"]}, SVJ_TENANT_A_PROFILE, db=self.store
        )
        self.assertEqual(st_a_cross_get, 403)

        # 3. Tenant A zkouší založit požadavek pro organizaci/objekt B -> 403 (0 nových řádků)
        before_cnt = len(self.store.list_svj_requests())
        cross_form = urlencode({
            "building_id": "BLD-LIPOVA-8",
            "org_id": "ORG-SVJ-LIPOVA",
            "title": "Neoprávněný cross-tenant požadavek",
            "description": "Útok z jiného SVJ",
        }).encode("utf-8")
        st_a_cross_post, _, _ = portal.dispatch_post(
            "/svj/pozadavek", cross_form, "application/x-www-form-urlencoded", SVJ_TENANT_A_PROFILE, db=self.store
        )
        self.assertEqual(st_a_cross_post, 403)
        self.assertEqual(len(self.store.list_svj_requests()), before_cnt)

        # 4. Tenant A smí založit požadavek pro svůj objekt (včetně ověření XSS escapování)
        xss_title = '<script>alert("xss-svj")</script>'
        own_form_a = urlencode({
            "building_id": "BLD-SLUNECNI-14",
            "org_id": "ORG-SVJ-SLUNECNI",
            "spis_id": "POL-2026-00101",
            "priority": "HIGH",
            "title": xss_title,
            "description": "Popis s <img src=x onerror=alert(1)>",
        }).encode("utf-8")
        st_own_a, _, body_own_a = portal.dispatch_post(
            "/svj/pozadavek", own_form_a, "application/x-www-form-urlencoded", SVJ_TENANT_A_PROFILE, db=self.store
        )
        self.assertEqual(st_own_a, 200)
        html_out = body_own_a.decode("utf-8")
        self.assertNotIn("<script>alert(", html_out)
        self.assertNotIn("<img src=x", html_out)
        self.assertIn("&lt;script&gt;alert(&quot;xss-svj&quot;)&lt;/script&gt;", html_out)

        # 5. Tenant B vidí POUZE BLD-LIPOVA-8 (nikoli nově vytvořený požadavek Tenanta A) a nemůže zapsat do A
        st_b, _, b_b = portal.dispatch_get("/svj", {}, SVJ_TENANT_B_PROFILE, db=self.store)
        self.assertEqual(st_b, 200)
        html_b = b_b.decode("utf-8")
        self.assertIn("BLD-LIPOVA-8", html_b)
        self.assertNotIn("BLD-SLUNECNI-14", html_b)
        self.assertNotIn("xss-svj", html_b)

        st_b_cross, _, _ = portal.dispatch_post(
            "/svj/pozadavek", own_form_a, "application/x-www-form-urlencoded", SVJ_TENANT_B_PROFILE, db=self.store
        )
        self.assertEqual(st_b_cross, 403)

    def test_n15_m16_jednoklik_get_read_only_and_post_idempotent_confirm_and_nabidka(self) -> None:
        tok = "tok-slunecni-2026-active-01"

        # 1. GET nikdy nemění stav (ochrana před e-mailovým skenerem / náhledem)
        for _ in range(3):
            st_get, _, b_get = portal.dispatch_get("/jednoklik/potvrdit", {"token": [tok]}, EXEC_PROFILE, db=self.store)
            self.assertEqual(st_get, 200)
            html_get = b_get.decode("utf-8")
            self.assertIn('<form method="post"', html_get)
            self.assertIn('name="confirm_csrf"', html_get)
            self.assertEqual(self.store.get_jednoklik_token(tok)["status"], "ACTIVE")

        m_csrf = re.search(r'name="confirm_csrf"\s+value="([^"]+)"', html_get)
        self.assertIsNotNone(m_csrf)
        csrf_val = m_csrf.group(1)

        # 2. POST bez platného CSRF tokenu musí selhat (403)
        st_nocsrf, _, _ = portal.dispatch_post(
            "/jednoklik/potvrdit",
            urlencode({"token": tok, "confirm_csrf": "bad"}).encode("utf-8"),
            "application/x-www-form-urlencoded",
            EXEC_PROFILE,
            db=self.store,
        )
        self.assertEqual(st_nocsrf, 403)
        self.assertEqual(self.store.get_jednoklik_token(tok)["status"], "ACTIVE")

        # 3. POST s platným CSRF potvrdí termín
        post_body = urlencode({"token": tok, "confirm_csrf": csrf_val}).encode("utf-8")
        st_p1, _, b_p1 = portal.dispatch_post(
            "/jednoklik/potvrdit", post_body, "application/x-www-form-urlencoded", EXEC_PROFILE, db=self.store
        )
        self.assertEqual(st_p1, 200)
        self.assertIn("potvrzen", b_p1.decode("utf-8").lower())
        used_rec1 = self.store.get_jednoklik_token(tok)
        self.assertEqual(used_rec1["status"], "USED")
        orig_sha = used_rec1["evidence_sha256"]
        orig_used_at = used_rec1["used_at"]
        self.assertTrue(orig_sha)

        # 4. Opakovaný POST je idempotentní (HTTP 200, zachová původní důkazní SHA-256 i used_at)
        st_p2, _, b_p2 = portal.dispatch_post(
            "/jednoklik/potvrdit", post_body, "application/x-www-form-urlencoded", EXEC_PROFILE, db=self.store
        )
        self.assertEqual(st_p2, 200)
        self.assertIn(orig_sha, b_p2.decode("utf-8"))
        used_rec2 = self.store.get_jednoklik_token(tok)
        self.assertEqual(used_rec2["evidence_sha256"], orig_sha)
        self.assertEqual(used_rec2["used_at"], orig_used_at)

        # 5. Neznámý token vrací 410 Gone
        st_unk, _, _ = portal.dispatch_get("/jednoklik/potvrdit", {"token": ["neexistuje-tok"]}, EXEC_PROFILE, db=self.store)
        self.assertEqual(st_unk, 410)

        # Vytvoření nového tokenu + výběr S3 nabídky
        f_tok = urlencode({"spis_id": "POL-2026-00103", "building_id": "BLD-KVETNOVA-4", "scheduled_term": "2026-12-23 08:00"}).encode("utf-8")
        st_cr, _, _ = portal.dispatch_post("/jednoklik/vytvorit", f_tok, "application/x-www-form-urlencoded", EXEC_PROFILE, db=self.store)
        self.assertEqual(st_cr, 200)

        f_nab = urlencode({
            "spis_id": "POL-2026-00103",
            "client_name": "Bytový dům Květnová 4",
            "variant_code": "ELEKTRO_SPRAVA_MRR",
            "contact_name": "Pavel Svoboda",
            "contact_email": "svoboda@kvetnova4.example",
        }).encode("utf-8")
        st_nab, _, b_nab = portal.dispatch_post("/jednoklik/nabidka", f_nab, "application/x-www-form-urlencoded", EXEC_PROFILE, db=self.store)
        self.assertEqual(st_nab, 200)
        self.assertIn("ELEKTRO_SPRAVA_MRR", b_nab.decode("utf-8"))

    def test_n03_n04_n05_ocr_four_eyes_strict_xml_export_and_404_on_unknown(self) -> None:
        # N04: Jednoklikové kombinované schválení musí selhat (400)
        bad_single = urlencode({"invoice_id": "FAC-2026-001", "action": "approve"}).encode("utf-8")
        st_single, _, _ = portal.dispatch_post(
            "/ocr-faktur/schvalit", bad_single, "application/x-www-form-urlencoded", EXEC_PROFILE, db=self.store
        )
        self.assertEqual(st_single, 400)

        # N04: Likvidita před věcným schválením musí selhat (422)
        liq_early = urlencode({"invoice_id": "FAC-2026-001", "action": "liquidity_release"}).encode("utf-8")
        st_early, _, b_early = portal.dispatch_post(
            "/ocr-faktur/likvidita", liq_early, "application/x-www-form-urlencoded", EXEC_PROFILE, db=self.store
        )
        self.assertEqual(st_early, 422)
        self.assertIn("CHYBI_VECNE_SCHVALENI", b_early.decode("utf-8"))

        # N04: Krok 1 (věcné schválení osobou 3701) ponechá likviditu nevyřízenou!
        sub_form = urlencode({"invoice_id": "FAC-2026-001", "action": "substantive_approve"}).encode("utf-8")
        st_sub, _, _ = portal.dispatch_post(
            "/ocr-faktur/vecne-schvaleni", sub_form, "application/x-www-form-urlencoded", SUBSTANTIVE_APPROVER_PROFILE, db=self.store
        )
        self.assertEqual(st_sub, 200)
        inv_mid = self.store.get_ocr_invoice("FAC-2026-001")
        self.assertEqual(inv_mid["substantive_status"], "schvalit_k_uhrade")
        self.assertEqual(inv_mid["substantive_actor"], "3701")
        self.assertTrue(inv_mid["substantive_at"])
        self.assertTrue(inv_mid["substantive_decisions_ref"])
        self.assertEqual(inv_mid["liquidity_status"], "ceka_na_schvaleni")
        self.assertEqual(inv_mid["liquidity_actor"], "")

        # N04: Role 3701 nesmí uvolnit likviditu (403)
        st_unauth_liq, _, _ = portal.dispatch_post(
            "/ocr-faktur/likvidita", liq_early, "application/x-www-form-urlencoded", SUBSTANTIVE_APPROVER_PROFILE, db=self.store
        )
        self.assertEqual(st_unauth_liq, 403)

        # N04: Krok 2 (uvolnění likvidity odlišnou osobou 1001) dokončí 4-eyes
        st_liq, _, _ = portal.dispatch_post(
            "/ocr-faktur/likvidita", liq_early, "application/x-www-form-urlencoded", EXEC_PROFILE, db=self.store
        )
        self.assertEqual(st_liq, 200)
        inv_done = self.store.get_ocr_invoice("FAC-2026-001")
        self.assertEqual(inv_done["liquidity_status"], "uvolnit_k_uhrade")
        self.assertEqual(inv_done["liquidity_actor"], "1001")
        self.assertTrue(inv_done["liquidity_at"])
        self.assertTrue(inv_done["liquidity_decisions_ref"])
        self.assertNotEqual(inv_done["substantive_decisions_ref"], inv_done["liquidity_decisions_ref"])
        self.assertTrue(inv_done["uol_xml_sha256"])
        # Obě rozhodnutí jsou samostatně dohledatelná v tabulce ocr_rozhodnuti
        decisions = self.store.list_ocr_decisions("FAC-2026-001")
        self.assertEqual(len(decisions), 2)
        self.assertEqual({d["actor_id"] for d in decisions}, {"3701", "1001"})

        # N04: Stejná osoba (1001) nemůže sama provést oba kroky na nové faktuře (403 PORUSENI_CTYR_OCI)
        self.store.state["prijata_faktura_ocr"].append({
            **self.store.get_ocr_invoice("FAC-2026-001"),
            "invoice_id": "FAC-2026-SELF",
            "substantive_status": "ceka_na_schvaleni",
            "liquidity_status": "ceka_na_schvaleni",
            "substantive_actor": "",
            "liquidity_actor": "",
            "uol_xml_sha256": "",
        })
        st_s1, _, _ = portal.dispatch_post(
            "/ocr-faktur/vecne-schvaleni",
            urlencode({"invoice_id": "FAC-2026-SELF", "action": "substantive_approve"}).encode("utf-8"),
            "application/x-www-form-urlencoded",
            EXEC_PROFILE,
            db=self.store,
        )
        self.assertEqual(st_s1, 200)
        st_s2, _, b_s2 = portal.dispatch_post(
            "/ocr-faktur/likvidita",
            urlencode({"invoice_id": "FAC-2026-SELF", "action": "liquidity_release"}).encode("utf-8"),
            "application/x-www-form-urlencoded",
            EXEC_PROFILE,
            db=self.store,
        )
        self.assertEqual(st_s2, 403)
        self.assertIn("PORUSENI_CTYR_OCI", b_s2.decode("utf-8"))

        # N05: Neznámé nebo chybějící ID vrátí 404 BEZ XML
        st_404, ct_404, b_404 = portal.dispatch_get(
            "/ocr-faktur/xml", {"invoice_id": ["FAC-NEEXISTUJE-999"]}, EXEC_PROFILE, db=self.store
        )
        self.assertEqual(st_404, 404)
        self.assertNotIn("xml", ct_404)
        self.assertNotIn("<Invoice", b_404.decode("utf-8"))

        st_empty, _, b_empty = portal.dispatch_get("/ocr-faktur/xml", {}, EXEC_PROFILE, db=self.store)
        self.assertEqual(st_empty, 404)
        self.assertNotIn("<Invoice", b_empty.decode("utf-8"))

        # N03: Nový dodavatel, cizí účet (IBAN), DVA různé řádky se sazbami 21% a 12% DPH a cizí měna EUR
        self.store.state["prijata_faktura_ocr"].append({
            "invoice_id": "FAC-2026-EUR2VAT",
            "dodavatel_ico": "00000019",
            "dodavatel_nazev": "Alpine Switchgear GmbH",
            "cislo_faktury": "EU-2026-8801",
            "odberatel_ico": "14180324",
            "odberatel_dic": "CZ14180324",
            "odberatel_psc": "12000",
            "celkem_bez_dph": 1500.00,
            "celkem_s_dph": 1770.00,
            "adis_status": "OK",
            "substantive_status": "schvalit_k_uhrade",
            "liquidity_status": "uvolnit_k_uhrade",
            "uol_xml_sha256": "",
            "decisions_ref": "",
            "payload_json": {
                "supplier_name": "Alpine Switchgear GmbH",
                "supplier_ico": "00000019",
                "supplier_dic": "CZ00000019",
                "supplier_bank_account": "DE89370400440532013000",
                "supplier_iban": "DE89370400440532013000",
                "variable_symbol": "20268801",
                "invoice_number": "EU-2026-8801",
                "issue_date": "2026-12-04",
                "due_date": "2027-01-03",
                "tax_date": "2026-12-04",
                "currency": "EUR",
                "total_without_vat": "1500.00",
                "total_vat": "270.00",
                "total_with_vat": "1770.00",
                "lines": [
                    {
                        "description": "Průmyslový odpínač 250A",
                        "quantity": "1",
                        "unit": "ks",
                        "unit_price": "1000.00",
                        "vat_rate": "21",
                        "total_without_vat": "1000.00",
                        "vat_amount": "210.00",
                        "total_with_vat": "1210.00",
                    },
                    {
                        "description": "Technická dokumentace a překlad",
                        "quantity": "1",
                        "unit": "ks",
                        "unit_price": "500.00",
                        "vat_rate": "12",
                        "total_without_vat": "500.00",
                        "vat_amount": "60.00",
                        "total_with_vat": "560.00",
                    },
                ],
            },
        })
        st_eur, ct_eur, b_eur = portal.dispatch_get(
            "/ocr-faktur/xml", {"invoice_id": ["FAC-2026-EUR2VAT"]}, EXEC_PROFILE, db=self.store
        )
        self.assertEqual(st_eur, 200)
        self.assertIn("application/xml", ct_eur)
        xml_txt = b_eur.decode("utf-8")
        root = ET.fromstring(xml_txt)
        ns = {"i": portal.m19.ISDOC_NAMESPACE}
        self.assertEqual(root.findtext("i:LocalCurrencyCode", namespaces=ns), "EUR")
        self.assertEqual(root.findtext("i:IssueDate", namespaces=ns), "2026-12-04")
        self.assertEqual(root.findtext(".//i:PaymentDueDate", namespaces=ns), "2027-01-03")
        self.assertEqual(root.findtext(".//i:Details/i:ID", namespaces=ns), "DE89370400440532013000")
        self.assertEqual(root.findtext(".//i:VariableSymbol", namespaces=ns), "20268801")
        line_els = root.findall(".//i:InvoiceLine", namespaces=ns)
        self.assertEqual(len(line_els), 2)
        tax_rates = sorted(el.text for el in root.findall(".//i:TaxTotal/i:TaxSubTotal/i:TaxCategory/i:Percent", namespaces=ns))
        self.assertEqual(tax_rates, ["12", "21"])

        # N03: Faktura s chybějícími údaji v payload_json musí vrátit 422 bez vymyšleného XML
        self.store.state["prijata_faktura_ocr"].append({
            "invoice_id": "FAC-2026-INCOMPLETE",
            "dodavatel_ico": "25678914",
            "dodavatel_nazev": "Neúplný Dodavatel s.r.o.",
            "cislo_faktury": "FA-INC-01",
            "odberatel_ico": "14180324",
            "odberatel_dic": "CZ14180324",
            "odberatel_psc": "12000",
            "celkem_bez_dph": 1000.00,
            "celkem_s_dph": 1210.00,
            "adis_status": "OK",
            "substantive_status": "ceka_na_schvaleni",
            "liquidity_status": "ceka_na_schvaleni",
            "uol_xml_sha256": "",
            "decisions_ref": "",
            "payload_json": {},
        })
        st_inc, _, b_inc = portal.dispatch_get(
            "/ocr-faktur/xml", {"invoice_id": ["FAC-2026-INCOMPLETE"]}, EXEC_PROFILE, db=self.store
        )
        self.assertEqual(st_inc, 422)
        self.assertNotIn("<Invoice", b_inc.decode("utf-8"))
        self.assertIn("NEUPLNA_DATA_FAKTURY", b_inc.decode("utf-8"))

    def test_n06_m20_cashflow_no_demo_fallback_and_reflects_live_balance_and_due_dates(self) -> None:
        # 1. Bez ověřeného účetního zůstatku musí zobrazit "Výhled nedostupný — chybí účetní zůstatek" (žádných 320 000 Kč!)
        st_unavail, _, b_unavail = portal.dispatch_get("/cashflow", {}, EXEC_PROFILE, db=self.store)
        self.assertEqual(st_unavail, 200)
        html_unavail = b_unavail.decode("utf-8")
        self.assertIn("Výhled nedostupný — chybí účetní zůstatek", html_unavail)
        self.assertNotIn("<svg", html_unavail)
        self.assertNotIn("Počáteční hotovost", html_unavail)
        cf_card = html_unavail.split("13týdenní predikce cash-flow")[1].split("4-osé sledování spisů")[0]
        self.assertNotIn("320000", cf_card)
        self.assertIn("NEVYFAKTUROVÁNO!", html_unavail)

        # 2. Se skutečným účetním zůstatkem a splatností faktury se změna projeví přesně ve správném týdnu
        self.store.set_accounting_balance(
            balance_czk=Decimal("500000.00"),
            min_reserve_czk=Decimal("200000.00"),
            source_name="fio_ucto",
            as_of="2026-12-14T08:00:00+00:00",
            verified=True,
        )
        self.store.save_issued_invoice({
            "invoice_id": "FV-LIVE-001",
            "spis_id": "POL-2026-00101",
            "client_name": "SVJ Sluneční 14",
            "due_date": "2026-12-23",  # T+2 (2026-12-21..2026-12-27)
            "amount_czk": "120000.00",
            "paid_czk": "0.00",
            "status": "vystavena",
        })
        st_live, _, b_live = portal.dispatch_get("/cashflow", {}, EXEC_PROFILE, db=self.store)
        self.assertEqual(st_live, 200)
        html_live = b_live.decode("utf-8")
        self.assertIn("<svg", html_live)
        self.assertIn("500000.00 Kč", html_live)
        self.assertIn("2026-12-14T08:00:00+00:00", html_live)
        pred1 = portal._build_live_cashflow_prediction(self.store)["prediction"]
        base1 = pred1.scenarios["zakladni"].weeks
        self.assertEqual(base1[1].inflow_invoices_czk, Decimal("120000.00"))
        self.assertEqual(base1[3].inflow_invoices_czk, Decimal("0.00"))

        # Posun splatnosti z T+2 do T+4 a navýšení zůstatku se okamžitě projeví
        self.store.set_accounting_balance(
            balance_czk=Decimal("650000.00"),
            min_reserve_czk=Decimal("200000.00"),
            source_name="fio_ucto",
            as_of="2026-12-14T09:00:00+00:00",
            verified=True,
        )
        self.store.save_issued_invoice({
            "invoice_id": "FV-LIVE-001",
            "spis_id": "POL-2026-00101",
            "client_name": "SVJ Sluneční 14",
            "due_date": "2027-01-06",  # T+4
            "amount_czk": "120000.00",
            "paid_czk": "0.00",
            "status": "vystavena",
        })
        pred2 = portal._build_live_cashflow_prediction(self.store)["prediction"]
        base2 = pred2.scenarios["zakladni"].weeks
        self.assertEqual(pred2.opening_balance_czk, Decimal("650000.00"))
        self.assertEqual(base2[1].inflow_invoices_czk, Decimal("0.00"))
        self.assertEqual(base2[3].inflow_invoices_czk, Decimal("120000.00"))

        # Aktualizace osy spisu funguje beze změny
        form = urlencode({
            "spis_id": "POL-2026-00101",
            "axis": "fakturacni",
            "new_state": "vyfakturovano",
            "billed_amount_czk": "148500.00",
        }).encode("utf-8")
        st_post, _, b_post = portal.dispatch_post("/cashflow/osa", form, "application/x-www-form-urlencoded", EXEC_PROFILE, db=self.store)
        self.assertEqual(st_post, 200)
        self.assertIn("vyfakturovano", b_post.decode("utf-8"))

    def test_m21_bom_revision_and_ce_passport_pdf(self) -> None:
        form = urlencode({
            "bom_id": "BOM-2026-021",
            "sku": "JISTIC-B16-1P",
            "qty": "16",
            "change_reason": "Navýšení počtu jističů v3",
        }).encode("utf-8")
        st, _, body = portal.dispatch_post("/bom/revize", form, "application/x-www-form-urlencoded", EXEC_PROFILE, db=self.store)
        self.assertEqual(st, 200)
        self.assertIn("v3", body.decode("utf-8"))
        self.assertEqual(len(self.store.list_bom_versions("BOM-2026-021")), 3)

        st_pdf, ct_pdf, b_pdf = portal.dispatch_get("/bom/pas-ce.pdf", {"bom_id": ["BOM-2026-021"]}, EXEC_PROFILE, db=self.store)
        self.assertEqual(st_pdf, 200)
        self.assertEqual(ct_pdf, "application/pdf")
        self.assertTrue(b_pdf.startswith(b"%PDF-1.4"))

    def test_n14_m22_skoleni_waitlist_idempotent_confirmed_and_concurrent_last_seat(self) -> None:
        # 1. Opakovaná přihláška již CONFIRMED účastníka na plném termínu (2/2) ho NESMÍ přesunout do WAITLISTED!
        re_enr = urlencode({
            "term_code": "TERM-2026-01",
            "action": "enroll",
            "participant_name": "Karel Novák",
            "participant_email": "karel.novak@partner.example",
        }).encode("utf-8")
        st_re, _, b_re = portal.dispatch_post("/skoleni/waitlist", re_enr, "application/x-www-form-urlencoded", EXEC_PROFILE, db=self.store)
        self.assertEqual(st_re, 200)
        karel = next(r for r in self.store.list_waitlist("TERM-2026-01") if r["participant_email"] == "karel.novak@partner.example")
        self.assertEqual(karel["status"], "CONFIRMED")

        # 2. Nový uchazeč na plném termínu jde do WAITLISTED
        f_enr = urlencode({
            "term_code": "TERM-2026-01",
            "action": "enroll",
            "participant_name": "Ondřej Nový",
            "participant_email": "ondrej.novy@partner.example",
        }).encode("utf-8")
        st1, _, b1 = portal.dispatch_post("/skoleni/waitlist", f_enr, "application/x-www-form-urlencoded", EXEC_PROFILE, db=self.store)
        self.assertEqual(st1, 200)
        self.assertIn("WAITLISTED", b1.decode("utf-8"))

        # 3. Odhlášení jednoho CONFIRMED účastníka povýší první WAITLISTED osobu (jana.svobodova)
        f_can = urlencode({
            "term_code": "TERM-2026-01",
            "action": "cancel",
            "participant_email": "karel.novak@partner.example",
        }).encode("utf-8")
        st2, _, b2 = portal.dispatch_post("/skoleni/waitlist", f_can, "application/x-www-form-urlencoded", EXEC_PROFILE, db=self.store)
        self.assertEqual(st2, 200)
        self.assertIn("FIFO povýšení: jana.svobodova@partner.example", b2.decode("utf-8"))

        # 4. Souběžný boj 2 nových uchazečů o poslední 1 volné místo -> právě 1 CONFIRMED, 1 WAITLISTED!
        self.store.state["skoleni_waitlist"].append({
            "id": 99,
            "term_code": "TERM-RACE-01",
            "course_name": "Testovací souběžný kurz",
            "capacity": 2,
            "participant_email": "prvni@partner.example",
            "participant_name": "První Potvrzený",
            "status": "CONFIRMED",
            "created_at": "2026-12-08T08:00:00+00:00",
        })
        barrier = threading.Barrier(2)

        def enroll_worker(email: str, name: str) -> None:
            body = urlencode({
                "term_code": "TERM-RACE-01",
                "action": "enroll",
                "participant_name": name,
                "participant_email": email,
            }).encode("utf-8")
            barrier.wait()
            st, _, _ = portal.dispatch_post(
                "/skoleni/waitlist", body, "application/x-www-form-urlencoded", EXEC_PROFILE, db=self.store
            )
            self.assertEqual(st, 200)

        t1 = threading.Thread(target=enroll_worker, args=("uchazec1@partner.example", "Uchazeč 1"))
        t2 = threading.Thread(target=enroll_worker, args=("uchazec2@partner.example", "Uchazeč 2"))
        t1.start()
        t2.start()
        t1.join()
        t2.join()

        race_rows = [
            r for r in self.store.list_waitlist("TERM-RACE-01")
            if r["participant_email"] in {"uchazec1@partner.example", "uchazec2@partner.example"}
        ]
        self.assertEqual(sorted(r["status"] for r in race_rows), ["CONFIRMED", "WAITLISTED"])

        st_vtt, ct_vtt, b_vtt = portal.dispatch_get("/skoleni/titulky.vtt", {}, EXEC_PROFILE, db=self.store)
        self.assertEqual(st_vtt, 200)
        self.assertIn("text/vtt", ct_vtt)
        self.assertTrue(b_vtt.decode("utf-8").startswith("WEBVTT"))

    def test_m23_prirucka_manual_pdf_v14(self) -> None:
        st, ct, b_pdf = portal.dispatch_get("/prirucka/manual.pdf", {}, EXEC_PROFILE, db=self.store)
        self.assertEqual(st, 200)
        self.assertEqual(ct, "application/pdf")
        self.assertTrue(b_pdf.startswith(b"%PDF-1.4"))


class TestSecuritySqlAndDeploy(unittest.TestCase):
    """Ověření SQL escapování, PgLhutnikBackend příkazu a N28 čisté instalace + healthchecku."""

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

    def test_n28_clean_install_imports_all_modules_including_info_posta_and_strict_health(self) -> None:
        self.assertIn("polarita_info_posta.py", deploy.VLNA34_MODULES)
        with tempfile.TemporaryDirectory(prefix="polarita_n28_clean_") as clean_dir:
            target = Path(clean_dir)
            copied = deploy.sync_portal_modules(target)
            self.assertEqual(len(copied), len(deploy.VLNA34_MODULES))
            report = deploy.verify_portal_imports(target)
            self.assertTrue(report["ok"])
            self.assertEqual(report["imported_modules"], len(deploy.VLNA34_MODULES))
            self.assertGreaterEqual(report["get_routes"], 20)

        # Healthcheck musí odmítnout službu, kde router není načtený
        class _BrokenHandler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: object) -> None:
                return

            def do_GET(self) -> None:
                body = json.dumps({"ok": True, "service": "polarita-muj-profil", "vlna34_portal_loaded": False}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        srv_bad = ThreadingHTTPServer(("127.0.0.1", 0), _BrokenHandler)
        t_bad = threading.Thread(target=srv_bad.serve_forever, daemon=True)
        t_bad.start()
        try:
            with patch("time.sleep", return_value=None):
                with self.assertRaises(RuntimeError):
                    deploy.verify_health(f"http://127.0.0.1:{srv_bad.server_port}/health")
        finally:
            srv_bad.shutdown()
            srv_bad.server_close()

        # Healthcheck projde proti zdravému serveru s načteným routerem a dostupnými routami
        class _HealthyHandler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: object) -> None:
                return

            def do_GET(self) -> None:
                if self.path == "/health":
                    body = json.dumps({
                        "ok": True,
                        "service": "polarita-muj-profil",
                        "vlna34_portal_loaded": True,
                        "vlna34_routes_count": 25,
                    }).encode()
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                elif self.path == "/teren/manifest.webmanifest":
                    body = json.dumps({"name": "Polarita Terén PWA"}).encode()
                    self.send_response(200)
                    self.send_header("Content-Type", "application/manifest+json")
                elif self.path == "/teren/offline":
                    body = b"<html><body>Offline</body></html>"
                    self.send_response(200)
                    self.send_header("Content-Type", "text/html")
                elif self.path in ("/dilna", "/posta", "/ocr-faktur"):
                    body = b"<html><body>Auth required</body></html>"
                    self.send_response(403)
                    self.send_header("Content-Type", "text/html")
                else:
                    body = b"Not found"
                    self.send_response(404)
                    self.send_header("Content-Type", "text/plain")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        srv_ok = ThreadingHTTPServer(("127.0.0.1", 0), _HealthyHandler)
        t_ok = threading.Thread(target=srv_ok.serve_forever, daemon=True)
        t_ok.start()
        try:
            health_txt = deploy.verify_health(f"http://127.0.0.1:{srv_ok.server_port}/health")
            self.assertIn('"vlna34_portal_loaded": true', health_txt)
        finally:
            srv_ok.shutdown()
            srv_ok.server_close()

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

        # Ověření i na repo kopii polarita-muj-profil.py (odstraní tichý except ImportError)
        repo_once = deploy.patch_muj_profil_py(PROFIL_PATH.read_text(encoding="utf-8"))
        repo_twice = deploy.patch_muj_profil_py(repo_once)
        self.assertEqual(repo_once, repo_twice)
        self.assertNotIn("polarita_vlna34_portal = None", repo_once)
        compile(repo_once, str(PROFIL_PATH), "exec")

    def test_schema_sql_contains_all_required_tables_and_constraints(self) -> None:
        sql = SCHEMA_PATH.read_text(encoding="utf-8")
        self.assertIn("CREATE SCHEMA IF NOT EXISTS polarita_vlna34;", sql)
        for tbl in (
            "pwa_protokol",
            "van_sklad",
            "van_pohyb",
            "dilna_overeni",
            "pujcovna_rezervace",
            "svj_opravneni",
            "svj_pozadavek",
            "jednoklik_token",
            "nabidka_vyber",
            "prijata_faktura_ocr",
            "ocr_rozhodnuti",
            "ucetni_zustatek",
            "vydana_faktura",
            "spis_ctyri_osy",
            "bom_verze",
            "skoleni_waitlist",
        ):
            self.assertIn(f"CREATE TABLE IF NOT EXISTS polarita_vlna34.{tbl}", sql)
        self.assertIn("payload_json", sql)
        self.assertIn("EXCLUDE USING gist", sql)


if __name__ == "__main__":
    unittest.main()
