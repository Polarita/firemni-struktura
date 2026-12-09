#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Jednotkové testy (unittest, stdlib) pro krok M-19:
`ai` OCR přijatých faktur, kontrola PSČ/IČO, `ADIS` a 4-eyes schvalování pro `ORG-UOL` (`Polarita-3.35`).

Testovaný modul:
  - nasazeni/produkce/polarita_ocr_faktur.py
"""

from __future__ import annotations

from contextlib import redirect_stdout
import copy
from datetime import datetime, timezone
from decimal import Decimal
import importlib.util
import io
import json
from pathlib import Path
import socket
import sys
import tempfile
import threading
import unittest
import xml.etree.ElementTree as ET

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
        self.adis = m19._default_adis_client()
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
        bad_adis = m19._default_adis_client()
        bad_adis.register_record(
            dic=self.extracted0["fields"]["dodavatel_dic"],
            ico=self.extracted0["fields"]["dodavatel_ico"],
            nespolehlivy_platce=True,
            zverejnene_ucty=[self.extracted0["fields"]["dodavatel_ucet"]],
        )
        res = m19.validate_invoice_hard_guards(self.extracted0, adis_client=bad_adis)
        self.assertFalse(res["ok"])
        self.assertEqual(res["http_status"], 422)
        self.assertEqual(res["error_code"], "ADIS_NESPOLEHLIVY_PLATCE")

    def test_08_block_unpublished_bank_account_over_limit_and_fail_closed(self) -> None:
        unpub_adis = m19._default_adis_client()
        unpub_adis.register_record(
            dic=self.extracted0["fields"]["dodavatel_dic"],
            ico=self.extracted0["fields"]["dodavatel_ico"],
            nespolehlivy_platce=False,
            zverejnene_ucty=["77777777/0800"],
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


if __name__ == "__main__":
    unittest.main()
