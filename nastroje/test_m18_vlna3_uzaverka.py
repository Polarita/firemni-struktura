#!/usr/bin/env python3
"""Auditní a pilotní E2E testy (unittest, čistý Python 3.10+ stdlib) pro krok M-18 (Uzávěrka Vlny 3).

Ověřuje živý pilotní end-to-end řetězec Vlny 3 (`M-13`–`M-17` -> `M-18`) na dvou reálných
pilotních objektech (`OBJ-A` a `OBJ-C`) bez ručního přepisování dat, 0 bezpečnostních a ACL
nálezů, nulové obcházení `Decisions` / `polarita-agent-brana`, FinOps soulad se stropem
470 USD/měsíc a generování JSON + Markdown dossieru z `nasazeni/produkce/overeni-vlna3-e2e.py`.

Spuštění:
  python3 -m unittest -v nastroje/test_m18_vlna3_uzaverka.py
"""

from __future__ import annotations

from datetime import date
from decimal import Decimal
import importlib.util
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
PROD_DIR = ROOT / "nasazeni" / "produkce"
NASTROJE_DIR = ROOT / "nastroje"
E2E_V3_SCRIPT = PROD_DIR / "overeni-vlna3-e2e.py"


def _load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Nelze načíst modul z {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


class TestM18Vlna3PilotAndClosure(unittest.TestCase):
    """Komplexní sada 14 testů pro pilotní provoz a uzávěrku Vlny 3 (M-18)."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.e2e_mod = _load_module("m18_overeni_vlna3", E2E_V3_SCRIPT)
        cls.aigis = _load_module("m18_aigis", NASTROJE_DIR / "aigis_ci_gate.py")
        cls.runner = cls.e2e_mod.Wave3ClosureRunner(reference_date=date(2026, 12, 8))
        cls.report = cls.runner.run_all()

    def test_01_script_executable_and_lowercase_ai_rule(self) -> None:
        """Skript overeni-vlna3-e2e.py má +x a celý zdroj splňuje pravidla kanonu (malé `ai`, žádné zakázané výrazy)."""
        self.assertTrue(os.access(E2E_V3_SCRIPT, os.X_OK), "overeni-vlna3-e2e.py musí mít +x")
        src = E2E_V3_SCRIPT.read_text(encoding="utf-8")
        canon = json.loads((NASTROJE_DIR / "kanon.json").read_text(encoding="utf-8"))
        for rule in canon["forbidden"]:
            if rule.get("scope") == "core":
                continue
            self.assertIsNone(
                re.search(rule["pattern"], src),
                f"Porušeno pravidlo kanon.json: {rule['reason']}",
            )

    def test_02_m17_public_assistant_private_true_403_and_camel(self) -> None:
        """M-17: Veřejný widget vrací 403 na interní cesty, vynucuje private=True, CaMeL karanténu a Chatwoot audit."""
        m17_sum = self.report["stages"]["M-17"]
        self.assertTrue(m17_sum["exposure_ok"])
        self.assertTrue(m17_sum["private_gate_blocked"])
        self.assertTrue(m17_sum["camel_quarantine_verified"])
        for bid in ("OBJ-A", "OBJ-C"):
            inq = m17_sum["pilot_inquiries"][bid]
            self.assertTrue(inq["inquiry_case_id"].startswith("POL-INQ-CZ-"))
            self.assertTrue(inq["chatwoot_private"])
            self.assertEqual(inq["chatwoot_audit_event"], "PUBLIC_INQUIRY_INGESTED")
            self.assertEqual(len(inq["camel_sha256"]), 64)

    def test_03_m16_signed_1klik_confirm_410_and_403(self) -> None:
        """M-16: 1-klik potvrzení zapíše IP/čas/SHA-256, vrátí 410 Gone po spotřebování/expiraci a 403 na padělek."""
        m16_sum = self.report["stages"]["M-16"]
        self.assertEqual(m16_sum["expired_token_status"], 410)
        self.assertEqual(m16_sum["forged_signature_status"], 403)
        for bid in ("OBJ-A", "OBJ-C"):
            obj_res = m16_sum["pilot_objects"][bid]
            self.assertEqual(obj_res["replay_status"], 410)
            self.assertEqual(len(obj_res["confirm_sha256"]), 64)
            self.assertEqual(obj_res["technician_id"], "3403")
            self.assertEqual(obj_res["van_code"], "VAN-01")

    def test_04_m16_s3_mrr_quote_routes_to_decisions_and_esign_draft(self) -> None:
        """M-16: Volba varianty Elektro Správa MRR založí pending návrh v Decisions a koncept esign-bridge (DRAFT)."""
        for bid in ("OBJ-A", "OBJ-C"):
            st_m16 = self.runner.pilot_state[bid]["m16"]
            sel = st_m16["selection"]
            self.assertFalse(sel["contract_concluded"])
            self.assertFalse(sel["direct_db_mutation"])
            self.assertTrue(sel["decisions_proposal"]["mutation_confirm"])
            self.assertEqual(sel["decisions_proposal"]["status"], "pending")
            self.assertEqual(sel["esign_bridge_handoff"]["state"], "DRAFT")
            self.assertEqual(sel["esign_bridge_handoff"]["package"], "S5")

    def test_05_m13_offline_pwa_2x_sync_zero_duplicates_and_pdf_v14(self) -> None:
        """M-13: Terénní výjezd v režimu Letadlo, 422 kalibrační zámek, 2x sync bez duplicit a neměnný PDF v1.4."""
        m13_sum = self.report["stages"]["M-13"]
        self.assertTrue(m13_sum["calibration_lock_422"])
        self.assertTrue(m13_sum["zero_duplicates"])
        for bid in ("OBJ-A", "OBJ-C"):
            prot = m13_sum["pilot_protocols"][bid]
            self.assertEqual(prot["photos_count"], 5)
            self.assertEqual(len(prot["protocol_sha256"]), 64)
            self.assertEqual(len(prot["signature_sha256"]), 64)
            self.assertEqual(prot["kanal_r"], "FAIL_CLOSED")
            self.assertFalse(prot["first_sync_deduplicated"])
            self.assertTrue(prot["second_sync_deduplicated"])
            self.assertTrue(prot["pdf_v14_valid"])

    def test_06_m14_van_wms_3_items_gs1_drum_and_margin(self) -> None:
        """M-14: Výdej 3 položek z VAN-01 (GS1 + buben v mm/m) přímo na spis počítá náklady i marži."""
        m14_van = self.report["stages"]["M-14"]["pilot_van"]
        self.assertEqual(m14_van["OBJ-A"]["issued_items_count"], 3)
        self.assertEqual(m14_van["OBJ-A"]["batch_cost_czk"], "1770.00")
        self.assertEqual(m14_van["OBJ-A"]["drum_remaining_mm_after"], 87500)
        self.assertGreater(Decimal(m14_van["OBJ-A"]["gross_margin_czk"]), Decimal("0"))

        self.assertEqual(m14_van["OBJ-C"]["issued_items_count"], 3)
        self.assertEqual(m14_van["OBJ-C"]["batch_cost_czk"], "1360.00")
        self.assertEqual(m14_van["OBJ-C"]["drum_remaining_mm_after"], 80000)
        self.assertGreater(Decimal(m14_van["OBJ-C"]["gross_margin_czk"]), Decimal("0"))

    def test_07_m14_s4_switchboard_9_points_and_rental_422_lock(self) -> None:
        """M-14: Kusová zkouška rozváděče (9 bodů, SHA-256) a půjčovna měřidel s tvrdým zámkem 422 KALIBRACE_PROPADLA."""
        m14_sum = self.report["stages"]["M-14"]
        for bid in ("OBJ-A", "OBJ-C"):
            s4 = m14_sum["pilot_s4"][bid]
            self.assertEqual(s4["points_checked"], 9)
            self.assertEqual(s4["overall_verdict"], "VYHOVUJE")
            self.assertEqual(len(s4["protocol_sha256"]), 64)
            self.assertEqual(s4["declaration_status"], "DRAFT")
        self.assertEqual(m14_sum["rental_expired_guard"]["status"], 422)
        self.assertEqual(m14_sum["rental_expired_guard"]["error_code"], "KALIBRACE_PROPADLA")

    def test_08_m15_qr_digital_book_reflects_m13_revision_and_service_request(self) -> None:
        """M-15: Hotová revize z M-13 je bez přepisování vidět v QR Digitální knize objektu OBJ-A i OBJ-C."""
        m15_sum = self.report["stages"]["M-15"]
        self.assertTrue(m15_sum["qr_book_verified"])
        self.assertEqual(m15_sum["service_request"]["status"], "hotovo")
        self.assertTrue(m15_sum["service_request"]["request_id"].startswith("REQ-SVJ-"))

    def test_09_m15_acl_penetration_audit_18_of_18_zero_findings(self) -> None:
        """M-15: Automatizovaný penetrační ACL audit projde 18/18 s 0 nálezy a HTTP 403 na cizí budovy."""
        acl = self.report["acl_audit"]
        self.assertTrue(acl["passed"])
        self.assertEqual(acl["total_checks"], 18)
        self.assertEqual(acl["passed_checks"], 18)
        self.assertEqual(acl["failed_checks"], 0)
        self.assertEqual(acl["findings_count"], 0)
        self.assertGreaterEqual(acl["pilot_cross_403_probes"], 5)
        self.assertEqual(acl["realm"], "polarita-klienti")
        self.assertEqual(acl["client_id"], "svj-portal")

    def test_10_e2e_pilot_chain_no_manual_retyping_across_obj_a_and_obj_c(self) -> None:
        """Celý E2E řetězec na OBJ-A a OBJ-C předává data mezi M-17 -> M-16 -> M-13 -> M-14 -> M-15 bez přepisování."""
        self.assertTrue(self.report["overall_ok"])
        self.assertEqual(self.report["manual_retyping_count"], 0)
        self.assertEqual(self.report["pilot_objects"], ["OBJ-A", "OBJ-C"])

        for bid in ("OBJ-A", "OBJ-C"):
            chain = self.report["pilot_chain"][bid]
            st = self.runner.pilot_state[bid]
            self.assertEqual(chain["manual_retyping_count"], 0)
            self.assertEqual(chain["m17_inquiry_case_id"], st["m17"]["case_id"])
            self.assertEqual(chain["case_id"], st["m16"]["case_id"])
            self.assertEqual(chain["m13_protocol_sha256"], st["m13"]["protocol_sha256"])
            self.assertEqual(chain["m14_s4_protocol_sha256"], st["m14"]["s4"]["protocol_sha256"])

    def test_11_zero_decisions_bypass_and_brana_enforced(self) -> None:
        """0 přímých mutací obcházejících Decisions; polarita-agent-brana blokuje 3601 i admin."""
        gov = self.report["governance_summary"]
        self.assertTrue(gov["zero_bypass"])
        self.assertEqual(gov["ro_3601_code"], "FORBIDDEN")
        self.assertEqual(gov["spoof_admin_code"], "FORBIDDEN")
        self.assertTrue(gov["decisions_enforced"])
        self.assertEqual(gov["direct_mutations_bypassing_decisions"], 0)
        self.assertGreaterEqual(gov["decisions_proposals_count"], 3)
        closure = gov["closure_decision"]
        self.assertEqual(closure["milestone"], "M-18")
        self.assertTrue(closure["mutation_confirm"])
        self.assertEqual(closure["status"], "pending")
        self.assertEqual(closure["approver"], "1001")

    def test_12_finops_cap_470_usd_and_zero_saas_erp(self) -> None:
        """FinOps: 0 komerčních SaaS ERP licencí, 20 ai agentů pod stropem 470 USD/měsíc, Vlna 3 přidává 0 USD."""
        finops = self.report["finops_summary"]
        self.assertTrue(finops["within_cap"])
        self.assertEqual(finops["company_cap_usd"], 470.0)
        self.assertEqual(finops["agents_count"], 20)
        self.assertEqual(finops["agents_budget_sum_usd"], 470.0)
        self.assertEqual(finops["wave3_added_sw_license_usd"], 0.0)
        self.assertEqual(finops["commercial_saas_erp_count"], 0)
        self.assertTrue(finops["finops_sql_guards_verified"])

    def test_13_cli_json_and_write_dossier_markdown(self) -> None:
        """CLI `--json --write-dossier` vrátí validní JSON a vygeneruje kompletní Markdown dossier pro Vault."""
        with tempfile.TemporaryDirectory() as tmp:
            dossier_path = Path(tmp) / "07-IT-a-Architektura" / "m18-uzaverka-vlny-3-pilot-a-acl-audit.md"
            proc = subprocess.run(
                [sys.executable, str(E2E_V3_SCRIPT), "--json", "--write-dossier", str(dossier_path)],
                capture_output=True,
                text=True,
                encoding="utf-8",
            )
            self.assertEqual(proc.returncode, 0, msg=proc.stdout + proc.stderr)
            cli_report = json.loads(proc.stdout)
            self.assertIs(cli_report["overall_ok"], True)
            self.assertEqual(cli_report["failed"], 0)
            self.assertEqual(cli_report["security_findings"], 0)
            self.assertEqual(cli_report["milestone"], "M-18")
            self.assertEqual(cli_report["vault_dossier_path"], "07-IT-a-Architektura/m18-uzaverka-vlny-3-pilot-a-acl-audit.md")

            dossier_text = dossier_path.read_text(encoding="utf-8")
            self.assertIn("Polarita-3.35", dossier_text)
            self.assertIn("M-18", dossier_text)
            self.assertIn("OBJ-A", dossier_text)
            self.assertIn("OBJ-C", dossier_text)
            self.assertIn("18/18 PASS", dossier_text)
            self.assertIn("470", dossier_text)
            self.assertIn("07-IT-a-Architektura/m18-uzaverka-vlny-3-pilot-a-acl-audit.md", dossier_text)
            self.assertIsNone(re.search(r"(?<!GS1 )(?<!ODDELENI-)(?<![A-Za-z_])" + "A" + r"I(?![A-Za-z_])", dossier_text))

    def test_14_aigis_ci_gate_allows_overeni_vlna3_script(self) -> None:
        """AigisCode CI brána musí dát verdikt ALLOW nad overeni-vlna3-e2e.py."""
        gate_rep = self.aigis.run_gate(E2E_V3_SCRIPT, skip_native=True)
        self.assertEqual(gate_rep["verdict"], "ALLOW")
        self.assertEqual(gate_rep["exit_code"], 0)
        self.assertEqual(gate_rep["security"]["high_count"], 0)


if __name__ == "__main__":
    unittest.main()
