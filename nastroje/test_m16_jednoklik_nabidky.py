#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Jednotkové testy (unittest, stdlib) pro krok M-16:
1-klik potvrzení termínu revize bez loginu a vícepásmové webové nabídky (`Polarita-3.35`).

Testované moduly:
  - nasazeni/produkce/polarita_jednoklik_nabidky.py
  - napojení na cenové jádro S3 (`balicky/S3-konfigurator-a-tarify/pricing.py`)
"""

from __future__ import annotations

from contextlib import redirect_stdout
import copy
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from http.server import ThreadingHTTPServer
import importlib.util
import io
import json
import os
from pathlib import Path
import secrets
import sys
import tempfile
import threading
import unittest
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

ROOT = Path(__file__).resolve().parents[1]
PROD_PY = ROOT / "nasazeni" / "produkce" / "polarita_jednoklik_nabidky.py"
S3_PRICING_PY = ROOT / "balicky" / "S3-konfigurator-a-tarify" / "pricing.py"


def _load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Nelze načíst modul z {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


m16 = _load_module("polarita_jednoklik_nabidky", PROD_PY)
s3_pricing = m16._load_s3_pricing()


class TestM16JednoklikATerminy(unittest.TestCase):
    """Testy podepsaných 1-klik odkazů pro potvrzení a přeplánování termínu revize."""

    def setUp(self) -> None:
        self.now_holder = [datetime(2026, 12, 10, 8, 30, 0, tzinfo=timezone.utc)]
        self.secret = secrets.token_bytes(32)
        self.service = m16.SignedScheduleLinkService(
            secret_key=self.secret,
            now_fn=lambda: self.now_holder[0],
        )

    def test_01_create_confirm_link_structure_and_hmac(self) -> None:
        link = self.service.create_link(
            case_id="POL-2026-00401",
            object_id="OBJ-SVJ-401",
            object_name="SVJ Javorová 12",
            proposed_term="2026-12-18T09:00:00+01:00",
            action="confirm",
            ttl_seconds=3600,
        )
        self.assertIn(".", link["token"])
        self.assertEqual(link["action"], "confirm")
        self.assertEqual(link["case_id"], "POL-2026-00401")
        self.assertIn("/potvrdit?token=", link["url"])
        self.assertEqual(link["exp"] - link["iat"], 3600)
        self.assertIn("SVJ Javorová 12", link["email_subject"])
        self.assertIn(link["url"], link["email_preview"])

    def test_02_valid_confirm_click_writes_ip_timestamps_sha256_and_consumes(self) -> None:
        link = self.service.create_link(
            case_id="POL-2026-00402",
            object_id="OBJ-SVJ-402",
            object_name="SVJ Akátová 5",
            proposed_term="2026-12-19T10:00:00+01:00",
            action="confirm",
        )
        res = self.service.handle_click(
            link["token"],
            client_ip="198.51.100.24",
            user_agent="Mozilla/5.0 (Polarita-UnitTest)\nX-Ignored",
        )
        self.assertTrue(res["ok"])
        self.assertEqual(res["http_status"], 200)
        self.assertEqual(res["status"], "CONFIRMED")
        self.assertTrue(res["token_consumed"])
        ev = res["evidence"]
        self.assertEqual(ev["client_ip"], "198.51.100.24")
        self.assertEqual(ev["user_agent"], "Mozilla/5.0 (Polarita-UnitTest) X-Ignored")
        self.assertEqual(ev["timestamp_utc"], "2026-12-10T08:30:00+00:00")
        self.assertEqual(ev["timestamp_prague"], "2026-12-10T09:30:00+01:00")
        self.assertEqual(len(ev["evidence_sha256"]), 64)

    def test_03_confirm_updates_lhutnik_calendar_and_360_stream(self) -> None:
        link = self.service.create_link(
            case_id="POL-2026-00403",
            object_id="OBJ-SVJ-403",
            object_name="Bytové družstvo Květnová 7",
            proposed_term="2026-12-20T08:30:00+01:00",
            technician_id="3403",
            van_code="VAN-02",
        )
        res = self.service.handle_click(
            link["token"],
            client_ip="203.0.113.7",
            user_agent="TestAgent/1.0",
        )
        self.assertEqual(res["http_status"], 200)

        lh = self.service.get_lhutnik_record("POL-2026-00403")
        self.assertIsNotNone(lh)
        self.assertEqual(lh["status"], "CONFIRMED")
        self.assertEqual(lh["scheduled_term"], "2026-12-20T08:30:00+01:00")
        self.assertEqual(lh["lhutnik_path"], "/lhutnik/spis/POL-2026-00403")
        self.assertEqual(lh["evidence_sha256"], res["evidence"]["evidence_sha256"])

        cal = self.service.get_calendar_entry("POL-2026-00403")
        self.assertIsNotNone(cal)
        self.assertEqual(cal["calendar_status"], "BOOKED")
        self.assertEqual(cal["technician_id"], "3403")
        self.assertEqual(cal["van_code"], "VAN-02")

        stream = self.service.get_stream_events("POL-2026-00403")
        self.assertEqual(len(stream), 1)
        self.assertEqual(stream[0]["zdroj"], "revize")
        self.assertEqual(stream[0]["client_ip"], "203.0.113.7")
        self.assertIn("203.0.113.7", stream[0]["detail"])

    def test_04_reschedule_flow_and_validation(self) -> None:
        link = self.service.create_link(
            case_id="POL-2026-00404",
            object_id="OBJ-SVJ-404",
            object_name="SVJ Borová 21",
            proposed_term="2026-12-20T09:00:00+01:00",
            action="reschedule",
            offered_slots=["2026-12-22T11:00:00+01:00", "2026-12-23T14:00:00+01:00"],
        )
        self.assertIn("/preplanovat?token=", link["url"])

        # Chybný/chybějící termín nesmí token spotřebovat
        bad_missing = self.service.handle_click(
            link["token"],
            client_ip="198.51.100.11",
            user_agent="TestBrowser/2.0",
            requested_term=None,
        )
        self.assertEqual(bad_missing["http_status"], 400)
        self.assertEqual(bad_missing["error_code"], "MISSING_REQUESTED_TERM")

        bad_slot = self.service.handle_click(
            link["token"],
            client_ip="198.51.100.11",
            user_agent="TestBrowser/2.0",
            requested_term="2026-12-31T23:00:00+01:00",
        )
        self.assertEqual(bad_slot["http_status"], 400)
        self.assertEqual(bad_slot["error_code"], "TERM_NOT_IN_OFFERED_SLOTS")

        ok = self.service.handle_click(
            link["token"],
            client_ip="198.51.100.11",
            user_agent="TestBrowser/2.0",
            requested_term="2026-12-22T11:00:00+01:00",
        )
        self.assertEqual(ok["http_status"], 200)
        self.assertEqual(ok["status"], "RESCHEDULED")
        self.assertEqual(ok["confirmed_term"], "2026-12-22T11:00:00+01:00")
        self.assertEqual(self.service.get_lhutnik_record("POL-2026-00404")["status"], "RESCHEDULED")
        self.assertEqual(self.service.get_calendar_entry("POL-2026-00404")["calendar_status"], "RESCHEDULED")

    def test_05_expired_token_returns_410_gone(self) -> None:
        link = self.service.create_link(
            case_id="POL-2026-00405",
            object_id="OBJ-SVJ-405",
            object_name="SVJ Modřínová 8",
            proposed_term="2026-12-21T08:00:00+01:00",
            ttl_seconds=120,
        )
        self.now_holder[0] = self.now_holder[0] + timedelta(seconds=120)
        preview = self.service.verify_token_preview(link["token"])
        self.assertEqual(preview["http_status"], 410)
        self.assertEqual(preview["error_code"], "TOKEN_EXPIRED")

        click = self.service.handle_click(
            link["token"],
            client_ip="198.51.100.55",
            user_agent="Mozilla/5.0",
        )
        self.assertFalse(click["ok"])
        self.assertEqual(click["http_status"], 410)
        self.assertEqual(click["http_reason"], "Gone")
        self.assertEqual(click["error_code"], "TOKEN_EXPIRED")

    def test_06_repeated_click_returns_410_gone(self) -> None:
        link = self.service.create_link(
            case_id="POL-2026-00406",
            object_id="OBJ-SVJ-406",
            object_name="SVJ Buková 3",
            proposed_term="2026-12-21T10:00:00+01:00",
        )
        first = self.service.handle_click(
            link["token"],
            client_ip="198.51.100.66",
            user_agent="Mozilla/5.0",
        )
        self.assertEqual(first["http_status"], 200)

        second = self.service.handle_click(
            link["token"],
            client_ip="198.51.100.67",
            user_agent="Mozilla/5.0",
        )
        self.assertFalse(second["ok"])
        self.assertEqual(second["http_status"], 410)
        self.assertEqual(second["http_reason"], "Gone")
        self.assertEqual(second["error_code"], "TOKEN_USED")

        preview = self.service.verify_token_preview(link["token"])
        self.assertEqual(preview["http_status"], 410)
        self.assertEqual(preview["error_code"], "TOKEN_USED")

    def test_07_tampered_signature_or_payload_returns_403(self) -> None:
        link = self.service.create_link(
            case_id="POL-2026-00407",
            object_id="OBJ-SVJ-407",
            object_name="SVJ Dubová 14",
            proposed_term="2026-12-22T09:00:00+01:00",
        )
        payload_b64, sig_b64 = link["token"].split(".", 1)

        # Podvržený podpis
        bad_sig = ("A" if sig_b64[0] != "A" else "B") + sig_b64[1:]
        res_sig = self.service.handle_click(
            f"{payload_b64}.{bad_sig}",
            client_ip="198.51.100.88",
            user_agent="Attacker/1.0",
        )
        self.assertEqual(res_sig["http_status"], 403)
        self.assertEqual(res_sig["error_code"], "INVALID_SIGNATURE")

        # Podvržený payload
        bad_payload = ("A" if payload_b64[0] != "A" else "B") + payload_b64[1:]
        res_pay = self.service.handle_click(
            f"{bad_payload}.{sig_b64}",
            client_ip="198.51.100.88",
            user_agent="Attacker/1.0",
        )
        self.assertEqual(res_pay["http_status"], 403)
        self.assertEqual(res_pay["error_code"], "INVALID_SIGNATURE")

        # Poškozený formát tokenu
        res_malformed = self.service.handle_click(
            "nespravny-token-bez-tecky",
            client_ip="198.51.100.88",
            user_agent="Attacker/1.0",
        )
        self.assertEqual(res_malformed["http_status"], 403)
        self.assertEqual(res_malformed["error_code"], "INVALID_SIGNATURE")

    def test_08_state_persistence_across_restart(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            state_file = Path(tmpdir) / "jednoklik_stav.json"
            svc1 = m16.SignedScheduleLinkService(
                secret_key=self.secret,
                now_fn=lambda: self.now_holder[0],
                state_path=state_file,
            )
            link = svc1.create_link(
                case_id="POL-2026-00408",
                object_id="OBJ-SVJ-408",
                object_name="SVJ Smrková 1",
                proposed_term="2026-12-23T09:00:00+01:00",
            )
            ok = svc1.handle_click(link["token"], client_ip="198.51.100.12", user_agent="UA/1")
            self.assertEqual(ok["http_status"], 200)

            svc2 = m16.SignedScheduleLinkService(
                secret_key=self.secret,
                now_fn=lambda: self.now_holder[0],
                state_path=state_file,
            )
            replay = svc2.handle_click(link["token"], client_ip="198.51.100.12", user_agent="UA/1")
            self.assertEqual(replay["http_status"], 410)
            self.assertEqual(replay["error_code"], "TOKEN_USED")
            self.assertEqual(svc2.get_lhutnik_record("POL-2026-00408")["status"], "CONFIRMED")

    def test_09_http_handler_returns_real_200_410_403(self) -> None:
        quote_svc = m16.MultiTierQuoteService(offer_date=date(2026, 12, 10))
        quote = quote_svc.build_quote(
            case_id="POL-2026-00409",
            client_name="SVJ Jedlová 2",
            object_name="SVJ Jedlová 2",
        )
        quotes_by_id = {quote["quote_id"]: quote}
        handler_cls = m16.create_http_handler(self.service, quote_svc, quotes_by_id=quotes_by_id)
        server = ThreadingHTTPServer(("127.0.0.1", 0), handler_cls)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            link = self.service.create_link(
                case_id="POL-2026-00409",
                object_id="OBJ-SVJ-409",
                object_name="SVJ Jedlová 2",
                proposed_term="2026-12-24T09:00:00+01:00",
            )
            url = f"http://127.0.0.1:{port}/terminy/potvrdit?{urlencode({'token': link['token'], 'format': 'json'})}"
            with urlopen(Request(url, headers={"User-Agent": "HTTPUnitTest/1.0"})) as resp:
                self.assertEqual(resp.status, 200)
                body = json.loads(resp.read().decode("utf-8"))
                self.assertEqual(body["status"], "CONFIRMED")

            # Opakovaný GET -> skutečné HTTP 410 Gone
            with self.assertRaises(HTTPError) as ctx_replay:
                urlopen(Request(url))
            try:
                self.assertEqual(ctx_replay.exception.code, 410)
                err_body = json.loads(ctx_replay.exception.read().decode("utf-8"))
                self.assertEqual(err_body["error_code"], "TOKEN_USED")
            finally:
                ctx_replay.exception.close()

            # Zfalšovaný podpis -> skutečné HTTP 403 Forbidden
            bad_url = f"http://127.0.0.1:{port}/terminy/potvrdit?{urlencode({'token': 'abc.def', 'format': 'json'})}"
            with self.assertRaises(HTTPError) as ctx_403:
                urlopen(Request(bad_url))
            try:
                self.assertEqual(ctx_403.exception.code, 403)
            finally:
                ctx_403.exception.close()

            # POST výběr nabídky -> Decisions + esign-bridge
            post_req = Request(
                f"http://127.0.0.1:{port}/nabidky/vyber",
                data=json.dumps(
                    {
                        "quote_id": quote["quote_id"],
                        "variant_code": "ELEKTRO_SPRAVA_MRR",
                        "contact_name": "Ing. Petr Svoboda",
                        "contact_email": "svoboda@jedlova.example",
                    }
                ).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urlopen(post_req) as post_resp:
                self.assertEqual(post_resp.status, 200)
                sel_json = json.loads(post_resp.read().decode("utf-8"))
                self.assertFalse(sel_json["contract_concluded"])
                self.assertFalse(sel_json["direct_db_mutation"])
                self.assertTrue(sel_json["decisions_proposal"]["mutation_confirm"])
                self.assertEqual(sel_json["esign_bridge_handoff"]["state"], "DRAFT")
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)


class TestM16VicepasmoveNabidky(unittest.TestCase):
    """Testy 3pásmových webových nabídek napojených na S3, Decisions a esign-bridge (S5)."""

    def setUp(self) -> None:
        self.offer_day = date(2026, 12, 10)
        self.quote_svc = m16.MultiTierQuoteService(offer_date=self.offer_day)
        self.price_list = s3_pricing.load_price_list()

    def test_10_three_variants_match_s3_pricing_exactly(self) -> None:
        quote = self.quote_svc.build_quote(
            case_id="POL-2026-00501",
            client_name="SVJ Lipová 18",
            object_name="SVJ Lipová 18, Praha 4",
            objects=3,
            extra_entrances=4,
            reduced_residential_vat=True,
            mrr_tariff_code="STANDARD_OBJEKT",
        )
        codes = [v["code"] for v in quote["variants"]]
        labels = [v["label"] for v in quote["variants"]]
        self.assertEqual(codes, ["ZAKLAD", "STANDARD", "ELEKTRO_SPRAVA_MRR"])
        self.assertEqual(labels, ["Základ", "Standard", "Elektro Správa MRR"])

        expected_monthly = s3_pricing.monthly_fee(self.price_list, "STANDARD_OBJEKT", 3, 4)
        expected_annual = s3_pricing.annual_fee(self.price_list, "STANDARD_OBJEKT", 3, 4)
        mrr = quote["variants_by_code"]["ELEKTRO_SPRAVA_MRR"]
        self.assertEqual(Decimal(mrr["monthly_without_vat_czk"]), expected_monthly)
        self.assertEqual(Decimal(mrr["annual_without_vat_czk"]), expected_annual)
        self.assertEqual(mrr["s3_tariff_code"], "STANDARD_OBJEKT")
        self.assertIn("24/7", mrr["sla_response"])

        # ZAKLAD: 4h * (3 + 4*0.5) = 20h * 990 = 19 800 Kč
        expected_zaklad = s3_pricing.labour_price(self.price_list, {"revision_technician": 20.0})
        self.assertEqual(Decimal(quote["variants_by_code"]["ZAKLAD"]["price_without_vat_czk"]), expected_zaklad)

        # STANDARD: (5h * 5 = 25h revizák) + (3h * 5 = 15h montér) + (1200 * 5 = 6000 materiál + 15 % přirážka)
        expected_std = s3_pricing.labour_price(
            self.price_list, {"revision_technician": 25.0, "electrotechnician": 15.0}
        ) + s3_pricing.material_price(self.price_list, Decimal("6000.00"))
        self.assertEqual(Decimal(quote["variants_by_code"]["STANDARD"]["price_without_vat_czk"]), expected_std)

    def test_11_refuses_unapproved_or_not_yet_effective_price_list(self) -> None:
        unapproved = copy.deepcopy(self.price_list)
        unapproved["meta"]["approved"] = False
        unapproved["meta"]["status"] = "NAVRH_KE_SCHVALENI_1001"
        unapproved["meta"]["approved_by"] = None
        unapproved["meta"]["approved_on"] = None
        unapproved["meta"]["valid_from"] = None

        svc_unapproved = m16.MultiTierQuoteService(price_list=unapproved, offer_date=self.offer_day)
        with self.assertRaises(s3_pricing.PricingError):
            svc_unapproved.build_quote(
                case_id="POL-2026-00502",
                client_name="SVJ Test",
                object_name="Objekt Test",
            )

        # Schváleno, ale ještě neúčinné k offer_date
        svc_early = m16.MultiTierQuoteService(price_list=self.price_list, offer_date=date(2026, 11, 14))
        with self.assertRaises(s3_pricing.PricingError):
            svc_early.build_quote(
                case_id="POL-2026-00502",
                client_name="SVJ Test",
                object_name="Objekt Test",
            )

    def test_12_margin_hard_stop_detection(self) -> None:
        quote = self.quote_svc.build_quote(
            case_id="POL-2026-00503",
            client_name="SVJ Nízká Marže",
            object_name="Objekt Nízká Marže",
            zaklad_direct_cost_ratio=0.85,  # 15 % marže < 22 % minimum -> Hard-Stop
        )
        zaklad = quote["variants_by_code"]["ZAKLAD"]
        self.assertTrue(zaklad["margin_check"]["hard_stop"])
        selection = self.quote_svc.select_variant(
            quote,
            "ZAKLAD",
            client_contact={"name": "Jan Novotný", "email": "jan@svj.example"},
        )
        self.assertTrue(selection["decisions_proposal"]["margin_hard_stop"])

    def test_13_select_mrr_routes_to_decisions_with_zero_direct_mutations(self) -> None:
        submitted: list[dict] = []
        svc = m16.MultiTierQuoteService(
            offer_date=self.offer_day,
            submit_decisions_fn=lambda p: submitted.append(dict(p)) or {"queued": True, "id": p["proposal_id"]},
        )
        quote = svc.build_quote(
            case_id="POL-2026-00504",
            client_name="Bytový dům Sluneční 10",
            object_name="Bytový dům Sluneční 10",
            objects=2,
            extra_entrances=1,
        )
        selection = svc.select_variant(
            quote,
            "Elektro Správa MRR",
            client_contact={
                "name": "Mgr. Jana Dvořáková",
                "email": "vybor@slunecni10.example",
                "phone": "+420 602 111 222",
            },
            submit_to_decisions=True,
            client_ip="198.51.100.77",
            user_agent="Mozilla/5.0",
        )
        self.assertFalse(selection["contract_concluded"])
        self.assertFalse(selection["direct_db_mutation"])

        dec = selection["decisions_proposal"]
        self.assertEqual(dec["target"], "decisions")
        self.assertEqual(dec["operation"], "CONTRACT_PROPOSAL")
        self.assertTrue(dec["mutation_confirm"])
        self.assertEqual(dec["status"], "pending")
        self.assertEqual(dec["approver"], "1001")
        self.assertEqual(dec["prepared_by"], "3405")
        self.assertEqual(dec["pricing_by"], "3402")
        self.assertEqual(dec["legal_reviewer"], "3501")
        self.assertFalse(dec["direct_db_mutation"])
        self.assertFalse(dec["contract_concluded"])
        self.assertEqual(len(submitted), 1)
        self.assertEqual(submitted[0]["proposal_id"], dec["proposal_id"])

    def test_14_esign_bridge_handoff_draft_and_s5_guards(self) -> None:
        quote = self.quote_svc.build_quote(
            case_id="POL-2026-00505",
            client_name="Areál Sever s.r.o.",
            object_name="Hala B",
            objects=1,
            reduced_residential_vat=False,
        )
        selection = self.quote_svc.select_variant(
            quote,
            "ELEKTRO_SPRAVA_MRR",
            client_contact={"name": "Pavel Krátký", "email": "kratky@areal.example"},
        )
        esg = selection["esign_bridge_handoff"]
        self.assertEqual(esg["connector"], "esign-bridge")
        self.assertEqual(esg["package"], "S5")
        self.assertEqual(esg["state"], "DRAFT")
        self.assertEqual(esg["branch_id"], "CZ-101")
        self.assertEqual(esg["s1_template"], "sestava-02-pausalni-servisni-smlouva-mrr")
        self.assertFalse(esg["provider_link_created"])
        self.assertTrue(esg["requires_mutation_confirm"])
        self.assertTrue(esg["requires_verified_pass_3501"])
        self.assertTrue(esg["server_seal_forbidden"])
        self.assertTrue(esg["legal_hold"])
        self.assertEqual(esg["archive_target"], "/srv/polarita/data/legal-archive/")
        self.assertEqual(len(esg["sha256_draft_payload"]), 64)
        self.assertIn("nikdy se neoznačuje jako QES", esg["client_signature_level"])

    def test_15_one_off_variants_map_to_smlouva_o_dilo(self) -> None:
        quote = self.quote_svc.build_quote(
            case_id="POL-2026-00506",
            client_name="SVJ Východní 4",
            object_name="SVJ Východní 4",
        )
        for code in ("ZAKLAD", "STANDARD"):
            with self.subTest(code=code):
                sel = self.quote_svc.select_variant(
                    quote,
                    code,
                    client_contact={"name": "Karel Malý", "email": "maly@svj.example"},
                )
                self.assertEqual(sel["esign_bridge_handoff"]["document_type"], "Smlouva o dílo")
                self.assertEqual(sel["esign_bridge_handoff"]["s1_template"], "sestava-01-smlouva-o-dilo")
                self.assertEqual(sel["decisions_proposal"]["status"], "pending")

    def test_16_render_confirm_page_html_and_xss_escaping(self) -> None:
        svc = m16.SignedScheduleLinkService(secret_key=secrets.token_bytes(32))
        link = svc.create_link(
            case_id="POL-2026-00507",
            object_id="OBJ-XSS",
            object_name="<script>alert(1)</script> SVJ",
            proposed_term="2026-12-28T09:00:00+01:00",
        )
        ok = svc.handle_click(link["token"], client_ip="198.51.100.1", user_agent="<b>UA</b>")
        html_ok = m16.render_confirm_page_html(ok)
        self.assertIn("HTTP 200 · POTVRZENO", html_ok)
        self.assertNotIn("<script>alert(1)</script>", html_ok)
        self.assertIn("&lt;script&gt;alert(1)&lt;/script&gt;", html_ok)
        self.assertIn("198.51.100.1", html_ok)

        replay = svc.handle_click(link["token"], client_ip="198.51.100.1", user_agent="UA")
        html_410 = m16.render_confirm_page_html(replay)
        self.assertIn("HTTP 410 · TOKEN_USED", html_410)

    def test_17_render_quote_page_html_and_xss_escaping(self) -> None:
        quote = self.quote_svc.build_quote(
            case_id="POL-2026-00508",
            client_name="<img src=x onerror=alert(1)> Klient",
            object_name="Objekt Alfa",
        )
        sel = self.quote_svc.select_variant(
            quote,
            "ELEKTRO_SPRAVA_MRR",
            client_contact={"name": "Klient", "email": "klient@example.com"},
        )
        html_quote = m16.render_quote_page_html(quote, selection_result=sel)
        self.assertIn("Základ", html_quote)
        self.assertIn("Standard", html_quote)
        self.assertIn("Elektro Správa MRR", html_quote)
        self.assertIn("Návrh předán do schvalování Decisions", html_quote)
        self.assertNotIn("<img src=x onerror=alert(1)>", html_quote)
        self.assertIn("&lt;img src=x onerror=alert(1)&gt;", html_quote)

    def test_18_cli_demo_dod_json_and_permissions(self) -> None:
        self.assertTrue(os.access(PROD_PY, os.X_OK), "polarita_jednoklik_nabidky.py musí být spustitelný (+x).")
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = m16.main(["--demo-dod", "--json"])
        self.assertEqual(rc, 0)
        payload = json.loads(buf.getvalue())
        self.assertEqual(payload["step"], "M-16")
        self.assertEqual(payload["release"], "Polarita-3.35")
        self.assertTrue(payload["dod_passed"])
        self.assertTrue(all(payload["dod_checks"].values()))
        self.assertEqual(payload["confirm_result"]["http_status"], 200)
        self.assertEqual(payload["replay_result"]["http_status"], 410)
        self.assertEqual(payload["expired_result"]["http_status"], 410)
        self.assertEqual(payload["tampered_result"]["http_status"], 403)
        self.assertEqual(payload["selection_result"]["decisions_proposal"]["status"], "pending")
        self.assertTrue(payload["selection_result"]["decisions_proposal"]["mutation_confirm"])
        self.assertEqual(payload["selection_result"]["esign_bridge_handoff"]["state"], "DRAFT")

    def test_19_security_regressions_contacts_headers_token_hidden_and_proxy_ip(self) -> None:
        quote_svc = m16.MultiTierQuoteService(offer_date=date(2026, 12, 10))
        quote = quote_svc.build_quote(
            case_id="POL-2026-00599",
            client_name="SVJ Testová 9",
            object_name="SVJ Testová 9",
        )
        quote_html = m16.render_quote_page_html(quote)
        self.assertIn("name='contact_name'", quote_html)
        self.assertIn("name='contact_email'", quote_html)
        self.assertIn("name='contact_phone'", quote_html)
        self.assertNotIn("vybor@klient.example", quote_html)

        svc = m16.SignedScheduleLinkService(secret_key=secrets.token_bytes(32))
        resched_link = svc.create_link(
            case_id="POL-2026-00599",
            object_id="OBJ-599",
            object_name="SVJ Testová 9",
            proposed_term="2026-12-28T09:00:00+01:00",
            action="reschedule",
            offered_slots=["2026-12-29T10:00:00+01:00"],
        )

        handler_cls = m16.create_http_handler(
            svc,
            quote_svc,
            quotes_by_id={quote["quote_id"]: quote},
        )
        server = ThreadingHTTPServer(("127.0.0.1", 0), handler_cls)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            # 1. Bezpečnostní hlavičky + token v hidden inputu místo action query stringu
            resched_url = f"http://127.0.0.1:{port}/terminy/preplanovat?{urlencode({'token': resched_link['token']})}"
            with urlopen(Request(resched_url)) as resp:
                self.assertEqual(resp.headers.get("X-Content-Type-Options"), "nosniff")
                self.assertEqual(resp.headers.get("X-Frame-Options"), "DENY")
                self.assertIn("frame-ancestors 'none'", resp.headers.get("Content-Security-Policy", ""))
                body_html = resp.read().decode("utf-8")
                self.assertIn("<input type='hidden' name='token'", body_html)
                self.assertIn("action='/terminy/preplanovat'", body_html)

            # 2. X-Forwarded-For je při trust_proxy=False ignorováno (client_ip zůstane 127.0.0.1)
            conf_link = svc.create_link(
                case_id="POL-2026-00598",
                object_id="OBJ-598",
                object_name="SVJ Testová 8",
                proposed_term="2026-12-28T09:00:00+01:00",
            )
            conf_url = f"http://127.0.0.1:{port}/terminy/potvrdit?{urlencode({'token': conf_link['token'], 'format': 'json'})}"
            with urlopen(Request(conf_url, headers={"X-Forwarded-For": "203.0.113.99"})) as resp:
                conf_json = json.loads(resp.read().decode("utf-8"))
                self.assertEqual(conf_json["evidence"]["client_ip"], "127.0.0.1")

            # 3. Chybějící contact_email, neplatný JSON, neplatný variant_code a nečíselný Content-Length -> 400
            for body_bytes, hdrs in (
                (
                    json.dumps({"quote_id": quote["quote_id"], "variant_code": "ZAKLAD", "contact_name": "X"}).encode("utf-8"),
                    {"Content-Type": "application/json"},
                ),
                (
                    b"{not-valid-json",
                    {"Content-Type": "application/json"},
                ),
                (
                    json.dumps(
                        {
                            "quote_id": quote["quote_id"],
                            "variant_code": "NEEXISTUJE",
                            "contact_name": "Jan",
                            "contact_email": "jan@svj.cz",
                        }
                    ).encode("utf-8"),
                    {"Content-Type": "application/json"},
                ),
                (
                    b"{}",
                    {"Content-Type": "application/json", "Content-Length": "abc"},
                ),
            ):
                req = Request(
                    f"http://127.0.0.1:{port}/nabidky/vyber",
                    data=body_bytes,
                    headers=hdrs,
                    method="POST",
                )
                with self.assertRaises(HTTPError) as http_err:
                    urlopen(req)
                self.assertEqual(http_err.exception.code, 400)
                http_err.exception.close()
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)


if __name__ == "__main__":
    unittest.main()
