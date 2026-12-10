#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Jednotkové testy (unittest, stdlib) pro krok M-19:
`ai` OCR přijatých faktur, kontrola PSČ/IČO, `ADIS` a 4-eyes schvalování pro `ORG-UOL` (`Polarita-4.8`).

Testovaný modul:
  - nasazeni/produkce/polarita_ocr_faktur.py
"""

from __future__ import annotations

from contextlib import redirect_stdout
import copy
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import importlib.util
import io
import json
import os
from pathlib import Path
import socket
import sys
import tempfile
import threading
import unittest
import xml.etree.ElementTree as ET
import zlib

ROOT = Path(__file__).resolve().parents[1]
PROD_PY = ROOT / "nasazeni" / "produkce" / "polarita_ocr_faktur.py"


def _load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Nelze načíst modul z {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


m19 = _load_module("polarita_ocr_faktur", PROD_PY)


class TestM19OcrFaktur(unittest.TestCase):
    """Testy deterministického OCR extraktoru, tvrdých pojistek a 4-eyes workflow."""

    def setUp(self) -> None:
        self.adis = m19.build_demo_adis_client()
        self.sample0 = copy.deepcopy(m19.SAMPLE_20_INVOICES[0])
        self.extracted0 = m19.extract_invoice_fields(self.sample0["ocr_document"])
        self.now_fixed = datetime(2026, 12, 10, 9, 15, 0, tzinfo=timezone.utc)

    def test_01_20_sample_invoices_accuracy_above_98_pct_and_all_pass(self) -> None:
        total_fields = 0
        matched_fields = 0
        for sample in m19.SAMPLE_20_INVOICES:
            gt = sample["ground_truth"]
            extracted = m19.extract_invoice_fields(sample["ocr_document"])
            self.assertTrue(extracted["ok"], msg=f"Chybí pole u {gt['cislo_faktury']}: {extracted['missing_fields']}")
            for fname in m19.MANDATORY_FIELDS:
                total_fields += 1
                self.assertIn(fname, extracted["source_bbox"], msg=f"Chybí source_bbox pro {fname}")
                if m19._compare_field_value(fname, extracted["fields"].get(fname), gt[fname]):
                    matched_fields += 1
            self.assertEqual(len(extracted["fields"]["polozky"]), len(gt["polozky"]))
            val = m19.validate_invoice_hard_guards(extracted, adis_client=self.adis)
            self.assertTrue(val["ok"], msg=f"Validace selhala pro {gt['cislo_faktury']}: {val}")

        accuracy = (matched_fields / total_fields) * 100.0
        self.assertGreater(accuracy, 98.0)
        self.assertEqual(accuracy, 100.0)

    def test_02_raw_text_ocr_extraction_with_source_bbox(self) -> None:
        sup_ico = "25678914"
        sup_dic = f"CZ{sup_ico}"
        raw_invoice = "\n".join([
            "Daňový doklad č.: FV-2026-8801",
            "Variabilní symbol: 20268801",
            "Dodavatel: Kabelové Rozvody s.r.o.",
            f"IČO: {sup_ico}",
            f"DIČ: {sup_dic}",
            "Bankovní účet: 000019-0012345601/0100",
            "Odběratel: Polarita s.r.o.",
            "Na Folimance 2155/15, 120 00 Praha 2",
            "IČO: 14180324",
            "DIČ: CZ14180324",
            "Datum vystavení: 1. 12. 2026",
            "DUZP: 01.12.2026",
            "Datum splatnosti: 15.12.2026",
            "Položka | Množství | Cena/j | DPH | Bez DPH | DPH | S DPH",
            "Svodič přepětí T1+T2 | 2 ks | 2 500,00 | 21 % | 5 000,00 | 1 050,00 | 6 050,00",
            "Celkem bez DPH: 5 000,00 Kč",
            "DPH celkem: 1 050,00 Kč",
            "Celkem s DPH: 6 050,00 Kč",
        ])
        res = m19.extract_invoice_fields(raw_invoice)
        self.assertTrue(res["ok"], msg=res["missing_fields"])
        f = res["fields"]
        self.assertEqual(f["cislo_faktury"], "FV-2026-8801")
        self.assertEqual(f["vs"], "20268801")
        self.assertEqual(f["dodavatel_ucet"], "19-12345601/0100")
        self.assertEqual(f["odberatel_psc"], "12000")
        self.assertEqual(f["datum_vystaveni"], "2026-12-01")
        self.assertEqual(f["duzp"], "2026-12-01")
        self.assertEqual(f["datum_splatnosti"], "2026-12-15")
        self.assertEqual(f["celkem_s_dph"], Decimal("6050.00"))
        self.assertEqual(f["mena"], "CZK")
        for key in m19.MANDATORY_FIELDS:
            bbox = res["source_bbox"][key]
            self.assertEqual(bbox["page"], 1)
            self.assertGreater(bbox["w"], 0.0)
            self.assertGreater(bbox["h"], 0.0)

    def test_03_block_wrong_customer_ico(self) -> None:
        fields = copy.deepcopy(self.extracted0["fields"])
        fields["odberatel_ico"] = "25678914"
        res = m19.validate_invoice_hard_guards(fields, adis_client=self.adis)
        self.assertFalse(res["ok"])
        self.assertEqual(res["http_status"], 422)
        self.assertEqual(res["error_code"], "CHYBNY_ODBERATEL")

    def test_04_block_wrong_customer_dic(self) -> None:
        fields = copy.deepcopy(self.extracted0["fields"])
        fields["odberatel_dic"] = "CZ99999999"
        res = m19.validate_invoice_hard_guards(fields, adis_client=self.adis)
        self.assertFalse(res["ok"])
        self.assertEqual(res["http_status"], 422)
        self.assertEqual(res["error_code"], "CHYBNY_ODBERATEL")

    def test_05_block_wrong_customer_psc_and_personal_name(self) -> None:
        fields = copy.deepcopy(self.extracted0["fields"])
        fields["odberatel_psc"] = "110 00"
        res = m19.validate_invoice_hard_guards(fields, adis_client=self.adis)
        self.assertFalse(res["ok"])
        self.assertEqual(res["http_status"], 422)
        self.assertEqual(res["error_code"], "CHYBNY_ODBERATEL")

        personal = copy.deepcopy(self.extracted0["fields"])
        personal["odberatel_nazev"] = "Václav Šercl"
        res_personal = m19.validate_invoice_hard_guards(personal, adis_client=self.adis)
        self.assertFalse(res_personal["ok"])
        self.assertEqual(res_personal["http_status"], 422)
        self.assertEqual(res_personal["error_code"], "CHYBNY_ODBERATEL")

    def test_06_czech_ico_modulo_11_validation(self) -> None:
        self.assertTrue(m19.validate_czech_ico("14180324"))
        self.assertTrue(m19.validate_czech_ico("25678914"))
        self.assertFalse(m19.validate_czech_ico("25678915"))
        self.assertFalse(m19.validate_czech_ico("1234567"))

        fields = copy.deepcopy(self.extracted0["fields"])
        fields["dodavatel_ico"] = "25678915"
        fields["dodavatel_dic"] = "CZ25678915"
        res = m19.validate_invoice_hard_guards(fields, adis_client=self.adis)
        self.assertFalse(res["ok"])
        self.assertEqual(res["http_status"], 422)
        self.assertEqual(res["error_code"], "CHYBNE_ICO_DODAVATELE")

    def test_07_block_unreliable_vat_payer_in_adis(self) -> None:
        bad_adis = m19.build_demo_adis_client()
        bad_adis.register_record(
            dic=self.extracted0["fields"]["dodavatel_dic"],
            ico=self.extracted0["fields"]["dodavatel_ico"],
            nespolehlivy_platce=True,
            zverejnene_ucty=[self.extracted0["fields"]["dodavatel_ucet"]],
            checked_at_utc=datetime.now(timezone.utc).isoformat(),
        )
        res = m19.validate_invoice_hard_guards(self.extracted0, adis_client=bad_adis)
        self.assertFalse(res["ok"])
        self.assertEqual(res["http_status"], 422)
        self.assertEqual(res["error_code"], "ADIS_NESPOLEHLIVY_PLATCE")

    def test_08_block_unpublished_bank_account_over_limit_and_fail_closed(self) -> None:
        unpub_adis = m19.build_demo_adis_client()
        unpub_adis.register_record(
            dic=self.extracted0["fields"]["dodavatel_dic"],
            ico=self.extracted0["fields"]["dodavatel_ico"],
            nespolehlivy_platce=False,
            zverejnene_ucty=["77777777/0800"],
            checked_at_utc=datetime.now(timezone.utc).isoformat(),
        )
        over_limit = copy.deepcopy(self.extracted0["fields"])
        over_limit["celkem_bez_dph"] = Decimal("500000.00")
        over_limit["dph_celkem"] = Decimal("105000.00")
        over_limit["celkem_s_dph"] = Decimal("605000.00")
        over_limit["polozky"] = [{
            "nazev": "Rozvodna 22kV",
            "mnozstvi": Decimal("1"),
            "jednotka": "ks",
            "cena_za_jednotku": Decimal("500000.00"),
            "sazba_dph": Decimal("21"),
            "celkem_bez_dph": Decimal("500000.00"),
            "dph": Decimal("105000.00"),
            "celkem_s_dph": Decimal("605000.00"),
        }]
        res_over = m19.validate_invoice_hard_guards(over_limit, adis_client=unpub_adis)
        self.assertFalse(res_over["ok"])
        self.assertEqual(res_over["http_status"], 422)
        self.assertEqual(res_over["error_code"], "ADIS_NEZVEREJNENY_UCET")

        # Pod zákonným limitem v přísném režimu také zablokuje; v běžném režimu dá varování.
        res_strict = m19.validate_invoice_hard_guards(
            self.extracted0,
            adis_client=unpub_adis,
            strict_unpublished_account=True,
        )
        self.assertFalse(res_strict["ok"])
        self.assertEqual(res_strict["error_code"], "ADIS_NEZVEREJNENY_UCET")

        # Neznámý subjekt v ADIS = fail-closed.
        empty_adis = m19.LocalAdisRegistryClient()
        res_unknown = m19.validate_invoice_hard_guards(self.extracted0, adis_client=empty_adis)
        self.assertFalse(res_unknown["ok"])
        self.assertEqual(res_unknown["http_status"], 422)
        self.assertEqual(res_unknown["error_code"], "ADIS_NEDOSTUPNY")

    def test_09_arithmetic_mismatch_blocked_with_decimal(self) -> None:
        bad_sum = copy.deepcopy(self.extracted0["fields"])
        bad_sum["celkem_s_dph"] = Decimal("9999.99")
        res = m19.validate_invoice_hard_guards(bad_sum, adis_client=self.adis)
        self.assertFalse(res["ok"])
        self.assertEqual(res["http_status"], 422)
        self.assertEqual(res["error_code"], "CHYBA_ARITMETIKY")

        bad_lines = copy.deepcopy(self.extracted0["fields"])
        bad_lines["celkem_bez_dph"] = Decimal("2451.00")
        bad_lines["celkem_s_dph"] = Decimal("2965.50")
        res2 = m19.validate_invoice_hard_guards(bad_lines, adis_client=self.adis)
        self.assertFalse(res2["ok"])
        self.assertEqual(res2["http_status"], 422)
        self.assertEqual(res2["error_code"], "CHYBA_ARITMETIKY")

    def test_10_two_stage_approval_separates_substantive_and_cashflow(self) -> None:
        wf = m19.InvoiceApprovalWorkflow(adis_client=self.adis, now_fn=lambda: self.now_fixed)
        rec = wf.register_invoice(self.sample0["ocr_document"], case_id="POL-2026-00510")
        inv_id = rec["invoice_id"]

        sub_res = wf.set_substantive_approval(inv_id, decision="schvalit_k_uhrade", actor_id="3601")
        self.assertTrue(sub_res["ok"])
        self.assertEqual(sub_res["substantive_status"], "schvalit_k_uhrade")
        self.assertEqual(sub_res["liquidity_status"], "neposouzeno")

        liq_defer = wf.set_liquidity_decision(
            inv_id,
            decision="odlozit_kvuli_cashflow",
            actor_id="3601",
            deferred_until="2026-12-28",
            note="Čekání na inkaso zálohy",
        )
        self.assertTrue(liq_defer["ok"])
        self.assertEqual(liq_defer["substantive_status"], "schvalit_k_uhrade")
        self.assertEqual(liq_defer["liquidity_status"], "odlozit_kvuli_cashflow")
        self.assertEqual(liq_defer["deferred_until"], "2026-12-28")

        # Když je likvidita odložena, návrh úhrady do Decisions je zadržen.
        held = wf.propose_payment_to_decisions(inv_id, actor_id="3601")
        self.assertFalse(held["ok"])
        self.assertEqual(held["http_status"], 409)
        self.assertEqual(held["error_code"], "CASHFLOW_ODLOZENO")
        self.assertFalse(held["payment_executed"])

        # Uvolnění likvidity povolí návrh do Decisions bez nutnosti opakovat věcné schválení.
        liq_rel = wf.set_liquidity_decision(inv_id, decision="uvolnit_k_uhrade", actor_id="3601")
        self.assertTrue(liq_rel["ok"])
        self.assertEqual(liq_rel["substantive_status"], "schvalit_k_uhrade")
        prop = wf.propose_payment_to_decisions(inv_id, actor_id="3601")
        self.assertTrue(prop["ok"])
        self.assertFalse(prop["payment_executed"])

    def test_11_uol_xml_export_valid_utf8_isdoc_and_sha256(self) -> None:
        val = m19.validate_invoice_hard_guards(self.extracted0, adis_client=self.adis)
        self.assertTrue(val["ok"])
        out = m19.export_uol_xml(self.extracted0, validation_result=val, prepared_by="3601")
        self.assertTrue(out["ok"])
        self.assertTrue(out["xml_valid"])
        self.assertEqual(out["target_org"], "ORG-UOL")
        self.assertEqual(out["prepared_by"], "3601")
        self.assertFalse(out["payment_executed"])
        self.assertEqual(len(out["sha256"]), 64)

        root = ET.fromstring(out["xml"].encode("utf-8"))
        ns = {"isdoc": m19.ISDOC_NAMESPACE}
        self.assertEqual(root.findtext("isdoc:ID", namespaces=ns), "FA-2026-0101")
        self.assertEqual(root.findtext("isdoc:AccountingCustomerParty/isdoc:Party/isdoc:PartyIdentification/isdoc:ID", namespaces=ns), "14180324")
        self.assertEqual(root.findtext("isdoc:LegalMonetaryTotal/isdoc:PayableAmount", namespaces=ns), "2964.50")

    def test_12_blocked_invoice_refuses_uol_xml_export_and_workflow_approval(self) -> None:
        bad = copy.deepcopy(self.extracted0["fields"])
        bad["odberatel_psc"] = "99999"
        with self.assertRaises(ValueError):
            m19.export_uol_xml(bad, adis_client=self.adis)

        wf = m19.InvoiceApprovalWorkflow(adis_client=self.adis)
        rec = wf.register_invoice(bad)
        self.assertTrue(rec["blocked"])
        res_sub = wf.set_substantive_approval(rec["invoice_id"], decision="schvalit_k_uhrade", actor_id="3601")
        self.assertFalse(res_sub["ok"])
        self.assertEqual(res_sub["http_status"], 422)
        res_xml = wf.prepare_uol_handover(rec["invoice_id"], actor_id="3601")
        self.assertFalse(res_xml["ok"])
        self.assertEqual(res_xml["http_status"], 422)

    def test_13_role_3601_forbidden_from_direct_payment_execution(self) -> None:
        wf = m19.InvoiceApprovalWorkflow(adis_client=self.adis, now_fn=lambda: self.now_fixed)
        rec = wf.register_invoice(self.sample0["ocr_document"])
        inv_id = rec["invoice_id"]
        res = wf.execute_direct_payment(inv_id, actor_id="3601")
        self.assertFalse(res["ok"])
        self.assertEqual(res["http_status"], 403)
        self.assertEqual(res["error_code"], "FORBIDDEN_DIRECT_PAYMENT")
        self.assertFalse(res["payment_executed"])
        self.assertFalse(rec["payment_executed"])

    def test_14_decisions_proposal_for_1001_mutation_confirm_pending(self) -> None:
        captured: list[dict] = []
        wf = m19.InvoiceApprovalWorkflow(
            adis_client=self.adis,
            submit_decisions_fn=lambda p: captured.append(dict(p)) or {"accepted": True},
            now_fn=lambda: self.now_fixed,
        )
        rec = wf.register_invoice(self.sample0["ocr_document"], case_id="POL-2026-00520")
        inv_id = rec["invoice_id"]
        wf.set_substantive_approval(inv_id, decision="schvalit_k_uhrade", actor_id="3601")
        wf.set_liquidity_decision(inv_id, decision="uvolnit_k_uhrade", actor_id="3601")
        handover = wf.prepare_uol_handover(inv_id, actor_id="3601")
        self.assertTrue(handover["ok"])

        prop_res = wf.propose_payment_to_decisions(inv_id, actor_id="3601", submit_to_decisions=True)
        self.assertTrue(prop_res["ok"])
        self.assertFalse(prop_res["payment_executed"])
        self.assertEqual(len(captured), 1)
        proposal = prop_res["decisions_proposal"]
        self.assertEqual(proposal["approver"], "1001")
        self.assertEqual(proposal["prepared_by"], "3601")
        self.assertTrue(proposal["mutation_confirm"])
        self.assertEqual(proposal["status"], "pending")
        self.assertFalse(proposal["payment_executed"])
        self.assertEqual(proposal["uol_xml_sha256"], handover["uol_handover"]["sha256"])

    def test_15_side_by_side_html_review_contains_bboxes_and_escapes_xss(self) -> None:
        wf = m19.InvoiceApprovalWorkflow(adis_client=self.adis)
        malicious = copy.deepcopy(self.extracted0)
        malicious["fields"]["polozky"][0]["nazev"] = '<script>alert("xss")</script> Kabel'
        val = m19.validate_invoice_hard_guards(malicious, adis_client=self.adis)
        rec = wf.register_invoice(malicious)
        html_doc = m19.render_invoice_review_html(malicious, validation_result=val, workflow_record=rec)
        self.assertIn('class="pdf-canvas"', html_doc)
        self.assertIn('data-field="odberatel_ico"', html_doc)
        self.assertIn('data-field="dodavatel_ucet"', html_doc)
        self.assertIn("ORG-UOL", html_doc)
        self.assertIn("1001", html_doc)
        self.assertNotIn("<script>alert", html_doc)
        self.assertIn("&lt;script&gt;alert", html_doc)

    def test_16_cli_demo_20_invoices_json(self) -> None:
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = m19.main(["--demo-20-invoices", "--json"])
        self.assertEqual(rc, 0)
        payload = json.loads(buf.getvalue())
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["invoices_total"], 20)
        self.assertEqual(payload["passed_validation"], 20)
        self.assertGreater(payload["mandatory_fields_accuracy_pct"], 98.0)
        self.assertEqual(payload["negative_guards"]["wrong_customer"]["error_code"], "CHYBNY_ODBERATEL")
        self.assertEqual(payload["negative_guards"]["unreliable_vat_payer"]["error_code"], "ADIS_NESPOLEHLIVY_PLATCE")
        self.assertEqual(payload["negative_guards"]["unpublished_account_over_limit"]["error_code"], "ADIS_NEZVEREJNENY_UCET")
        self.assertTrue(payload["workflow_4eyes"]["uol_xml_valid"])
        self.assertEqual(payload["workflow_4eyes"]["direct_payment_blocked"]["error_code"], "FORBIDDEN_DIRECT_PAYMENT")
        self.assertTrue(payload["workflow_4eyes"]["decisions_proposal"]["mutation_confirm"])
        self.assertEqual(payload["workflow_4eyes"]["decisions_proposal"]["status"], "pending")

    def test_17_normalized_bank_account_matching_in_adis(self) -> None:
        self.assertEqual(m19.normalize_bank_account("000019-0012345601/0100"), "19-12345601/0100")
        self.assertEqual(m19.normalize_bank_account("000210456789/0800"), "210456789/0800")
        fields = copy.deepcopy(self.extracted0["fields"])
        fields["dodavatel_ucet"] = "000019-0012345601/0100"
        res = m19.check_adis_reliability(fields, adis_client=self.adis)
        self.assertTrue(res["ok"])
        self.assertTrue(res["ucet_zverejnen"])

    def test_18_brana_sock_submit_decisions_contract_and_error_handling(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            sock_path = Path(tmpdir) / "brana.sock"
            received: list[dict] = []
            responses = iter([
                {"ok": True, "data": {"submitted_to_decisions": True, "approval_id": "DEC-1"}},
                {"ok": False, "error": "FORBIDDEN"},
            ])

            srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            srv.bind(str(sock_path))
            srv.listen(4)

            def _serve() -> None:
                for _ in range(2):
                    conn, _ = srv.accept()
                    with conn:
                        data = conn.recv(65536).decode("utf-8").strip()
                        received.append(json.loads(data))
                        resp = next(responses)
                        conn.sendall((json.dumps(resp) + "\n").encode("utf-8"))

            t = threading.Thread(target=_serve, daemon=True)
            t.start()

            proposal = {
                "proposal_id": "DEC-M19-TEST",
                "case_id": "POL-2026-00520",
                "invoice_id": "FA-2026-0101",
                "prepared_by": "3601",
                "approver": "1001",
                "title": "Příkaz k úhradě faktury FA-2026-0101",
                "diff": {"celkem_s_dph": "2964.50"},
            }
            res = m19._default_submit_decisions(proposal, brana_sock=sock_path)
            self.assertEqual(res["agent_id"], "3602")
            self.assertEqual(res["action"], "spisy.propose_stream_note")
            self.assertEqual(res["prepared_by_pid"], "3601")
            self.assertEqual(res["approver_pid"], "1001")
            self.assertEqual(received[0]["agent_id"], "3602")
            self.assertEqual(received[0]["app"], "spisy")
            self.assertEqual(received[0]["action"], "propose_stream_note")
            self.assertEqual(received[0]["args"]["prepared_by_pid"], "3601")
            self.assertEqual(received[0]["args"]["approver_pid"], "1001")
            self.assertEqual(received[0]["args"]["zdroj"], "faktura")
            self.assertFalse(received[0]["args"]["validate_only"])

            with self.assertRaises(RuntimeError):
                m19._default_submit_decisions(proposal, brana_sock=sock_path)

            t.join(timeout=2.0)
            srv.close()

    def test_19_czech_decimal_quantity_xml_sanitization_and_duplicate_invoice_guard(self) -> None:
        self.assertEqual(m19.parse_czech_decimal("1.250"), Decimal("1250.00"))
        self.assertEqual(m19.parse_czech_decimal("1.25"), Decimal("1.25"))
        self.assertEqual(m19.parse_czech_decimal("0.125"), Decimal("0.13"))
        self.assertEqual(m19.parse_czech_quantity("1.000,5"), Decimal("1000.5"))

        dirty = copy.deepcopy(self.extracted0)
        dirty["fields"]["dodavatel_nazev"] = "Dodavatel\x00\x07\x0b s.r.o."
        dirty["fields"]["polozky"][0]["nazev"] = "Kabel\x0c\x1f CYKY"
        val = m19.validate_invoice_hard_guards(dirty, adis_client=self.adis)
        self.assertTrue(val["ok"])
        xml_res = m19.export_uol_xml(dirty, validation_result=val)
        self.assertTrue(xml_res["xml_valid"])
        self.assertNotIn("\x00", xml_res["xml"])
        self.assertNotIn("\x07", xml_res["xml"])
        self.assertNotIn("\x1f", xml_res["xml"])

        wf = m19.InvoiceApprovalWorkflow(adis_client=self.adis, now_fn=lambda: self.now_fixed)
        wf.register_invoice(self.sample0["ocr_document"], case_id="POL-2026-00530")
        with self.assertRaises(ValueError):
            wf.register_invoice(self.sample0["ocr_document"], case_id="POL-2026-00531")

    def test_20_tounicode_cmap_pdf_extraction_and_proforma_separation(self) -> None:
        # Sestavíme PDF s /ToUnicode CMap (2-bajtové glyph ID -> UTF-16BE české znaky) + FlateDecode
        sup_ico = "24840572"
        sup_dic = f"CZ{sup_ico}"
        lines = [
            "Faktura - daňový doklad 2026026081",
            "Variabilní symbol: 2026026081",
            "Dodavatel: UOL Účetnictví Praha s.r.o.",
            f"IČO: {sup_ico}",
            f"DIČ: {sup_dic}",
            "Bankovní účet: 2900915491/2010",
            "Odběratel: Polarita s.r.o.",
            "Na Folimance 2155/15, 120 00 Praha 2",
            "IČO: 14180324",
            "DIČ: CZ14180324",
            "Vystavení: 01.12.2026",
            "DUZP: 01.12.2026",
            "Splatnost: 11.12.2026",
            "Kód | Název | Množství | Cena za MJ bez DPH | Celkem bez DPH | Sazba DPH | Celkem za položku",
            "us | Účetní služby | 1,000 j | 3 500,00 | 3 500,00 | 21 % | 4 235,00",
            "Sazba DPH | Základ daně | DPH | CELKEM K ÚHRADĚ",
            "4 235,00 CZK",
            "21 % | 3 500,00 | 735,00",
        ]
        # Přiřadíme každému unikátnímu znaku vlastní 2-bajtové CID (od 0x0010)
        uniq_chars = sorted({ch for ln in lines for ch in ln})
        char_to_cid = {ch: 0x0010 + idx for idx, ch in enumerate(uniq_chars)}
        bfchar_rows = [
            f"<{cid:04X}> <{ch.encode('utf-16-be').hex().upper()}>"
            for ch, cid in char_to_cid.items()
        ]
        cmap_raw = (
            "/CIDInit /ProcSet findresource begin\n12 dict begin begincmap\n"
            f"{len(bfchar_rows)} beginbfchar\n" + "\n".join(bfchar_rows) + "\nendbfchar\nendcmap\n"
        ).encode("ascii")
        cmap_z = zlib.compress(cmap_raw)

        stream_ops = [b"BT", b"/F1 11 Tf", b"40 790 Td", b"16 TL"]
        for i, ln in enumerate(lines):
            if i > 0:
                stream_ops.append(b"T*")
            hex_cids = "".join(f"{char_to_cid[c]:04X}" for c in ln).encode("ascii")
            stream_ops.append(b"<" + hex_cids + b"> Tj")
        stream_ops.append(b"ET")
        content_z = zlib.compress(b"\n".join(stream_ops))

        pdf_bytes = (
            b"%PDF-1.4\n"
            b"1 0 obj\n<< /Type /Catalog /Pages 2 0 R >>\nendobj\n"
            b"2 0 obj\n<< /Type /Pages /Kids [3 0 R] /Count 1 >>\nendobj\n"
            b"3 0 obj\n<< /Type /Page /Parent 2 0 R /MediaBox [0 0 595 842] /Resources << /Font << /F1 4 0 R >> >> /Contents 6 0 R >>\nendobj\n"
            b"4 0 obj\n<< /Type /Font /Subtype /Type0 /BaseFont /TestCID /ToUnicode 5 0 R >>\nendobj\n"
            b"5 0 obj\n<< /Filter /FlateDecode /Length " + str(len(cmap_z)).encode() + b" >>\nstream\n" + cmap_z + b"\nendstream\nendobj\n"
            b"6 0 obj\n<< /Filter /FlateDecode /Length " + str(len(content_z)).encode() + b" >>\nstream\n" + content_z + b"\nendstream\nendobj\n"
            b"%%EOF\n"
        )

        ocr_doc = m19.extract_pdf_ocr_document(pdf_bytes)
        ext = m19.extract_invoice_fields(ocr_doc)
        self.assertTrue(ext["ok"], msg=ext["missing_fields"])
        self.assertEqual(ext["fields"]["cislo_faktury"], "2026026081")
        self.assertEqual(ext["fields"]["dodavatel_ico"], sup_ico)
        self.assertEqual(ext["fields"]["dodavatel_ucet"], "2900915491/2010")
        self.assertEqual(ext["fields"]["celkem_bez_dph"], Decimal("3500.00"))
        self.assertEqual(ext["fields"]["dph_celkem"], Decimal("735.00"))
        self.assertEqual(ext["fields"]["celkem_s_dph"], Decimal("4235.00"))
        self.assertFalse(ext["fields"]["is_proforma"])

        # Proforma se NESMÍ tvářit jako řádný daňový doklad (allow_proforma=False -> 422 PROFORMA_NENI_DANOVY_DOKLAD)
        proforma_ico = "01578286"
        proforma_dic = f"CZ{proforma_ico}"
        proforma_txt = "\n".join([
            "Zálohová faktura č. P202600026",
            "VS: 2026567969",
            "Nejedná se o daňový doklad.",
            "Dodavatel: Asociace energetických specialistů, z.s.",
            f"IČ: {proforma_ico}",
            f"DIČ: {proforma_dic}",
            "Číslo účtu: 2200405765 / 2010",
            "Odběratel: Polarita s.r.o.",
            "Na Folimance 2155/15, 12000 Praha 2",
            "IČO: 14180324",
            "DIČ: CZ14180324",
            "Datum vystavení: 02.12.2026",
            "Datum splatnosti: 22.01.2027",
            "Položka | Množství | Cena/j | DPH | Bez DPH | DPH | S DPH",
            "Přidružené členství | 1 ks | 2 000,00 | 0 % | 2 000,00 | 0,00 | 2 000,00",
            "Celkem bez DPH: 2 000 Kč",
            "DPH celkem: 0 Kč",
            "Celkem k úhradě: 2 000 Kč",
        ])
        ext_prof = m19.extract_invoice_fields(proforma_txt)
        self.assertTrue(ext_prof["fields"]["is_proforma"])
        prof_adis = m19.LocalAdisRegistryClient()
        prof_adis.register_record(
            dic=proforma_dic,
            ico=proforma_ico,
            nespolehlivy_platce=False,
            zverejnene_ucty=["2200405765/2010"],
            checked_at_utc=datetime.now(timezone.utc).isoformat(),
        )

        val_strict = m19.validate_invoice_hard_guards(ext_prof, adis_client=prof_adis, allow_proforma=False)
        self.assertFalse(val_strict["ok"])
        self.assertEqual(val_strict["error_code"], "PROFORMA_NENI_DANOVY_DOKLAD")

        val_prof_ok = m19.validate_invoice_hard_guards(ext_prof, adis_client=prof_adis, allow_proforma=True)
        self.assertTrue(val_prof_ok["ok"], msg=val_prof_ok)
        self.assertTrue(val_prof_ok["is_proforma"])
        xml_prof = m19.export_uol_xml(ext_prof, validation_result=val_prof_ok)
        root = ET.fromstring(xml_prof["xml"].encode("utf-8"))
        ns = {"isdoc": m19.ISDOC_NAMESPACE}
        self.assertEqual(root.findtext("isdoc:DocumentType", namespaces=ns), "4")
        self.assertEqual(root.findtext("isdoc:VATApplicable", namespaces=ns), "false")

    def test_21_live_adis_soap_client_and_trusted_suppliers_json(self) -> None:
        sup_ico = "24840572"
        sup_dic = f"CZ{sup_ico}"
        soap_ok = (
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<soapenv:Envelope xmlns:soapenv="http://schemas.xmlsoap.org/soap/envelope/">'
            '<soapenv:Body><StatusNespolehlivyPlatceRozsirenyResponse xmlns="http://adis.mfcr.cz/rozhraniCRPDPH/">'
            '<status statusCode="0" statusText="OK"/>'
            f'<statusPlatceDPH dic="{sup_ico}" nespolehlivyPlatce="NE">'
            '<zverejneneUcty><ucet><standardniUcet cislo="2900915491" kodBanky="2010"/></ucet></zverejneneUcty>'
            '</statusPlatceDPH></StatusNespolehlivyPlatceRozsirenyResponse></soapenv:Body></soapenv:Envelope>'
        ).encode("utf-8")
        soap_unreliable = soap_ok.replace(b'nespolehlivyPlatce="NE"', b'nespolehlivyPlatce="ANO"')

        live_ok = m19.LiveAdisSoapClient(http_opener=lambda req, timeout: soap_ok)
        rec_ok = live_ok.lookup(dic=sup_dic, ico=sup_ico, account="2900915491/2010")
        self.assertIsNotNone(rec_ok)
        self.assertFalse(rec_ok["nespolehlivy_platce"])
        self.assertTrue(rec_ok["ucet_zverejnen"])

        live_bad = m19.LiveAdisSoapClient(http_opener=lambda req, timeout: soap_unreliable)
        bad_fields = copy.deepcopy(self.extracted0["fields"])
        bad_fields["dodavatel_ico"] = sup_ico
        bad_fields["dodavatel_dic"] = sup_dic
        bad_fields["dodavatel_ucet"] = "2900915491/2010"
        val_bad = m19.validate_invoice_hard_guards(bad_fields, adis_client=live_bad)
        self.assertFalse(val_bad["ok"])
        self.assertEqual(val_bad["error_code"], "ADIS_NESPOLEHLIVY_PLATCE")

        # Výpadek sítě -> fail-closed ADIS_NEDOSTUPNY
        def _fail_net(_req, _timeout):
            raise OSError("timeout")

        live_err = m19.LiveAdisSoapClient(http_opener=_fail_net)
        val_err = m19.validate_invoice_hard_guards(bad_fields, adis_client=live_err)
        self.assertFalse(val_err["ok"])
        self.assertEqual(val_err["error_code"], "ADIS_NEDOSTUPNY")

        # Načtení důvěryhodných dodavatelů z JSON overlay (s platným checked_at_utc)
        now_iso = datetime.now(timezone.utc).isoformat()
        with tempfile.TemporaryDirectory() as tmp:
            jpath = Path(tmp) / "doveryhodni-dodavatele.json"
            jpath.write_text(
                json.dumps({
                    "dodavatele": [{
                        "ico": sup_ico,
                        "dic": sup_dic,
                        "nespolehlivy_platce": False,
                        "zverejnene_ucty": ["2900915491/2010"],
                        "source": "manual_verified",
                        "checked_at_utc": now_iso,
                    }]
                }),
                encoding="utf-8",
            )
            loc = m19.LocalAdisRegistryClient()
            loaded = m19.load_trusted_suppliers_into_client(loc, jpath)
            self.assertEqual(loaded, 1)
            rec = loc.lookup(dic=sup_dic, account="2900915491/2010")
            self.assertTrue(rec["ucet_zverejnen"])
            self.assertEqual(rec["source"], "manual_verified")
            self.assertFalse(rec["expired"])

    def test_22_n18_no_demo_suppliers_in_production_default(self) -> None:
        # Produkční výchozí ADIS nesmí obsahovat ŽÁDNÉ vzorové dodavatele z SAMPLE_20_INVOICES
        with tempfile.TemporaryDirectory() as tmp:
            missing_json = Path(tmp) / "neexistuje.json"
            prod_local = m19._default_adis_client(trusted_suppliers_json=missing_json)
            prod_factory = m19.build_adis_client(
                enable_live_adis=False,
                trusted_suppliers_json=missing_json,
            )
            for sample in m19.SAMPLE_20_INVOICES:
                gt = sample["ground_truth"]
                self.assertIsNone(
                    prod_local.lookup(dic=gt["dodavatel_dic"], ico=gt["dodavatel_ico"], account=gt["dodavatel_ucet"]),
                    msg=f"Demo dodavatel {gt['dodavatel_dic']} unikl do produkčního _default_adis_client!",
                )
                self.assertIsNone(
                    prod_factory.lookup(dic=gt["dodavatel_dic"], ico=gt["dodavatel_ico"], account=gt["dodavatel_ucet"]),
                    msg=f"Demo dodavatel {gt['dodavatel_dic']} unikl do produkčního build_adis_client!",
                )

            # Demo klient je explicitní a označený původem test_fixture
            demo_client = m19.build_demo_adis_client()
            sample_gt = m19.SAMPLE_20_INVOICES[0]["ground_truth"]
            demo_rec = demo_client.lookup(
                dic=sample_gt["dodavatel_dic"],
                ico=sample_gt["dodavatel_ico"],
                account=sample_gt["dodavatel_ucet"],
            )
            self.assertIsNotNone(demo_rec)
            self.assertEqual(demo_rec["source"], "test_fixture")
            self.assertTrue(bool(demo_rec["checked_at_utc"]))

    def test_23_n18_adis_ttl_expiration_forces_live_refresh_or_fail_closed(self) -> None:
        t_now = datetime(2026, 12, 10, 12, 0, 0, tzinfo=timezone.utc)
        t_stale = t_now - timedelta(hours=30)  # > 24h TTL
        sup_ico = "24840572"
        sup_dic = f"CZ{sup_ico}"

        fields = copy.deepcopy(self.extracted0["fields"])
        fields["dodavatel_ico"] = sup_ico
        fields["dodavatel_dic"] = sup_dic
        fields["dodavatel_ucet"] = "2900915491/2010"

        # 1. Expirovaný lokální záznam bez živého klienta -> fail-closed ADIS_EXPIROVANO
        stale_local = m19.LocalAdisRegistryClient(ttl_seconds=86400, now_fn=lambda: t_now)
        stale_local.register_record(
            dic=sup_dic,
            ico=sup_ico,
            nespolehlivy_platce=False,
            zverejnene_ucty=["2900915491/2010"],
            source="manual_verified",
            checked_at_utc=t_stale,
        )
        res_expired = m19.check_adis_reliability(fields, adis_client=stale_local, now_utc=t_now, ttl_seconds=86400)
        self.assertFalse(res_expired["ok"])
        self.assertEqual(res_expired["error_code"], "ADIS_EXPIROVANO")
        self.assertTrue(res_expired["requires_manual_verification"])
        self.assertEqual(res_expired["source"], "manual_verified")
        self.assertEqual(res_expired["checked_at_utc"], t_stale.isoformat())

        # 2. Expirovaný lokální záznam v Hybrid klientu vynutí nový živý SOAP dotaz
        soap_calls = {"count": 0}
        soap_ok = (
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<soapenv:Envelope xmlns:soapenv="http://schemas.xmlsoap.org/soap/envelope/">'
            '<soapenv:Body><StatusNespolehlivyPlatceRozsirenyResponse xmlns="http://adis.mfcr.cz/rozhraniCRPDPH/">'
            '<status statusCode="0" statusText="OK"/>'
            f'<statusPlatceDPH dic="{sup_ico}" nespolehlivyPlatce="NE">'
            '<zverejneneUcty><ucet><standardniUcet cislo="2900915491" kodBanky="2010"/></ucet></zverejneneUcty>'
            '</statusPlatceDPH></StatusNespolehlivyPlatceRozsirenyResponse></soapenv:Body></soapenv:Envelope>'
        ).encode("utf-8")

        def _live_opener(_req, _timeout):
            soap_calls["count"] += 1
            return soap_ok

        live_client = m19.LiveAdisSoapClient(http_opener=_live_opener, ttl_seconds=86400, now_fn=lambda: t_now)
        hybrid = m19.HybridAdisRegistryClient(local_client=stale_local, live_client=live_client, ttl_seconds=86400)
        res_refreshed = m19.check_adis_reliability(fields, adis_client=hybrid, now_utc=t_now, ttl_seconds=86400)
        self.assertTrue(res_refreshed["ok"], msg=res_refreshed)
        self.assertEqual(soap_calls["count"], 1)
        self.assertEqual(res_refreshed["source"], "live_adis_soap")
        self.assertEqual(res_refreshed["checked_at_utc"], t_now.isoformat())

        # 3. Expirovaný lokální záznam + nedostupný živý SOAP -> fail-closed ADIS_EXPIROVANO (nikdy nevěří starému cache!)
        live_down = m19.LiveAdisSoapClient(http_opener=lambda _r, _t: (_ for _ in ()).throw(OSError("offline")))
        hybrid_down = m19.HybridAdisRegistryClient(local_client=stale_local, live_client=live_down, ttl_seconds=86400)
        res_down = m19.check_adis_reliability(fields, adis_client=hybrid_down, now_utc=t_now, ttl_seconds=86400)
        self.assertFalse(res_down["ok"])
        self.assertEqual(res_down["error_code"], "ADIS_EXPIROVANO")
        self.assertTrue(res_down["requires_manual_verification"])

        # 4. Záznam v JSON bez checked_at_utc je považován za expirovaný
        with tempfile.TemporaryDirectory() as tmp:
            jpath = Path(tmp) / "no-ts.json"
            jpath.write_text(
                json.dumps({"dodavatele": [{"ico": sup_ico, "dic": sup_dic, "zverejnene_ucty": ["2900915491/2010"]}]}),
                encoding="utf-8",
            )
            loc_nots = m19.LocalAdisRegistryClient(ttl_seconds=86400, now_fn=lambda: t_now)
            m19.load_trusted_suppliers_into_client(loc_nots, jpath)
            res_nots = m19.check_adis_reliability(fields, adis_client=loc_nots, now_utc=t_now, ttl_seconds=86400)
            self.assertFalse(res_nots["ok"])
            self.assertEqual(res_nots["error_code"], "ADIS_EXPIROVANO")

    def test_24_n18_foreign_currency_fx_conversion_triggers_czk_limit_and_fail_closed(self) -> None:
        unpub_adis = m19.build_demo_adis_client()
        unpub_adis.register_record(
            dic=self.extracted0["fields"]["dodavatel_dic"],
            ico=self.extracted0["fields"]["dodavatel_ico"],
            nespolehlivy_platce=False,
            zverejnene_ucty=["77777777/0800"],
            source="manual_verified",
            checked_at_utc=datetime.now(timezone.utc).isoformat(),
        )

        # 25 000 EUR * 25.00 CZK/EUR = 625 000 CZK > 540 000 CZK -> MUSÍ zablokovat ADIS_NEZVEREJNENY_UCET!
        eur_over = copy.deepcopy(self.extracted0["fields"])
        eur_over["mena"] = "EUR"
        eur_over["celkem_bez_dph"] = Decimal("20661.16")
        eur_over["dph_celkem"] = Decimal("4338.84")
        eur_over["celkem_s_dph"] = Decimal("25000.00")
        eur_over["polozky"] = [{
            "nazev": "Rozváděč exportní EUR",
            "mnozstvi": Decimal("1"),
            "jednotka": "ks",
            "cena_za_jednotku": Decimal("20661.16"),
            "sazba_dph": Decimal("21"),
            "celkem_bez_dph": Decimal("20661.16"),
            "dph": Decimal("4338.84"),
            "celkem_s_dph": Decimal("25000.00"),
        }]
        res_eur_over = m19.validate_invoice_hard_guards(
            eur_over,
            adis_client=unpub_adis,
            fx_rates={"EUR": Decimal("25.00")},
            allow_live_fx=False,
        )
        self.assertFalse(res_eur_over["ok"])
        self.assertEqual(res_eur_over["error_code"], "ADIS_NEZVEREJNENY_UCET")
        self.assertEqual(res_eur_over["currency"], "EUR")
        self.assertEqual(res_eur_over["amount_czk"], Decimal("625000.00"))
        self.assertEqual(res_eur_over["fx_rate"], Decimal("25.00"))

        # 25 000 USD přes ČNB denní kurz (23.20 CZK/USD = 580 000 CZK > 540 000 CZK) -> MUSÍ zablokovat!
        cnb_sample = (
            "09.12.2026 #238\n"
            "země|měna|množství|kód|kurz\n"
            "EMU|euro|1|EUR|25,200\n"
            "USA|dolar|1|USD|23,200\n"
        )
        cnb_rates = m19.parse_cnb_daily_rates(cnb_sample)
        self.assertEqual(cnb_rates["EUR"], Decimal("25.200"))
        self.assertEqual(cnb_rates["USD"], Decimal("23.200"))

        usd_over = copy.deepcopy(eur_over)
        usd_over["mena"] = "USD"
        res_usd_over = m19.validate_invoice_hard_guards(
            usd_over,
            adis_client=unpub_adis,
            cnb_fetcher=lambda _d: cnb_rates,
            allow_live_fx=False,
        )
        self.assertFalse(res_usd_over["ok"])
        self.assertEqual(res_usd_over["error_code"], "ADIS_NEZVEREJNENY_UCET")
        self.assertEqual(res_usd_over["currency"], "USD")
        self.assertEqual(res_usd_over["amount_czk"], Decimal("580000.00"))
        self.assertEqual(res_usd_over["fx_source"], "cnb_daily_fx")

        # 10 000 EUR * 25.00 = 250 000 CZK <= 540 000 CZK -> projde s varováním + uchová měnu a přepočet
        eur_under = copy.deepcopy(eur_over)
        eur_under["celkem_bez_dph"] = Decimal("8264.46")
        eur_under["dph_celkem"] = Decimal("1735.54")
        eur_under["celkem_s_dph"] = Decimal("10000.00")
        eur_under["polozky"][0].update({
            "cena_za_jednotku": Decimal("8264.46"),
            "celkem_bez_dph": Decimal("8264.46"),
            "dph": Decimal("1735.54"),
            "celkem_s_dph": Decimal("10000.00"),
        })
        res_eur_under = m19.validate_invoice_hard_guards(
            eur_under,
            adis_client=unpub_adis,
            fx_rates={"EUR": Decimal("25.00")},
            allow_live_fx=False,
        )
        self.assertTrue(res_eur_under["ok"], msg=res_eur_under)
        self.assertEqual(res_eur_under["checks"]["adis"]["currency"], "EUR")
        self.assertEqual(res_eur_under["checks"]["adis"]["amount_czk"], Decimal("250000.00"))
        self.assertTrue(any("250000.00 CZK" in w for w in res_eur_under["warnings"]))

        # Neznámá měna bez kurzu (fail-closed -> ADIS_CHYBI_KURZ_MENY)
        unknown_ccy = copy.deepcopy(eur_under)
        unknown_ccy["mena"] = "XYZ"
        res_missing_fx = m19.validate_invoice_hard_guards(
            unknown_ccy,
            adis_client=unpub_adis,
            fx_rates={"EUR": Decimal("25.00")},
            allow_live_fx=False,
        )
        self.assertFalse(res_missing_fx["ok"])
        self.assertEqual(res_missing_fx["error_code"], "ADIS_CHYBI_KURZ_MENY")
        self.assertTrue(res_missing_fx["requires_manual_verification"])

    def test_25_n18_missing_checked_at_utc_never_backfills_now_and_preserves_provenance(self) -> None:
        """N18: Chybějící checked_at_utc se NIKDY nedoplní now() — záznam je expirovaný a vyžádá živý ADIS / ruční kontrolu."""
        t_now = datetime(2026, 12, 10, 9, 0, tzinfo=timezone.utc)
        fields = copy.deepcopy(self.extracted0["fields"])
        sup_dic = fields["dodavatel_dic"]
        sup_ico = fields["dodavatel_ico"]
        sup_acct = fields["dodavatel_ucet"]

        # 1) Přímé volání register_record bez checked_at_utc NESMÍ doplnit now()!
        local_reg = m19.LocalAdisRegistryClient(ttl_seconds=86400, now_fn=lambda: t_now)
        local_reg.register_record(
            dic=sup_dic,
            ico=sup_ico,
            nespolehlivy_platce=False,
            zverejnene_ucty=[sup_acct],
            source="legacy_db_ok",
        )
        looked = local_reg.lookup(dic=sup_dic, ico=sup_ico, account=sup_acct, now_utc=t_now)
        self.assertIsNotNone(looked)
        self.assertEqual(looked["checked_at_utc"], "")
        self.assertTrue(looked["expired"])
        self.assertEqual(looked["stav"], "EXPIRED")

        res_expired = m19.check_adis_reliability(fields, adis_client=local_reg, now_utc=t_now, ttl_seconds=86400)
        self.assertFalse(res_expired["ok"])
        self.assertEqual(res_expired["error_code"], "ADIS_EXPIROVANO")
        self.assertEqual(res_expired["checked_at_utc"], "")
        self.assertTrue(res_expired["requires_manual_verification"])

        # 2) Konstruktor s dictem bez checked_at_utc také NESMÍ doplnit now()!
        local_from_dict = m19.LocalAdisRegistryClient(
            records={sup_dic: {"ico": sup_ico, "nespolehlivy_platce": False, "zverejnene_ucty": [sup_acct]}},
            ttl_seconds=86400,
            now_fn=lambda: t_now,
        )
        res_dict = m19.check_adis_reliability(fields, adis_client=local_from_dict, now_utc=t_now, ttl_seconds=86400)
        self.assertFalse(res_dict["ok"])
        self.assertEqual(res_dict["error_code"], "ADIS_EXPIROVANO")

        # 3) Custom callable ADIS vracející OK bez checked_at_utc -> fail-closed ADIS_EXPIROVANO!
        res_raw_no_ts = m19.check_adis_reliability(
            fields,
            adis_client=lambda **kw: {
                "stav": "OK",
                "nespolehlivy_platce": False,
                "zverejnene_ucty": [sup_acct],
                "source": "custom_cache",
            },
            now_utc=t_now,
            ttl_seconds=86400,
        )
        self.assertFalse(res_raw_no_ts["ok"])
        self.assertEqual(res_raw_no_ts["error_code"], "ADIS_EXPIROVANO")

        # 4) Hybridní klient při chybějícím checked_at_utc spustí živý ADIS recheck a uchová původ, účet, částku i čas!
        soap_live_ok = (
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<soapenv:Envelope xmlns:soapenv="http://schemas.xmlsoap.org/soap/envelope/">'
            "<soapenv:Body>"
            '<StatusNespolehlivyPlatceRozsirenyResponse xmlns="http://adis.mfcr.cz/rozhraniCRPDPH/">'
            '<status statusCode="0" statusText="OK"/>'
            f'<statusPlatceDPH dic="{sup_ico}" nespolehlivyPlatce="NE">'
            "<zverejneneUcty>"
            f'<ucet><nestandardniUcet cislo="{sup_acct}"/></ucet>'
            "</zverejneneUcty>"
            "</statusPlatceDPH>"
            "</StatusNespolehlivyPlatceRozsirenyResponse>"
            "</soapenv:Body></soapenv:Envelope>"
        ).encode("utf-8")
        live_calls = {"n": 0}

        def _opener(_req, _timeout):
            live_calls["n"] += 1
            return soap_live_ok

        live_client = m19.LiveAdisSoapClient(http_opener=_opener, now_fn=lambda: t_now)
        hybrid = m19.HybridAdisRegistryClient(local_client=local_reg, live_client=live_client, ttl_seconds=86400, now_fn=lambda: t_now)
        val_ok = m19.validate_invoice_hard_guards(fields, adis_client=hybrid, now_utc=t_now, ttl_seconds=86400)
        self.assertTrue(val_ok["ok"], msg=val_ok)
        self.assertEqual(live_calls["n"], 1)
        payload = m19.build_invoice_payload_json(fields, validation_result=val_ok)
        adis_dec = payload["adis_decision"]
        self.assertEqual(adis_dec["source"], "live_adis_soap")
        self.assertEqual(adis_dec["checked_at_utc"], t_now.isoformat())
        self.assertEqual(adis_dec["verified_bank_account"], m19.normalize_bank_account(sup_acct))
        self.assertEqual(adis_dec["original_amount"], str(fields["celkem_s_dph"]))
        self.assertEqual(adis_dec["amount_czk"], str(fields["celkem_s_dph"]))

    def test_26_x05_n03_dual_currency_pdf_consistent_header_lines_recap_and_export(self) -> None:
        """X05/N03: Dvouměnová PDF faktura (EUR hlavička + zákonná CZK rekapitulace DPH / 25 000 Kč řádek) drží jednu měnu."""
        sup_ico = self.extracted0["fields"]["dodavatel_ico"]
        sup_dic = self.extracted0["fields"]["dodavatel_dic"]
        sup_acct = self.extracted0["fields"]["dodavatel_ucet"]

        # Scénář A: PDF s EUR položkami + zákonnou CZK rekapitulací DPH + součtem "1 000,00 EUR (25 000,00 Kč)"
        pdf_eur_with_czk_recap = "\n".join([
            "FAKTURA - DAŇOVÝ DOKLAD č.: FV-DUAL-EUR-01",
            "Variabilní symbol: 20265501",
            "Dodavatel: Kabelovna Vltava a.s.",
            f"IČO: {sup_ico}",
            f"DIČ: {sup_dic}",
            f"Bankovní účet: {sup_acct}",
            "Odběratel: Polarita s.r.o.",
            "Na Folimance 2155/15, 120 00 Praha 2",
            "IČO: 14180324",
            "DIČ: CZ14180324",
            "Datum vystavení: 05.12.2026",
            "DUZP: 05.12.2026",
            "Datum splatnosti: 19.12.2026",
            "Měna: EUR",
            "Kurz ČNB: 25,00 CZK/EUR",
            "Položka | Množství | Cena/j (EUR) | DPH | Bez DPH | DPH | S DPH",
            "Průmyslový rozváděč | 1 ks | 826,45 | 21 % | 826,45 | 173,55 | 1 000,00 EUR",
            "Rekapitulace DPH v CZK:",
            "Sazba DPH | Základ daně | DPH | Celkem",
            "21 % | 20 661,16 Kč | 4 338,84 Kč | 25 000,00 Kč",
            "Celkem bez DPH: 826,45 EUR (20 661,16 Kč)",
            "DPH celkem: 173,55 EUR (4 338,84 Kč)",
            "Celkem k úhradě: 1 000,00 EUR (25 000,00 Kč)",
        ])
        ext_a = m19.extract_invoice_fields(pdf_eur_with_czk_recap)
        self.assertTrue(ext_a["ok"], msg=ext_a)
        fa = ext_a["fields"]
        self.assertEqual(fa["mena"], "EUR")
        self.assertEqual(fa["fx_rate_czk"], Decimal("25.00"))
        self.assertEqual(fa["celkem_bez_dph"], Decimal("826.45"))
        self.assertEqual(fa["dph_celkem"], Decimal("173.55"))
        self.assertEqual(fa["celkem_s_dph"], Decimal("1000.00"))
        self.assertEqual(fa["celkem_s_dph_czk"], Decimal("25000.00"))
        self.assertEqual(fa["polozky"][0]["mena"], "EUR")
        self.assertEqual(fa["polozky"][0]["celkem_s_dph"], Decimal("1000.00"))

        val_a = m19.validate_invoice_hard_guards(ext_a, adis_client=self.adis, allow_live_fx=False)
        self.assertTrue(val_a["ok"], msg=val_a)
        pj_a = m19.build_invoice_payload_json(fa, validation_result=val_a)
        self.assertEqual(pj_a["currency"], "EUR")
        self.assertEqual(pj_a["fx_rate_czk"], "25.00")
        self.assertEqual(pj_a["total_with_vat"], "1000.00")
        self.assertEqual(pj_a["total_with_vat_czk"], "25000.00")
        self.assertEqual(pj_a["lines"][0]["currency"], "EUR")

        # Scénář B: PDF s EUR hlavičkou 1 000 EUR, kurzem 25 a řádkem vypsaným v CZK (25 000 Kč)
        pdf_eur_header_czk_line = "\n".join([
            "FAKTURA - DAŇOVÝ DOKLAD č.: FV-DUAL-EUR-02",
            "Variabilní symbol: 20265502",
            "Dodavatel: Kabelovna Vltava a.s.",
            f"IČO: {sup_ico}",
            f"DIČ: {sup_dic}",
            f"Bankovní účet: {sup_acct}",
            "Odběratel: Polarita s.r.o.",
            "Na Folimance 2155/15, 120 00 Praha 2",
            "IČO: 14180324",
            "DIČ: CZ14180324",
            "Datum vystavení: 05.12.2026",
            "DUZP: 05.12.2026",
            "Datum splatnosti: 19.12.2026",
            "Měna: EUR",
            "Kurz: 25,00 CZK/EUR",
            "Položka | Množství | Cena/j | DPH | Bez DPH | DPH | S DPH",
            "Elektroinstalace | 1 ks | 20 661,16 | 21 % | 20 661,16 | 4 338,84 | 25 000,00 Kč",
            "Celkem bez DPH: 826,45 EUR",
            "DPH celkem: 173,55 EUR",
            "Celkem s DPH: 1 000,00 EUR",
        ])
        ext_b = m19.extract_invoice_fields(pdf_eur_header_czk_line)
        self.assertTrue(ext_b["ok"], msg=ext_b)
        val_b = m19.validate_invoice_hard_guards(ext_b, adis_client=self.adis, allow_live_fx=False)
        self.assertTrue(val_b["ok"], msg=val_b)
        self.assertEqual(ext_b["fields"]["mena"], "EUR")
        self.assertEqual(ext_b["fields"]["polozky"][0]["mena"], "EUR")
        self.assertEqual(ext_b["fields"]["polozky"][0]["celkem_s_dph"], Decimal("1000.00"))
        self.assertEqual(ext_b["fields"]["celkem_s_dph_czk"], Decimal("25000.00"))


if __name__ == "__main__":
    unittest.main()
