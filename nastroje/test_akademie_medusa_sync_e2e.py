#!/usr/bin/env python3
"""Jednotkové a integrační testy pro N11 (synchronizace cen Akademie -> Medusa) a N34 (e-shop E2E).

Čistý Python 3 (pouze standardní knihovna):
- testuje `nasazeni/produkce/akademie-medusa-produkty.py` proti izolovanému HTTP mocku
  MedusaJS v2 Admin API (detekce rozdílu cen varianty, in-place update ceny v Kč,
  zachování ostatních měn, idempotentní druhý průchod, `--dry-run` bez mutací),
- testuje `nasazeni/test/medusa/prohlizec_obchodu.py` proti reálnému katalogu
  `nasazeni/produkce/akademie-kurzy-data.json`, šabloně `obchod.astro` a `nakup.js` (N09).
"""

from __future__ import annotations

import argparse
import ast
import copy
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import importlib.util
import json
from pathlib import Path
import re
import sys
import tempfile
import threading
import unittest
from typing import Any
from urllib.parse import parse_qs, urlparse

ROOT = Path(__file__).resolve().parents[1]
MEDUSA_SYNC_PATH = ROOT / "nasazeni" / "produkce" / "akademie-medusa-produkty.py"
COURSES_DATA_PATH = ROOT / "nasazeni" / "produkce" / "akademie-kurzy-data.json"
PROHLIZEC_PATH = ROOT / "nasazeni" / "test" / "medusa" / "prohlizec_obchodu.py"
NAKUP_JS_PATH = ROOT / "nasazeni" / "test" / "web" / "public" / "obchod" / "nakup.js"
OBCHOD_ASTRO_PATH = ROOT / "nasazeni" / "test" / "web" / "src" / "pages" / "obchod.astro"


def _load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Nelze načíst modul z {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


medusa_sync = _load_module("akademie_medusa_produkty_n11", MEDUSA_SYNC_PATH)
prohlizec = _load_module("prohlizec_obchodu_n34", PROHLIZEC_PATH)


class _FakeMedusaAdminServer:
    """Izolovaný HTTP mock MedusaJS v2 Admin API pro testy synchronizace kurzů a cen (N11)."""

    def __init__(self, *, omit_prices_on_product_get: bool = False) -> None:
        self.omit_prices_on_product_get = omit_prices_on_product_get
        self.collection_id = "pcol_akad_01"
        self.sales_channel_id = "sc_default_01"
        self.collections: list[dict[str, Any]] = [
            {
                "id": self.collection_id,
                "title": medusa_sync.COLLECTION_TITLE,
                "handle": medusa_sync.COLLECTION_HANDLE,
            }
        ]
        self.sales_channels: list[dict[str, Any]] = [
            {"id": self.sales_channel_id, "name": "Default Sales Channel", "is_disabled": False}
        ]
        self.products: dict[str, dict[str, Any]] = {}
        self.requests: list[dict[str, Any]] = []
        self._lock = threading.Lock()
        self._seq = 1

        server_ref = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                return

            def _send_json(self, status: int, payload: dict[str, Any]) -> None:
                raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def _read_body(self) -> dict[str, Any] | None:
                length = int(self.headers.get("Content-Length") or "0")
                if length <= 0:
                    return None
                return json.loads(self.rfile.read(length).decode("utf-8"))

            def do_GET(self) -> None:  # noqa: N802
                parsed = urlparse(self.path)
                qs = parse_qs(parsed.query)
                with server_ref._lock:
                    server_ref.requests.append(
                        {"method": "GET", "path": parsed.path, "query": qs, "body": None}
                    )
                    if parsed.path == "/admin/collections":
                        handle = (qs.get("handle") or [None])[0]
                        rows = [c for c in server_ref.collections if handle is None or c["handle"] == handle]
                        self._send_json(200, {"collections": rows, "count": len(rows)})
                        return
                    if parsed.path == "/admin/sales-channels":
                        self._send_json(
                            200,
                            {
                                "sales_channels": list(server_ref.sales_channels),
                                "count": len(server_ref.sales_channels),
                            },
                        )
                        return
                    if parsed.path == "/admin/stores":
                        self._send_json(
                            200,
                            {"stores": [{"id": "store_01", "default_sales_channel_id": server_ref.sales_channel_id}]},
                        )
                        return
                    if parsed.path == "/admin/products":
                        handle = (qs.get("handle") or [None])[0]
                        rows = [
                            {"id": p["id"], "handle": p["handle"], "title": p["title"]}
                            for p in server_ref.products.values()
                            if handle is None or p["handle"] == handle
                        ]
                        self._send_json(200, {"products": rows, "count": len(rows)})
                        return

                    m_var = re.fullmatch(r"/admin/products/([^/]+)/variants/([^/]+)", parsed.path)
                    if m_var:
                        pid, vid = m_var.group(1), m_var.group(2)
                        prod = server_ref.products.get(pid)
                        if not prod:
                            self._send_json(404, {"message": "Product not found"})
                            return
                        for v in prod.get("variants") or []:
                            if v.get("id") == vid:
                                self._send_json(200, {"variant": copy.deepcopy(v)})
                                return
                        self._send_json(404, {"message": "Variant not found"})
                        return

                    m_prod = re.fullmatch(r"/admin/products/([^/]+)", parsed.path)
                    if m_prod:
                        pid = m_prod.group(1)
                        prod = server_ref.products.get(pid)
                        if not prod:
                            self._send_json(404, {"message": "Product not found"})
                            return
                        out = copy.deepcopy(prod)
                        if server_ref.omit_prices_on_product_get:
                            for v in out.get("variants") or []:
                                v.pop("prices", None)
                        self._send_json(200, {"product": out})
                        return

                self._send_json(404, {"message": f"Unknown GET {parsed.path}"})

            def do_POST(self) -> None:  # noqa: N802
                parsed = urlparse(self.path)
                body = self._read_body() or {}
                with server_ref._lock:
                    server_ref.requests.append(
                        {"method": "POST", "path": parsed.path, "query": {}, "body": copy.deepcopy(body)}
                    )
                    m_var_upd = re.fullmatch(r"/admin/products/([^/]+)/variants/([^/]+)", parsed.path)
                    if m_var_upd:
                        pid, vid = m_var_upd.group(1), m_var_upd.group(2)
                        prod = server_ref.products.get(pid)
                        if not prod:
                            self._send_json(404, {"message": "Product not found"})
                            return
                        for v in prod.get("variants") or []:
                            if v.get("id") == vid:
                                if "prices" in body:
                                    v["prices"] = copy.deepcopy(body["prices"])
                                if "title" in body:
                                    v["title"] = body["title"]
                                if "sku" in body:
                                    v["sku"] = body["sku"]
                                if "manage_inventory" in body:
                                    v["manage_inventory"] = body["manage_inventory"]
                                self._send_json(200, {"variant": copy.deepcopy(v)})
                                return
                        self._send_json(404, {"message": "Variant not found"})
                        return

                    m_var_create = re.fullmatch(r"/admin/products/([^/]+)/variants", parsed.path)
                    if m_var_create:
                        pid = m_var_create.group(1)
                        prod = server_ref.products.get(pid)
                        if not prod:
                            self._send_json(404, {"message": "Product not found"})
                            return
                        vid = f"variant_new_{server_ref._seq}"
                        server_ref._seq += 1
                        new_v = {**copy.deepcopy(body), "id": vid}
                        prod.setdefault("variants", []).append(new_v)
                        self._send_json(200, {"variant": copy.deepcopy(new_v)})
                        return

                    m_prod_upd = re.fullmatch(r"/admin/products/([^/]+)", parsed.path)
                    if m_prod_upd:
                        pid = m_prod_upd.group(1)
                        prod = server_ref.products.get(pid)
                        if not prod:
                            self._send_json(404, {"message": "Product not found"})
                            return
                        for field in ("title", "description", "status", "collection_id", "metadata", "sales_channels"):
                            if field in body:
                                prod[field] = copy.deepcopy(body[field])
                        self._send_json(200, {"product": copy.deepcopy(prod)})
                        return

                    if parsed.path == "/admin/products":
                        pid = f"prod_new_{server_ref._seq}"
                        server_ref._seq += 1
                        prod = {**copy.deepcopy(body), "id": pid}
                        for idx, v in enumerate(prod.get("variants") or []):
                            v.setdefault("id", f"variant_{pid}_{idx}")
                        server_ref.products[pid] = prod
                        self._send_json(200, {"product": copy.deepcopy(prod)})
                        return

                self._send_json(404, {"message": f"Unknown POST {parsed.path}"})

        self._httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self._httpd.server_address[1]
        self.admin_url = f"http://127.0.0.1:{self.port}/admin"
        self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)

    def seed_from_courses(
        self,
        courses: list[dict[str, Any]],
        *,
        price_overrides: dict[str, int] | None = None,
        extra_eur_for: set[str] | None = None,
        title_overrides: dict[str, str] | None = None,
        description_overrides: dict[str, str] | None = None,
    ) -> None:
        price_overrides = price_overrides or {}
        extra_eur_for = extra_eur_for or set()
        title_overrides = title_overrides or {}
        description_overrides = description_overrides or {}
        for idx, course in enumerate(courses, start=1):
            sku = course["shortname"]
            pid = f"prod_akad_{idx:02d}"
            vid = f"variant_akad_{idx:02d}"
            czk_amount = price_overrides.get(sku, course["price_czk"])
            prices: list[dict[str, Any]] = [
                {"id": f"price_czk_{idx:02d}", "currency_code": "czk", "amount": czk_amount}
            ]
            if sku in extra_eur_for:
                prices.append({"id": f"price_eur_{idx:02d}", "currency_code": "eur", "amount": 59})
            self.products[pid] = {
                "id": pid,
                "handle": course["handle"],
                "title": title_overrides.get(sku, course["fullname"]),
                "description": description_overrides.get(sku, course["summary"]),
                "status": "published",
                "collection_id": self.collection_id,
                "sales_channels": [{"id": self.sales_channel_id}],
                "metadata": {
                    "course_shortname": sku,
                    "qualification_type": course["qualification_type"],
                    "requires_in_person_exam": bool(course.get("requires_in_person_exam", False)),
                    "enrol_key_hint": medusa_sync.ENROL_KEY_HINT,
                },
                "variants": [
                    {
                        "id": vid,
                        "sku": sku,
                        "title": course["fullname"],
                        "manage_inventory": False,
                        "prices": prices,
                    }
                ],
            }

    def post_requests(self) -> list[dict[str, Any]]:
        with self._lock:
            return [r for r in self.requests if r["method"] == "POST"]

    def clear_requests(self) -> None:
        with self._lock:
            self.requests.clear()

    def __enter__(self) -> _FakeMedusaAdminServer:
        self._thread.start()
        return self

    def __exit__(self, *_exc: Any) -> None:
        self._httpd.shutdown()
        self._httpd.server_close()
        self._thread.join(timeout=5.0)


class TestN11AkademieMedusaPriceSync(unittest.TestCase):
    """Testy pro N11: porovnání a synchronizace cen variant v MedusaJS v2."""

    def _run_sync(self, server: _FakeMedusaAdminServer, *, dry_run: bool = False) -> dict[str, Any]:
        with tempfile.TemporaryDirectory() as tmp:
            jwt_file = Path(tmp) / "medusa-jwt.txt"
            jwt_file.write_text("test-medusa-jwt-secret-n11-0123456789\n", encoding="utf-8")
            args = argparse.Namespace(
                data_file=str(COURSES_DATA_PATH),
                medusa_url=server.admin_url,
                medusa_jwt_file=str(jwt_file),
                dry_run=dry_run,
            )
            return medusa_sync.run_sync(args)

    def test_n11_price_mismatch_triggers_variant_update_then_second_run_unchanged(self) -> None:
        courses = medusa_sync.load_courses(COURSES_DATA_PATH)
        self.assertEqual(len(courses), 4)

        with _FakeMedusaAdminServer() as server:
            server.seed_from_courses(
                courses,
                price_overrides={"AKAD-POUCENA": 1290},
                extra_eur_for={"AKAD-POUCENA"},
            )

            # 1. průchod: změněná cena MUSÍ vyvolat aktualizaci varianty a vrátit "updated".
            summary1 = self._run_sync(server, dry_run=False)
            self.assertTrue(summary1["ok"])
            by_sku1 = {p["shortname"]: p for p in summary1["products"]}

            poucena = by_sku1["AKAD-POUCENA"]
            self.assertEqual(poucena["action"], "updated")
            self.assertNotEqual(poucena["action"], "unchanged")
            self.assertIn("variant_price_czk", poucena["changes"])
            self.assertEqual(poucena["old_price_czk"], 1290)
            self.assertEqual(poucena["price_czk"], 1490)
            self.assertEqual(
                poucena["price_diff"],
                {
                    "currency_code": "czk",
                    "old_amount": 1290,
                    "new_amount": 1490,
                    "variant_id": "variant_akad_01",
                },
            )

            # Ostatní 3 nezměněné kurzy zůstávají "unchanged".
            for unchanged_sku in ("AKAD-E2A-ELEKTRO", "AKAD-E2A-VEDOUCI", "AKAD-TRENAZER-RT"):
                self.assertEqual(by_sku1[unchanged_sku]["action"], "unchanged")

            posts1 = server.post_requests()
            self.assertEqual(len(posts1), 1)
            self.assertEqual(posts1[0]["path"], "/admin/products/prod_akad_01/variants/variant_akad_01")
            sent_prices = posts1[0]["body"]["prices"]
            czk_entries = [p for p in sent_prices if p["currency_code"] == "czk"]
            eur_entries = [p for p in sent_prices if p["currency_code"] == "eur"]
            self.assertEqual(czk_entries, [{"id": "price_czk_01", "currency_code": "czk", "amount": 1490}])
            self.assertEqual(eur_entries, [{"id": "price_eur_01", "currency_code": "eur", "amount": 59}])

            # Ověření uložené ceny v Meduse (zdroj pro veřejný e-shop i košík).
            stored_prices = server.products["prod_akad_01"]["variants"][0]["prices"]
            self.assertEqual(
                [p["amount"] for p in stored_prices if p["currency_code"] == "czk"],
                [1490],
            )

            # 2. průchod: teprve teď může vykázat "unchanged" pro všechny 4 kurzy bez POST mutací.
            server.clear_requests()
            summary2 = self._run_sync(server, dry_run=False)
            by_sku2 = {p["shortname"]: p for p in summary2["products"]}
            for sku in ("AKAD-POUCENA", "AKAD-E2A-ELEKTRO", "AKAD-E2A-VEDOUCI", "AKAD-TRENAZER-RT"):
                self.assertEqual(by_sku2[sku]["action"], "unchanged")
            self.assertEqual(server.post_requests(), [])

    def test_n11_identical_prices_report_unchanged_without_mutations(self) -> None:
        courses = medusa_sync.load_courses(COURSES_DATA_PATH)
        with _FakeMedusaAdminServer() as server:
            server.seed_from_courses(courses)
            summary = self._run_sync(server, dry_run=False)
            self.assertTrue(summary["ok"])
            self.assertEqual([p["action"] for p in summary["products"]], ["unchanged"] * 4)
            self.assertEqual(server.post_requests(), [])

    def test_n11_dry_run_reports_planned_price_diff_without_mutating_medusa(self) -> None:
        courses = medusa_sync.load_courses(COURSES_DATA_PATH)
        with _FakeMedusaAdminServer() as server:
            server.seed_from_courses(courses, price_overrides={"AKAD-TRENAZER-RT": 2100})
            summary = self._run_sync(server, dry_run=True)
            self.assertTrue(summary["ok"])
            self.assertTrue(summary["dry_run"])

            by_sku = {p["shortname"]: p for p in summary["products"]}
            rt = by_sku["AKAD-TRENAZER-RT"]
            self.assertEqual(rt["action"], "would_update")
            self.assertIn("variant_price_czk", rt["changes"])
            self.assertEqual(rt["old_price_czk"], 2100)
            self.assertEqual(rt["price_czk"], 2490)
            self.assertEqual(rt["price_diff"]["old_amount"], 2100)
            self.assertEqual(rt["price_diff"]["new_amount"], 2490)

            # Dry-run nesmí provést žádný POST zápis ani změnit cenu v Meduse.
            self.assertEqual(server.post_requests(), [])
            stored_rt_prices = server.products["prod_akad_04"]["variants"][0]["prices"]
            self.assertEqual(stored_rt_prices[0]["amount"], 2100)

    def test_n11_fallback_variant_price_fetch_and_title_description_sync(self) -> None:
        courses = medusa_sync.load_courses(COURSES_DATA_PATH)
        with _FakeMedusaAdminServer(omit_prices_on_product_get=True) as server:
            server.seed_from_courses(
                courses,
                price_overrides={"AKAD-E2A-ELEKTRO": 3500},
                title_overrides={"AKAD-E2A-ELEKTRO": "Starý název kurzu"},
                description_overrides={"AKAD-E2A-ELEKTRO": "Starý popis kurzu"},
            )
            summary = self._run_sync(server, dry_run=False)
            by_sku = {p["shortname"]: p for p in summary["products"]}
            elektro = by_sku["AKAD-E2A-ELEKTRO"]
            self.assertEqual(elektro["action"], "updated")
            self.assertEqual(elektro["changes"], ["description", "title", "variant_price_czk"])
            self.assertEqual(elektro["old_price_czk"], 3500)
            self.assertEqual(elektro["price_czk"], 3900)

            # Druhý průchod nad aktualizovanými daty je čistě "unchanged".
            server.clear_requests()
            summary2 = self._run_sync(server, dry_run=False)
            self.assertEqual([p["action"] for p in summary2["products"]], ["unchanged"] * 4)
            self.assertEqual(server.post_requests(), [])

    def test_n11_only_conditional_czk_price_is_preserved_and_base_price_added(self) -> None:
        """N11: Varianta s jedinou podmíněnou CZK cenou (rules / min_quantity) nesmí být přepsána — musí přibýt základní CZK cena."""
        courses = medusa_sync.load_courses(COURSES_DATA_PATH)
        with _FakeMedusaAdminServer() as server:
            server.seed_from_courses(courses)
            # 1) AKAD-POUCENA má POUZE jednu B2B podmíněnou cenu (1190 Kč, customer_group_id) — žádná běžná základní CZK cena!
            server.products["prod_akad_01"]["variants"][0]["prices"] = [
                {
                    "id": "price_b2b_only",
                    "currency_code": "czk",
                    "amount": 1190,
                    "rules": {"customer_group_id": "cusgroup_b2b"},
                }
            ]
            # 2) AKAD-TRENAZER-RT má POUZE jednu množstevní cenu (min_quantity=5) se stejnou částkou 2490 Kč jako základ!
            server.products["prod_akad_04"]["variants"][0]["prices"] = [
                {
                    "id": "price_bulk_only",
                    "currency_code": "czk",
                    "amount": 2490,
                    "min_quantity": 5,
                }
            ]

            summary1 = self._run_sync(server, dry_run=False)
            self.assertTrue(summary1["ok"])
            by_sku = {p["shortname"]: p for p in summary1["products"]}

            # Oba kurzy MUSÍ být aktualizovány (old_price_czk je None, protože základní nepodmíněná cena chyběla).
            self.assertEqual(by_sku["AKAD-POUCENA"]["action"], "updated")
            self.assertIsNone(by_sku["AKAD-POUCENA"]["old_price_czk"])
            self.assertEqual(by_sku["AKAD-POUCENA"]["price_czk"], 1490)

            self.assertEqual(by_sku["AKAD-TRENAZER-RT"]["action"], "updated")
            self.assertIsNone(by_sku["AKAD-TRENAZER-RT"]["old_price_czk"])
            self.assertEqual(by_sku["AKAD-TRENAZER-RT"]["price_czk"], 2490)

            # Kontrola uložených cen u AKAD-POUCENA: podmíněná cena zůstala nedotčená A přibyla běžná základní CZK cena pro Store API.
            poucena_prices = server.products["prod_akad_01"]["variants"][0]["prices"]
            self.assertEqual(len(poucena_prices), 2)
            conditional_b2b = [p for p in poucena_prices if p.get("rules")]
            unconditional_base = [p for p in poucena_prices if medusa_sync._is_unconditional_price(p)]
            self.assertEqual(len(conditional_b2b), 1)
            self.assertEqual(conditional_b2b[0]["id"], "price_b2b_only")
            self.assertEqual(conditional_b2b[0]["amount"], 1190)
            self.assertEqual(conditional_b2b[0]["rules"], {"customer_group_id": "cusgroup_b2b"})
            self.assertEqual(len(unconditional_base), 1)
            self.assertEqual(unconditional_base[0]["currency_code"], "czk")
            self.assertEqual(unconditional_base[0]["amount"], 1490)
            self.assertNotIn("rules", unconditional_base[0])

            # Kontrola uložených cen u AKAD-TRENAZER-RT: množstevní cena zůstala nedotčená A přibyla běžná základní CZK cena.
            rt_prices = server.products["prod_akad_04"]["variants"][0]["prices"]
            self.assertEqual(len(rt_prices), 2)
            bulk_prices = [p for p in rt_prices if p.get("min_quantity") is not None]
            base_rt_prices = [p for p in rt_prices if medusa_sync._is_unconditional_price(p)]
            self.assertEqual(len(bulk_prices), 1)
            self.assertEqual(bulk_prices[0]["id"], "price_bulk_only")
            self.assertEqual(bulk_prices[0]["min_quantity"], 5)
            self.assertEqual(len(base_rt_prices), 1)
            self.assertEqual(base_rt_prices[0]["amount"], 2490)

            # Druhý průchod nad stejnými daty musí být čistě "unchanged" bez zápisů.
            server.clear_requests()
            summary2 = self._run_sync(server, dry_run=False)
            self.assertEqual([p["action"] for p in summary2["products"]], ["unchanged"] * 4)
            self.assertEqual(server.post_requests(), [])

    def test_wave_e_no_hardcoded_enrol_keys_in_catalog_or_medusa_payload(self) -> None:
        raw_catalog = json.loads(COURSES_DATA_PATH.read_text(encoding="utf-8"))
        for course in raw_catalog["courses"]:
            self.assertNotIn("enrol_key", course)
            self.assertNotIn("password", course)

        courses = medusa_sync.load_courses(COURSES_DATA_PATH)
        for course in courses:
            payload = medusa_sync.build_product_create_payload(course, "pcol_01", "sc_01")
            serialized = json.dumps(payload, ensure_ascii=False)
            self.assertNotIn("POLARITA-POUCENA", serialized)
            self.assertNotIn("POLARITA-E2A", serialized)
            self.assertNotIn("POLARITA-VEDOUCI", serialized)
            self.assertNotIn("POLARITA-RT", serialized)
            self.assertNotIn("enrol_key", payload["metadata"])


class TestN34ProhlizecObchoduAlignment(unittest.TestCase):
    """Testy pro N34: sladění `prohlizec_obchodu.py` se 4 kurzy Akademie a ochranou N09."""

    def test_n34_prohlizec_parses_cleanly_without_obsolete_tape_product(self) -> None:
        source = PROHLIZEC_PATH.read_text(encoding="utf-8")
        tree = ast.parse(source, filename=str(PROHLIZEC_PATH))
        self.assertIsInstance(tree, ast.Module)

        lowered = source.lower()
        for obsolete in (
            "izolační páska",
            "izolacni-paska",
            "pol-test-paska",
            "polarita-obchod-test-v1",
            "vložit jeden kus do košíku",
            "odeslat testovací objednávku",
            "osobní odběr",
        ):
            self.assertNotIn(obsolete, lowered, f"Zastaralý řetězec '{obsolete}' nesmí v prohlizec_obchodu.py zůstat.")

    def test_n34_expected_courses_match_akademie_kurzy_data_json_and_medusa_sync(self) -> None:
        raw_catalog = json.loads(COURSES_DATA_PATH.read_text(encoding="utf-8"))
        expected_from_json = {
            c["code"]: (c["name"], int(c["price_czk"]), c["qualification_type"])
            for c in raw_catalog["courses"]
        }
        self.assertEqual(len(expected_from_json), 4)

        browser_courses = prohlizec.load_expected_courses(COURSES_DATA_PATH)
        sync_courses = medusa_sync.load_courses(COURSES_DATA_PATH)

        self.assertEqual(len(browser_courses), 4)
        self.assertEqual([c["sku"] for c in browser_courses], list(prohlizec.EXPECTED_COURSE_ORDER))
        self.assertEqual([c["sku"] for c in browser_courses], [c["shortname"] for c in sync_courses])

        for browser_item, sync_item in zip(browser_courses, sync_courses):
            sku = browser_item["sku"]
            self.assertEqual(
                (browser_item["title"], browser_item["price_czk"], browser_item["qualification_type"]),
                expected_from_json[sku],
            )
            self.assertEqual(browser_item["handle"], sync_item["handle"])
            self.assertEqual(browser_item["price_czk"], sync_item["price_czk"])
            self.assertEqual(browser_item["requires_in_person_exam"], sync_item["requires_in_person_exam"])

        # Wave D Varianta A: jednotné názvy, ceny a režim zkoušky napříč katalogem, Medusou a prohlížečem.
        expected_varianta_a = {
            "AKAD-POUCENA": ("Školení osob poučených v elektrotechnice", 1490, False),
            "AKAD-E2A-ELEKTRO": (
                "Elektrotechnik (E2A) — online příprava + prezenční komisionální přezkoušení",
                3900,
                True,
            ),
            "AKAD-E2A-VEDOUCI": (
                "Vedoucí elektrotechnik (E2A) — online příprava + prezenční komisionální přezkoušení",
                4900,
                True,
            ),
            "AKAD-TRENAZER-RT": ("Zkušební trenažér revizního technika (TIČR)", 2490, False),
        }
        for browser_item in browser_courses:
            sku = browser_item["sku"]
            self.assertEqual(
                (browser_item["title"], browser_item["price_czk"], browser_item["requires_in_person_exam"]),
                expected_varianta_a[sku],
            )

    def test_n34_selectors_storage_and_n09_rules_match_nakup_js_and_obchod_astro(self) -> None:
        nakup_js = NAKUP_JS_PATH.read_text(encoding="utf-8")
        obchod_astro = OBCHOD_ASTRO_PATH.read_text(encoding="utf-8")

        # Klíč sessionStorage musí přesně odpovídat nakup.js.
        m_storage = re.search(r'const\s+cartStorageName\s*=\s*"([^"]+)"', nakup_js)
        self.assertIsNotNone(m_storage)
        self.assertEqual(prohlizec.CART_STORAGE_KEY, m_storage.group(1))

        # Pořadí 4 kurzů musí přesně odpovídat `courseOrder` v nakup.js.
        for sku in prohlizec.EXPECTED_COURSE_ORDER:
            self.assertIn(f'"{sku}"', nakup_js)

        # Zakázané firemní e-maily (N09) musí souhlasit s `forbiddenDefaultEmails` v nakup.js.
        for forbidden_email in prohlizec.FORBIDDEN_DEFAULT_EMAILS:
            self.assertIn(f'"{forbidden_email}"', nakup_js)
            self.assertTrue(prohlizec.is_forbidden_default_email(forbidden_email))
            self.assertFalse(prohlizec.is_valid_buyer_email(forbidden_email))

        # Prázdný e-mail a `.test` adresa musí být odmítnuty; výchozí testovací e-mail kupujícího projde.
        self.assertFalse(prohlizec.is_valid_buyer_email(""))
        self.assertFalse(prohlizec.is_valid_buyer_email("   "))
        self.assertFalse(prohlizec.is_valid_buyer_email("spravce@polarita.test"))
        self.assertTrue(prohlizec.is_valid_buyer_email(prohlizec.DEFAULT_TEST_BUYER_EMAIL))

        # Všechny klíčové popisky a DOM ID v prohlizec_obchodu.py musí existovat v obchod.astro / nakup.js.
        self.assertIn(prohlizec.ADD_TO_CART_BUTTON_LABEL, nakup_js)
        self.assertIn(prohlizec.ONLINE_DELIVERY_TEXT, nakup_js)
        self.assertIn(prohlizec.CHECKOUT_BUTTON_LABEL, obchod_astro)
        self.assertIn(prohlizec.ORDER_CONFIRMED_HEADING, obchod_astro)
        for dom_id in (
            "katalog",
            "katalog-seznam",
            "kosik",
            "kosik-polozky",
            "doprava",
            "celkem",
            "zakaznik-jmeno",
            "zakaznik-email",
            "odeslat",
            "odeslat-chyba",
            "potvrzeno",
            "doklad",
        ):
            self.assertIn(f'id="{dom_id}"', obchod_astro, f'Chybí očekávané id="{dom_id}" v obchod.astro.')

    def test_n34_price_regex_receipt_parser_and_enrolment_verification(self) -> None:
        courses = prohlizec.load_expected_courses(COURSES_DATA_PATH)
        for course in courses:
            amount = course["price_czk"]
            regex = prohlizec.format_czk_regex(amount)
            spaced = f"{amount:,}".replace(",", "\u00a0")
            self.assertRegex(f"{spaced}\u00a0Kč", regex)
            self.assertRegex(f"{spaced},00 Kč", regex)
            self.assertNotRegex("80 Kč", regex)

        valid_receipt = (
            "Číslo objednávky #42 · Celkem 1\u00a0490\u00a0Kč · "
            "Přístupové údaje k vybraným kurzům Akademie Polarita zašleme na uvedený e-mail po úhradě."
        )
        self.assertEqual(prohlizec.parse_receipt_order_id(valid_receipt, 1490), "42")
        with self.assertRaises(ValueError):
            prohlizec.parse_receipt_order_id(valid_receipt, 3900)
        with self.assertRaises(ValueError):
            prohlizec.parse_receipt_order_id("Číslo 42 · 80 Kč · osobní odběr.", 1490)

        enrolments = [
            {
                "email": prohlizec.DEFAULT_TEST_BUYER_EMAIL,
                "course_shortname": "AKAD-POUCENA",
                "price_czk": 1490,
                "order_display_id": "42",
            }
        ]
        matched = prohlizec.verify_participant_enrolment(
            enrolments,
            buyer_email=prohlizec.DEFAULT_TEST_BUYER_EMAIL,
            course_sku="AKAD-POUCENA",
            expected_price_czk=1490,
            order_display_id="42",
        )
        self.assertEqual(matched["order_display_id"], "42")

        with self.assertRaises(ValueError):
            prohlizec.verify_participant_enrolment(
                enrolments,
                buyer_email=prohlizec.DEFAULT_TEST_BUYER_EMAIL,
                course_sku="AKAD-POUCENA",
                expected_price_czk=1690,
                order_display_id="42",
            )
        with self.assertRaises(ValueError):
            prohlizec.verify_participant_enrolment(
                enrolments + enrolments,
                buyer_email=prohlizec.DEFAULT_TEST_BUYER_EMAIL,
                course_sku="AKAD-POUCENA",
                expected_price_czk=1490,
                order_display_id="42",
            )
        with self.assertRaises(ValueError):
            prohlizec.verify_participant_enrolment(
                enrolments,
                buyer_email="objednavka@polarita.cz",
                course_sku="AKAD-POUCENA",
            )

    def test_n34_cli_parser_supports_vpn_host_and_direct_shop_url(self) -> None:
        parser = prohlizec.build_arg_parser()

        vpn_args = parser.parse_args(["polarita-hq.priklad.ts.net", "/tmp/cart.state"])
        self.assertEqual(vpn_args.host, "polarita-hq.priklad.ts.net")
        self.assertEqual(vpn_args.state_file, "/tmp/cart.state")
        self.assertIsNone(vpn_args.shop_url)

        direct_args = parser.parse_args(
            ["--shop-url", "http://127.0.0.1:8450/obchod/", "--course", "AKAD-E2A-ELEKTRO", "/tmp/cart.state"]
        )
        self.assertIsNone(direct_args.host)
        self.assertEqual(direct_args.shop_url, "http://127.0.0.1:8450/obchod/")
        self.assertEqual(direct_args.course, "AKAD-E2A-ELEKTRO")
        self.assertEqual(direct_args.state_file, "/tmp/cart.state")

        chain_args = parser.parse_args(
            [
                "--shop-url",
                "http://127.0.0.1:8450/obchod/",
                "--verify-email-file",
                "/tmp/mail.json",
                "--verify-moodle-export",
                "/tmp/moodle.json",
                "--verify-payment-file",
                "/tmp/payment.json",
                "--require-full-chain",
                "/tmp/cart.state",
            ]
        )
        self.assertEqual(chain_args.verify_email_file, "/tmp/mail.json")
        self.assertEqual(chain_args.verify_moodle_export, "/tmp/moodle.json")
        self.assertEqual(chain_args.verify_payment_file, "/tmp/payment.json")
        self.assertTrue(chain_args.require_full_chain)

    def test_n34_full_order_chain_verification_and_failure_modes(self) -> None:
        """N34: Striktní korelace objednávka -> úhrada -> zachycený e-mail -> právě 1 zápis v Moodle."""
        buyer = "ucastnik.staging@priklad.cz"
        sku = "AKAD-E2A-ELEKTRO"
        price = 3900
        display_id = "9042"
        order_id = "order_01JTEST9042"

        payments_ok = [
            {
                "id": order_id,
                "display_id": 9042,
                "email": buyer,
                "total": price,
                "payment_status": "captured",
                "items": [{"variant_sku": sku, "quantity": 1}],
            }
        ]
        emails_ok = [
            {
                "message_id": "<msg-9042@polarita.cz>",
                "to": [buyer],
                "subject": f"Potvrzení objednávky #{display_id} — kurz {sku}",
                "text": f"Děkujeme za úhradu objednávky #{display_id} ({order_id}). Přístup do kurzu {sku} je aktivní.",
            }
        ]
        moodle_ok = [
            {
                "email": buyer,
                "course_shortname": sku,
                "price_czk": price,
                "order_display_id": display_id,
                "order_id": order_id,
                "payment_status": "captured",
            }
        ]

        # 1. Platný kompletní řetězec projde a potvrdí právě 1 zápis v Moodle.
        report = prohlizec.verify_full_order_chain(
            order_display_id=display_id,
            buyer_email=buyer,
            course_sku=sku,
            expected_price_czk=price,
            moodle_enrolments=moodle_ok,
            captured_emails=emails_ok,
            payment_records=payments_ok,
            order_id=order_id,
        )
        self.assertTrue(report["ok"])
        self.assertTrue(report["payment_confirmed"])
        self.assertTrue(report["email_verified"])
        self.assertEqual(report["moodle_enrolment_count"], 1)
        self.assertEqual(report["order_id"], order_id)

        # 2. Funguje i načtení surového .eml souboru a JSON exportů z disku.
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            eml_file = tmp_path / "captured.eml"
            eml_file.write_text(
                f"From: akademie@polarita.cz\n"
                f"To: Jan Test <{buyer}>\n"
                f"Subject: Pristup do kurzu {sku} (objednavka #{display_id})\n"
                f"Message-ID: <eml-9042@polarita.cz>\n\n"
                f"Objednavka #{display_id} ({order_id}) pro kurz {sku} byla uhrazena.\n",
                encoding="utf-8",
            )
            moodle_file = tmp_path / "moodle.json"
            moodle_file.write_text(json.dumps({"enrolments": moodle_ok}), encoding="utf-8")
            pay_file = tmp_path / "payment.json"
            pay_file.write_text(json.dumps({"orders": payments_ok}), encoding="utf-8")

            report_disk = prohlizec.verify_full_order_chain(
                order_display_id=display_id,
                buyer_email=buyer,
                course_sku=sku,
                expected_price_czk=price,
                moodle_enrolments=prohlizec.load_moodle_enrolments(moodle_file),
                captured_emails=prohlizec.load_captured_emails(eml_file),
                payment_records=prohlizec.load_payment_records(pay_file),
            )
            self.assertTrue(report_disk["ok"])
            self.assertEqual(report_disk["email_message_id"], "<eml-9042@polarita.cz>")

        # 3. Neuhrazená platba (awaiting / not_paid) musí selhat.
        with self.assertRaisesRegex(ValueError, "úhradu"):
            prohlizec.verify_full_order_chain(
                order_display_id=display_id,
                buyer_email=buyer,
                course_sku=sku,
                expected_price_czk=price,
                moodle_enrolments=moodle_ok,
                captured_emails=emails_ok,
                payment_records=[{**payments_ok[0], "payment_status": "awaiting"}],
            )

        # 4. Chybějící nebo nesouhlasící zachycený e-mail musí selhat.
        with self.assertRaisesRegex(ValueError, "e-mail"):
            prohlizec.verify_full_order_chain(
                order_display_id=display_id,
                buyer_email=buyer,
                course_sku=sku,
                expected_price_czk=price,
                moodle_enrolments=moodle_ok,
                captured_emails=[{**emails_ok[0], "to": ["jiny.kupujici@priklad.cz"]}],
                payment_records=payments_ok,
            )

        # 5. Nula zápisů v Moodle musí selhat.
        with self.assertRaisesRegex(ValueError, "nebyl nalezen"):
            prohlizec.verify_full_order_chain(
                order_display_id=display_id,
                buyer_email=buyer,
                course_sku=sku,
                expected_price_czk=price,
                moodle_enrolments=[],
                captured_emails=emails_ok,
                payment_records=payments_ok,
            )

        # 6. Duplicitní (>1) zápis v Moodle pro téhož kupujícího a kurz musí selhat (i kdyby druhý neměl order_display_id).
        with self.assertRaisesRegex(ValueError, "Duplicitní"):
            prohlizec.verify_full_order_chain(
                order_display_id=display_id,
                buyer_email=buyer,
                course_sku=sku,
                expected_price_czk=price,
                moodle_enrolments=[
                    moodle_ok[0],
                    {"email": buyer, "course_shortname": sku, "price_czk": price},
                ],
                captured_emails=emails_ok,
                payment_records=payments_ok,
            )

        # 7. --require-full-chain bez povinných exportů musí okamžitě selhat ještě před prohlížečem.
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaisesRegex(ValueError, "--require-full-chain"):
                prohlizec.run_browser_e2e(
                    host=None,
                    state_file=Path(tmp) / "cart.state",
                    shop_url="http://127.0.0.1:8450/obchod/",
                    data_file=COURSES_DATA_PATH,
                    require_full_chain=True,
                )


if __name__ == "__main__":
    unittest.main()
