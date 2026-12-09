#!/usr/bin/env python3
"""Jednotkové testy (unittest, čistý Python 3 stdlib) pro M-14 VAN WMS a příjem zboží na sklad.

Testované moduly:
  - nasazeni/produkce/polarita_van_wms.py
  - nasazeni/produkce/polarita_vlna34_portal.py
"""

from __future__ import annotations

from decimal import Decimal
import importlib.util
from pathlib import Path
import subprocess
import sys
import unittest
from unittest.mock import patch
from urllib.parse import urlencode

ROOT = Path(__file__).resolve().parents[1]
PROD_DIR = ROOT / "nasazeni" / "produkce"
VAN_WMS_PATH = PROD_DIR / "polarita_van_wms.py"
PORTAL_PATH = PROD_DIR / "polarita_vlna34_portal.py"


def _load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Nelze načíst modul z {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


van_wms = _load_module("polarita_van_wms_prijem_test", VAN_WMS_PATH)
portal = _load_module("polarita_vlna34_portal_prijem_test", PORTAL_PATH)

TEST_PROFILE = {
    "uid": "vaclav.sercl",
    "email": "vaclav.sercl@polarita.cz",
    "full_name": "Václav Šercl",
    "employee_id": "1001",
    "offices": ["11"],
    "groups": ["11-vedeni"],
    "is_executive": True,
    "is_partner": False,
}


class TestVanWmsReceiptDomain(unittest.TestCase):
    """Doménové testy příjmu zboží na sklad (`prijmi_zbozi` / `zapis_prijem`)."""

    def test_01_receive_existing_piece_and_cable_drum_items(self) -> None:
        svc = van_wms.build_demo_dod_service()

        # 1. Navýšení kusové položky
        res_piece = svc.prijmi_zbozi(
            van_code="VAN-01",
            sku="JIST-B16-1P",
            quantity="8",
            person_no=1002,
            supplier="K&V ELEKTRO a.s.",
            document_no="DL-2026-0412",
            note="Doplnění jističů před ranním výjezdem",
        )
        self.assertEqual(res_piece["status"], "APPLIED")
        self.assertEqual(res_piece["movement_type"], "PRIJEM")
        self.assertFalse(res_piece["created_new_item"])
        self.assertEqual(res_piece["receipt_ref"], "PRIJEM:DL-2026-0412")
        self.assertEqual(svc.get_stock_item("VAN-01", "JIST-B16-1P").quantity, Decimal("20"))
        self.assertEqual(res_piece["batch_cost_czk"], "1160.00")
        self.assertEqual(svc.movements[-1]["movement_type"], "PRIJEM")
        self.assertEqual(svc.audit_log[-1]["event_type"], "VAN_STOCK_RECEIPT")

        # 2. Navýšení kabelového bubnu (v metrech -> přepočet na mm)
        res_drum = van_wms.zapis_prijem(
            svc,
            van_code="VAN-01",
            sku="KAB-CYKY-3X15-BUBEN",
            quantity="50",
            person_no=1002,
            document_no="FA-2026-1001",
        )
        self.assertEqual(res_drum["received_mm"], 50000)
        drum = svc.get_stock_item("VAN-01", "KAB-CYKY-3X15-BUBEN")
        self.assertEqual(drum.remaining_mm, 150000)
        self.assertEqual(drum.quantity, Decimal("150.000"))

    def test_02_create_new_stock_item_on_main_warehouse_with_gs1(self) -> None:
        svc = van_wms.VanWmsService()
        res = van_wms.zapis_prijem(
            svc,
            van_code="SKLAD-HLAVNI",
            sku="cyky-j-3x2.5",
            name="Kabel CYKY-J 3x2,5 mm2",
            unit="m",
            quantity="100",
            unit_cost_czk="24.50",
            is_cable_drum=True,
            gs1_code="(01)08594001112223(10)LOT26-NEW",
            supplier="DEK Elektro s.r.o.",
            document_no="DL-2026-0999",
            note="  Nová   dodávka   do hlavního skladu  ",
            person_no=1001,
        )
        self.assertTrue(res["created_new_item"])
        self.assertEqual(res["van_code"], "SKLAD-HLAVNI")
        self.assertEqual(res["sku"], "CYKY-J-3X2.5")
        self.assertEqual(res["received_qty"], "100.000")
        self.assertEqual(res["received_mm"], 100000)
        self.assertEqual(res["batch_cost_czk"], "2450.00")

        item = svc.get_stock_item("SKLAD-HLAVNI", "CYKY-J-3X2.5")
        self.assertEqual(item.gtin, "08594001112223")
        self.assertEqual(item.lot, "LOT26-NEW")
        self.assertEqual(item.remaining_mm, 100000)
        self.assertEqual(res["movement"]["note"], "Nová dodávka do hlavního skladu")
        self.assertEqual(res["movement"]["supplier"], "DEK Elektro s.r.o.")

    def test_03_reject_non_positive_quantity_and_invalid_inputs(self) -> None:
        svc = van_wms.build_demo_dod_service()
        before_qty = svc.get_stock_item("VAN-01", "JIST-B16-1P").quantity

        for bad_qty in (0, -1, "-5.5", "0.000"):
            with self.subTest(bad_qty=bad_qty):
                with self.assertRaises(van_wms.VanWmsProblem) as ctx:
                    svc.prijmi_zbozi(
                        van_code="VAN-01",
                        sku="JIST-B16-1P",
                        quantity=bad_qty,
                        person_no=1002,
                    )
                self.assertEqual(ctx.exception.status, 400)
                self.assertEqual(ctx.exception.error_code, "NEPLATNE_MNOZSTVI")

        # Kabelový buben se zápornou nebo nulovou délkou
        for bad_mm in (0, -500):
            with self.subTest(bad_mm=bad_mm):
                with self.assertRaises(van_wms.VanWmsProblem) as ctx_mm:
                    svc.prijmi_zbozi(
                        van_code="VAN-01",
                        sku="KAB-CYKY-3X15-BUBEN",
                        length_mm=bad_mm,
                        person_no=1002,
                    )
                self.assertEqual(ctx_mm.exception.status, 400)
                self.assertEqual(ctx_mm.exception.error_code, "NEPLATNA_DELKA")

        # Neplatné SKU a chybějící název u nové položky
        for bad_sku in ("", "   ", "X", "BAD SKU; DROP TABLE"):
            with self.subTest(bad_sku=bad_sku):
                with self.assertRaises(van_wms.VanWmsProblem) as ctx_sku:
                    svc.prijmi_zbozi(van_code="VAN-01", sku=bad_sku, quantity=5, name="Test", person_no=1002)
                self.assertEqual(ctx_sku.exception.error_code, "NEPLATNE_SKU")

        with self.assertRaises(van_wms.VanWmsProblem) as ctx_name:
            svc.prijmi_zbozi(van_code="VAN-01", sku="NOVA-POLOZKA-01", quantity=5, name="   ", person_no=1002)
        self.assertEqual(ctx_name.exception.error_code, "CHYBI_NAZEV")

        # Záporná cena, neplatný sklad, NUL bajt
        with self.assertRaises(van_wms.VanWmsProblem) as ctx_cost:
            svc.prijmi_zbozi(van_code="VAN-01", sku="JIST-B16-1P", quantity=2, unit_cost_czk="-10.00", person_no=1002)
        self.assertEqual(ctx_cost.exception.error_code, "ZAPORNA_CENA")

        with self.assertRaises(van_wms.VanWmsProblem) as ctx_wh:
            svc.prijmi_zbozi(van_code="NEPLATNY", sku="JIST-B16-1P", quantity=2, person_no=1002)
        self.assertEqual(ctx_wh.exception.error_code, "NEPLATNY_SKLAD")

        with self.assertRaises(van_wms.VanWmsProblem) as ctx_nul:
            svc.prijmi_zbozi(van_code="VAN-01", sku="JIST-B16-1P", quantity=2, note="abc\x00def", person_no=1002)
        self.assertEqual(ctx_nul.exception.error_code, "NEPLATNY_VSTUP")

        # Sklad zůstal nedotčen
        self.assertEqual(svc.get_stock_item("VAN-01", "JIST-B16-1P").quantity, before_qty)
        self.assertEqual(len(svc.movements), 0)

    def test_04_idempotency_prevents_duplicate_receipt(self) -> None:
        svc = van_wms.build_demo_dod_service()
        r1 = svc.prijmi_zbozi(
            van_code="VAN-01",
            sku="JIST-B16-1P",
            quantity=10,
            person_no=1002,
            idempotency_key="prijem-idem-001",
        )
        r2 = svc.prijmi_zbozi(
            van_code="VAN-01",
            sku="JIST-B16-1P",
            quantity=10,
            person_no=1002,
            idempotency_key="prijem-idem-001",
        )
        self.assertFalse(r1["idempotent_replay"])
        self.assertTrue(r2["idempotent_replay"])
        self.assertEqual(r1["movement_id"], r2["movement_id"])
        self.assertEqual(svc.get_stock_item("VAN-01", "JIST-B16-1P").quantity, Decimal("22"))
        self.assertEqual(len(svc.movements), 1)


class TestVanWmsPortalReceiptRoutes(unittest.TestCase):
    """HTTP testy rout `/van-wms` a `GET/POST /van-wms/prijem` v `polarita_vlna34_portal.py`."""

    def setUp(self) -> None:
        self.backend = portal.InMemoryVlna34Backend()

    def test_05_get_van_wms_and_get_prijem_return_200_with_navigation_links(self) -> None:
        self.assertTrue(portal.handles_get("/van-wms"))
        self.assertTrue(portal.handles_get("/van-wms/prijem"))
        self.assertTrue(portal.handles_get("/muj-profil/van-wms/prijem"))
        self.assertTrue(portal.handles_post("/van-wms/prijem"))
        self.assertTrue(portal.handles_post("/muj-profil/van-wms/prijem"))

        st_main, ct_main, body_main = portal.dispatch_get(
            "/van-wms", {}, TEST_PROFILE, prefix="/muj-profil", db=self.backend
        )
        self.assertEqual(st_main, 200)
        self.assertIn("text/html", ct_main)
        html_main = body_main.decode("utf-8")
        self.assertIn('href="/muj-profil/van-wms/prijem"', html_main)
        self.assertIn("+ Příjem na sklad", html_main)

        st_rec, ct_rec, body_rec = portal.dispatch_get(
            "/van-wms/prijem", {}, TEST_PROFILE, prefix="/muj-profil", db=self.backend
        )
        self.assertEqual(st_rec, 200)
        self.assertIn("text/html", ct_rec)
        html_rec = body_rec.decode("utf-8")
        self.assertIn('action="/muj-profil/van-wms/prijem"', html_rec)
        self.assertIn('href="/muj-profil/van-wms"', html_rec)
        self.assertIn("Příjem zboží na sklad", html_rec)

    def test_06_post_prijem_existing_cable_drum_and_new_item_with_xss_escaping(self) -> None:
        # 1. Příjem 100 m na existující kabelový buben CYKY-J-3X25 (původně 50 m / 50000 mm)
        form_existing = urlencode({
            "van_code": "VAN-01",
            "sku": "CYKY-J-3X25",
            "qty": "100",
            "unit": "m",
            "supplier": "K&V ELEKTRO a.s.",
            "document_no": "DL-2026-0501",
            "note": "Dodávka kabelu CYKY-J 3x2.5",
            "idempotency_key": "portal-prijem-cyky-01",
        }).encode("utf-8")
        st1, ct1, body1 = portal.dispatch_post(
            "/van-wms/prijem",
            form_existing,
            "application/x-www-form-urlencoded",
            TEST_PROFILE,
            db=self.backend,
        )
        self.assertEqual(st1, 200)
        self.assertIn("text/html", ct1)
        html1 = body1.decode("utf-8")
        self.assertIn("CYKY-J-3X25", html1)
        self.assertIn("PRIJEM:DL-2026-0501", html1)

        drum = next(r for r in self.backend.list_van_stock("VAN-01") if r["sku"] == "CYKY-J-3X25")
        self.assertAlmostEqual(drum["qty"], 150.0)
        self.assertEqual(drum["remaining_mm"], 150000)

        moves = self.backend.list_van_movements(10)
        self.assertEqual(moves[0]["spis_id"], "PRIJEM:DL-2026-0501")
        self.assertEqual(moves[0]["sku"], "CYKY-J-3X25")
        self.assertEqual(moves[0]["length_mm"], 100000)
        self.assertIn("PRIJEM:1001", moves[0]["issued_by"])

        # Idempotentní opakování přes portál nesmí navýšit zásobu podruhé
        st_rep, _, body_rep = portal.dispatch_post(
            "/van-wms/prijem",
            form_existing,
            "application/x-www-form-urlencoded",
            TEST_PROFILE,
            db=self.backend,
        )
        self.assertEqual(st_rep, 200)
        self.assertIn("Idempotentní opakování", body_rep.decode("utf-8"))
        drum_after_rep = next(r for r in self.backend.list_van_stock("VAN-01") if r["sku"] == "CYKY-J-3X25")
        self.assertAlmostEqual(drum_after_rep["qty"], 150.0)

        # 2. Založení zcela nové položky na SKLAD-HLAVNI včetně XSS ochrany
        form_new = urlencode({
            "van_code": "SKLAD-HLAVNI",
            "sku": "WAGO-221-413",
            "name": 'Svorka WAGO 221-413 <script>alert("xss")</script>',
            "unit": "bal",
            "qty": "15",
            "unit_cost_czk": "289.00",
            "gtin": "4055143234658",
            "lot": "LOT-WAGO-26",
            "supplier": "Sonepar ČR",
            "document_no": "FA-2026-0777",
            "note": "Hlavní sklad",
        }).encode("utf-8")
        st2, _, body2 = portal.dispatch_post(
            "/van-wms/prijem",
            form_new,
            "application/x-www-form-urlencoded",
            TEST_PROFILE,
            db=self.backend,
        )
        self.assertEqual(st2, 200)
        html2 = body2.decode("utf-8")
        self.assertNotIn('<script>alert("xss")</script>', html2)
        self.assertIn("WAGO-221-413", html2)
        self.assertIn("SKLAD-HLAVNI", html2)

        new_rows = self.backend.list_van_stock("SKLAD-HLAVNI")
        self.assertEqual(len(new_rows), 1)
        self.assertEqual(new_rows[0]["sku"], "WAGO-221-413")
        self.assertAlmostEqual(new_rows[0]["qty"], 15.0)
        self.assertEqual(new_rows[0]["unit"], "bal")

    def test_07_post_prijem_rejects_zero_or_negative_qty_with_400(self) -> None:
        before_moves = len(self.backend.list_van_movements(50))
        for bad_qty in ("0", "-12"):
            with self.subTest(bad_qty=bad_qty):
                form_bad = urlencode({
                    "van_code": "VAN-01",
                    "sku": "JISTIC-B16-1P",
                    "qty": bad_qty,
                }).encode("utf-8")
                st, _, body = portal.dispatch_post(
                    "/van-wms/prijem",
                    form_bad,
                    "application/x-www-form-urlencoded",
                    TEST_PROFILE,
                    db=self.backend,
                )
                self.assertEqual(st, 400)
                self.assertIn("alert-err", body.decode("utf-8"))

        self.assertEqual(len(self.backend.list_van_movements(50)), before_moves)
        item = next(r for r in self.backend.list_van_stock("VAN-01") if r["sku"] == "JISTIC-B16-1P")
        self.assertAlmostEqual(item["qty"], 24.0)

    def test_08_pg_backend_apply_van_receipt_generates_atomic_upsert_sql(self) -> None:
        pg = portal.PgLhutnikBackend()
        fake_proc = subprocess.CompletedProcess(args=["incus"], returncode=0, stdout="", stderr="")
        with patch.object(portal.subprocess, "run", return_value=fake_proc) as run_mock:
            pg.apply_van_receipt(
                van_code="VAN-01",
                sku="CYKY-J-3X25",
                name="Kabel CYKY-J 3x2,5",
                unit="m",
                gtin="08594001112223",
                lot="LOT-2026-K01",
                unit_cost_czk=Decimal("24.50"),
                is_cable_drum=True,
                new_qty=Decimal("150.000"),
                new_remaining_mm=150000,
                received_qty=Decimal("100.000"),
                length_mm=100000,
                batch_cost_czk=Decimal("2450.00"),
                receipt_ref="PRIJEM:DL-2026-0501",
                received_by="PRIJEM:1001 | dodavatel=O'Reilly Elektro",
            )
        sql_sent = run_mock.call_args.kwargs["input"]
        self.assertIn("BEGIN;", sql_sent)
        self.assertIn("INSERT INTO polarita_vlna34.van_sklad", sql_sent)
        self.assertIn("ON CONFLICT (van_code, sku) DO UPDATE SET", sql_sent)
        self.assertIn("INSERT INTO polarita_vlna34.van_pohyb", sql_sent)
        self.assertIn("'PRIJEM:DL-2026-0501'", sql_sent)
        self.assertIn("O''Reilly Elektro", sql_sent)
        self.assertIn("COMMIT;", sql_sent)


if __name__ == "__main__":
    unittest.main(verbosity=2)
