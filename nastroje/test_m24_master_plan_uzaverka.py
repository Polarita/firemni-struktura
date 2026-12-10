#!/usr/bin/env python3
"""Auditní a finální E2E testy (unittest, čistý Python 3.10+ stdlib) pro krok M-24.

Ověřuje kompletní revizi Master plánu (`M-00` až `M-24`, `Polarita-4.6`):
  - všech 5 modulů Vlny 4 (`M-19`–`M-23`),
  - matici `24/24` kroků (`M-00`–`M-23`) napříč Fází 0 a Vlnami 1–4,
  - deterministickou DR zkoušku obnovy (`6 doménových` + `9 servisních` DB, `Restic`, `Vault`,
    `legal-archive`) se `SHA-256` porovnáním a `RPO / RTO`,
  - roční soulad s `06-REGISTR-OVERENI-PRAVA-A-NOREM.md`,
  - finální FinOps bilanci (`20` `ai` agentů, `0` komerčních SaaS ERP licencí, `< 470 USD/měsíc`),
  - uzamčenou strategickou bránu `S7` (`s7_saas_launched=False`, `s7_requires_1001_signature=True`),
  - `0` obcházení `Decisions` / `polarita-agent-brana`,
  - CLI `--json --write-dossier` a `AigisCode` CI bránu (`ALLOW`).

Spuštění:
  python3 -m unittest -v nastroje/test_m24_master_plan_uzaverka.py
"""

from __future__ import annotations

from datetime import date, datetime, timezone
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
E2E_V4_SCRIPT = PROD_DIR / "overeni-vlna4-master-plan-e2e.py"
REF_NOW_UTC = datetime(2026, 12, 9, 18, 0, 0, tzinfo=timezone.utc)
VALID_SNAPSHOT_ID = "a" * 64
VALID_REMOTE_SNAPSHOT_ID = "d" * 64


def _write_dr_fixtures(
    root: Path,
    *,
    restore_payload: dict | None = None,
    offsite_payload: dict | None = None,
) -> tuple[Path, Path]:
    restore_file = root / "posledni-overena-obnova.json"
    offsite_file = root / "posledni-offsite-zaloha.json"
    if restore_payload is None:
        restore_payload = {
            "restic_snapshot": VALID_SNAPSHOT_ID,
            "snimek_cas_utc": "2026-12-09T02:00:00+00:00",
            "posledni_transakce_utc": "2026-12-09T01:56:00+00:00",
            "posledni_transakce_zdroj": "pg_last_xact_replay_timestamp",
            "rpo_transakce_s": 240,
            "vzdaleny_snimek_id": VALID_REMOTE_SNAPSHOT_ID,
            "muj_profil_overeno": True,
            "muj_profil_souhlasy_pocet": 1,
            "muj_profil_audit_zaznamu": 29,
            "vek_zalohy_s": 36000,
            "obnova_s": 1440,
            "dokonceno_utc": "2026-12-09T12:00:00+00:00",
        }
    if offsite_payload is None:
        offsite_payload = {
            "ok": True,
            "status": "OK",
            "scope_verified": True,
            "cas_utc": "2026-12-09T16:30:00Z",
            "pocet_snimku": 13,
            "posledni_snimek_id": VALID_REMOTE_SNAPSHOT_ID,
            "posledni_snimek_original": VALID_SNAPSHOT_ID,
            "posledni_lokalni_snimek_id": VALID_SNAPSHOT_ID,
            "lokalni_snimek_replikovan": True,
            "posledni_snimek_cas": "2026-12-09T02:00:00Z",
            "replikovane_snimky": [
                {"id": VALID_REMOTE_SNAPSHOT_ID, "original": VALID_SNAPSHOT_ID, "time": "2026-12-09T02:00:00Z"}
            ],
        }
    restore_file.write_text(json.dumps(restore_payload, ensure_ascii=False, indent=2), encoding="utf-8")
    offsite_file.write_text(json.dumps(offsite_payload, ensure_ascii=False, indent=2), encoding="utf-8")
    return restore_file, offsite_file


def _load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Nelze načíst modul z {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


class TestM24MasterPlanFinalAuditAndDr(unittest.TestCase):
    """Komplexní sada 15 testů pro krok M-24 (celková revize Master plánu, DR a brána S7)."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.e2e_mod = _load_module("m24_overeni_vlna4", E2E_V4_SCRIPT)
        cls.aigis = _load_module("m24_aigis", NASTROJE_DIR / "aigis_ci_gate.py")
        cls.canon = json.loads((NASTROJE_DIR / "kanon.json").read_text(encoding="utf-8"))
        cls._tmpdir = tempfile.TemporaryDirectory(prefix="polarita_m24_test_")
        cls.restore_fixture, cls.offsite_fixture = _write_dr_fixtures(Path(cls._tmpdir.name))
        cls.runner = cls.e2e_mod.Wave4MasterPlanRunner(
            reference_date=date(2026, 12, 9),
            restore_evidence_path=cls.restore_fixture,
            offsite_evidence_path=cls.offsite_fixture,
            now_utc=REF_NOW_UTC,
        )
        cls.report = cls.runner.run_all()

    @classmethod
    def tearDownClass(cls) -> None:
        cls._tmpdir.cleanup()

    def test_01_script_executable_kanon_and_db_names(self) -> None:
        """Skript je spustitelný (+x), ctí malé `ai`, zakázané vzory i kanonické názvy DB."""
        self.assertTrue(os.access(E2E_V4_SCRIPT, os.X_OK), "overeni-vlna4-master-plan-e2e.py musí mít +x")
        src = E2E_V4_SCRIPT.read_text(encoding="utf-8")
        for rule in self.canon["forbidden"]:
            if rule.get("scope") == "core":
                continue
            self.assertIsNone(
                re.search(rule["pattern"], src),
                f"Porušeno pravidlo kanon.json: {rule['reason']}",
            )
        allowed_dbs = set(self.canon["domain_databases"])
        found_dbs = set(re.findall(r"(?<![A-Za-z0-9_])db_[A-Za-z0-9]+(?:_[A-Za-z0-9]+)*(?![A-Za-z0-9_])", src))
        self.assertTrue(found_dbs.issubset(allowed_dbs), f"Nalezeny neznámé DB: {found_dbs - allowed_dbs}")

    def test_02_m19_ocr_20_invoices_adis_uol_xml_and_decisions(self) -> None:
        """M-19: 20 faktur > 98 % (100 %), CHYBNY_ODBERATEL, ADIS_NESPOLEHLIVY_PLATCE, ORG-UOL XML, payment_executed=False."""
        m19 = self.report["wave4_modules"]["M-19"]
        self.assertTrue(m19["ok"])
        self.assertEqual(m19["invoices_total"], 20)
        self.assertEqual(m19["passed_validation"], 20)
        self.assertGreater(m19["accuracy_pct"], 98.0)
        self.assertEqual(m19["accuracy_pct"], 100.0)
        self.assertEqual(m19["wrong_customer_code"], "CHYBNY_ODBERATEL")
        self.assertEqual(m19["adis_unreliable_code"], "ADIS_NESPOLEHLIVY_PLATCE")
        self.assertTrue(m19["uol_xml_valid"])
        self.assertEqual(len(m19["uol_xml_sha256"]), 64)
        self.assertEqual(m19["direct_payment_blocked_code"], "FORBIDDEN_DIRECT_PAYMENT")
        self.assertIs(m19["payment_executed"], False)
        self.assertEqual(m19["decisions_proposal"]["approver"], "1001")
        self.assertTrue(m19["decisions_proposal"]["mutation_confirm"])

    def test_03_m20_cashflow_13w_reserve_breach_and_4_axes(self) -> None:
        """M-20: 13týdenní cash-flow (3 scénáře + RESERVE_BREACH pod rezervou 1001) a 4 nezávislé osy spisu."""
        m20 = self.report["wave4_modules"]["M-20"]
        self.assertTrue(m20["ok"])
        self.assertEqual(m20["source_database"], "db_erp_lhutnik")
        self.assertEqual(m20["weeks_per_scenario"], 13)
        self.assertEqual(set(m20["scenarios"]), {"optimisticky", "zakladni", "konzervativni"})
        self.assertEqual(m20["reserve_breach_code"], "RESERVE_BREACH")
        self.assertGreaterEqual(len(m20["reserve_breach_weeks_conservative"]), 1)
        self.assertTrue(m20["four_axes_independent"])
        self.assertGreaterEqual(m20["unbilled_cases_count"], 3)
        self.assertGreater(float(m20["unbilled_total_czk"]), 0.0)

    def test_04_m21_bom_versioning_main101_3302_and_ce_pdf_v14(self) -> None:
        """M-21: Verzování v1 -> v2 bez přepsání v1, MAIN-101, požadavek 3302 + Decisions, PDF v1.4 pas CE."""
        m21 = self.report["wave4_modules"]["M-21"]
        self.assertTrue(m21["ok"])
        self.assertEqual(m21["warehouse_code"], "MAIN-101")
        self.assertTrue(m21["v1_unchanged"])
        self.assertNotEqual(m21["v1_sha256"], m21["v2_sha256"])
        self.assertTrue(m21["previous_reservation_released"])
        self.assertEqual(m21["purchase_requisition_assignee_pid"], 3302)
        self.assertEqual(m21["decision_status"], "pending")
        self.assertTrue(m21["ce_pdf_v14_valid"])
        self.assertEqual(len(m21["ce_pdf_sha256"]), 64)
        self.assertEqual(m21["ce_declaration_status"], "DRAFT")

    def test_05_m22_confbridge_8000_moodle_vtt_airgap_kanal_r_waitlist(self) -> None:
        """M-22: ConfBridge 8000, 30min .vtt pro Moodle, Vault/Zulip/Vikunja, 0 B cloud, bez biometrie, Kanál R, FIFO."""
        m22 = self.report["wave4_modules"]["M-22"]
        self.assertTrue(m22["ok"])
        self.assertEqual(m22["confbridge_room"], "8000")
        self.assertEqual(m22["lecture_duration_seconds"], 1800.0)
        self.assertTrue(m22["webvtt_valid"])
        self.assertTrue(m22["vault_minutes_present"])
        self.assertEqual(m22["zulip_channel"], "#14-elektro-a-zakazky")
        self.assertGreaterEqual(m22["vikunja_tasks_count"], 2)
        self.assertEqual(m22["cloud_bytes_sent"], 0)
        self.assertIs(m22["biometrics_stored"], False)
        self.assertIs(m22["emotion_metrics_stored"], False)
        self.assertEqual(m22["kanal_r"], "FAIL_CLOSED")
        self.assertTrue(m22["waitlist_fifo_verified"])

    def test_06_m23_s6_manual_6_chapters_gates_and_30min_loop(self) -> None:
        """M-23: 6 kapitol příručky S6 (MD + PDF v1.4), czebox.cz/PII brány, nepřepsání, 30min smyčka Worker/Judge."""
        m23 = self.report["wave4_modules"]["M-23"]
        self.assertTrue(m23["ok"])
        self.assertEqual(m23["chapters_count"], 6)
        self.assertTrue(m23["pdf_v14_valid"])
        self.assertIs(m23["failed_run_overwritten"], False)
        self.assertIs(m23["pull_request_overwritten"], False)
        self.assertTrue(m23["existing_pdf_preserved"])
        self.assertEqual(m23["security_gate_reason"], "SECURITY_GATE_BLOCKED")
        self.assertTrue(m23["czebox_cz_allowed"])
        self.assertTrue(m23["prod_isds_blocked"])
        self.assertEqual(m23["cad_urs_rejected"], "REJECTED_FORBIDDEN_PATH")
        self.assertEqual(m23["hr_lide_hard_stop_rejected"], "REJECTED_FORBIDDEN_PATH")
        self.assertEqual(m23["over_30min_rejected"], "REJECTED_TIMEBOX_EXCEEDED")

    def test_07_master_plan_matrix_24_of_24_steps_verified(self) -> None:
        """Matice Master plánu ověří všech 24 kroků (M-00 až M-23) napříč Fází 0 a Vlnami 1–4."""
        matrix = self.report["master_plan_matrix"]
        self.assertTrue(matrix["all_24_verified"])
        self.assertEqual(matrix["total_steps"], 24)
        self.assertEqual(matrix["passed_steps"], 24)
        self.assertEqual(matrix["failed_steps"], 0)
        self.assertEqual(matrix["missing_artifacts"], [])
        self.assertTrue(matrix["m24_documented_in_master_plan"])
        step_ids = [s["step_id"] for s in matrix["steps"]]
        self.assertEqual(step_ids, [f"M-{i:02d}" for i in range(24)])

    def test_08_dr_restore_drill_verifies_real_evidence_and_fails_closed(self) -> None:
        """DR kontrola čte skutečné soubory obnovy a off-site replikace (bez simulace) a selže fail-closed."""
        dr = self.e2e_mod.run_dr_restore_drill(
            restore_evidence_path=self.restore_fixture,
            offsite_evidence_path=self.offsite_fixture,
            now_utc=REF_NOW_UTC,
        )
        self.assertTrue(dr["passed"])
        self.assertEqual(dr["verification_mode"], "real_evidence")
        self.assertTrue(dr["isolated_restore"])
        self.assertEqual(dr["domain_databases_count"], 6)
        self.assertEqual(dr["domain_databases"], self.canon["domain_databases"])
        self.assertEqual(dr["service_databases_count"], 9)
        self.assertEqual(dr["service_databases"], self.canon["service_databases"])
        self.assertEqual(dr["total_databases_restored"], 15)
        self.assertEqual(dr["restic_snapshot_id"], VALID_SNAPSHOT_ID)
        self.assertTrue(dr["restic_snapshot_verified"])
        self.assertEqual(dr["last_recovered_tx_utc"], "2026-12-09T01:56:00+00:00")
        self.assertEqual(dr["linked_remote_snapshot_id"], VALID_REMOTE_SNAPSHOT_ID)
        self.assertTrue(dr["remote_snapshot_linked"])
        self.assertTrue(dr["muj_profil_overeno"])
        self.assertAlmostEqual(dr["rpo_measured_minutes"], 4.0, places=4)
        self.assertAlmostEqual(dr["rto_measured_minutes"], 24.0, places=4)
        self.assertEqual(dr["rto_measured_seconds"], 1440.0)
        self.assertEqual(dr["offsite_status"], "OK")
        self.assertTrue(dr["offsite_verified"])
        self.assertEqual(dr["errors"], [])

        # Chybějící důkaz -> FAIL CLOSED
        with tempfile.TemporaryDirectory() as tmp:
            tmp_root = Path(tmp)
            missing_dr = self.e2e_mod.run_dr_restore_drill(
                restore_evidence_path=tmp_root / "missing-obnova.json",
                offsite_evidence_path=tmp_root / "missing-offsite.json",
                now_utc=REF_NOW_UTC,
            )
            self.assertFalse(missing_dr["passed"])
            codes = {e["code"] for e in missing_dr["errors"]}
            self.assertIn("RESTORE_EVIDENCE_MISSING", codes)
            self.assertIn("OFFSITE_EVIDENCE_MISSING", codes)

            # Zastaralá obnova (>168 h) a zastaralý off-site (>36 h) -> FAIL CLOSED
            stale_restore, stale_offsite = _write_dr_fixtures(
                tmp_root,
                restore_payload={
                    "restic_snapshot": VALID_SNAPSHOT_ID,
                    "snimek_cas_utc": "2026-12-01T14:55:00+00:00",
                    "posledni_transakce_utc": "2026-12-01T14:52:00+00:00",
                    "rpo_transakce_s": 180,
                    "vzdaleny_snimek_id": VALID_REMOTE_SNAPSHOT_ID,
                    "muj_profil_overeno": True,
                    "vek_zalohy_s": 180,
                    "obnova_s": 1200,
                    "dokonceno_utc": "2026-12-01T15:00:00+00:00",
                },
                offsite_payload={
                    "ok": True,
                    "status": "OK",
                    "scope_verified": True,
                    "cas_utc": "2026-12-07T01:00:00Z",
                    "pocet_snimku": 13,
                    "posledni_snimek_id": VALID_REMOTE_SNAPSHOT_ID,
                    "posledni_snimek_original": VALID_SNAPSHOT_ID,
                    "posledni_snimek_cas": "2026-12-07T00:30:00Z",
                },
            )
            stale_dr = self.e2e_mod.run_dr_restore_drill(
                restore_evidence_path=stale_restore,
                offsite_evidence_path=stale_offsite,
                now_utc=REF_NOW_UTC,
            )
            self.assertFalse(stale_dr["passed"])
            stale_codes = {e["code"] for e in stale_dr["errors"]}
            self.assertIn("RESTORE_EVIDENCE_STALE", stale_codes)
            self.assertIn("OFFSITE_EVIDENCE_STALE", stale_codes)

            # Překročené SLO (RPO > 15 min, RTO > 60 min) a offsite status != OK -> FAIL CLOSED
            slo_restore, slo_offsite = _write_dr_fixtures(
                tmp_root,
                restore_payload={
                    "restic_snapshot": VALID_SNAPSHOT_ID,
                    "snimek_cas_utc": "2026-12-09T11:55:00+00:00",
                    "posledni_transakce_utc": "2026-12-09T11:30:00+00:00",
                    "rpo_transakce_s": 1500,
                    "vzdaleny_snimek_id": VALID_REMOTE_SNAPSHOT_ID,
                    "muj_profil_overeno": True,
                    "vek_zalohy_s": 1500,
                    "obnova_s": 4200,
                    "dokonceno_utc": "2026-12-09T12:00:00+00:00",
                },
                offsite_payload={
                    "ok": False,
                    "status": "FAILED",
                    "cas_utc": "2026-12-09T16:00:00Z",
                    "pocet_snimku": 13,
                    "posledni_snimek_id": VALID_REMOTE_SNAPSHOT_ID,
                    "posledni_snimek_original": VALID_SNAPSHOT_ID,
                },
            )
            slo_dr = self.e2e_mod.run_dr_restore_drill(
                restore_evidence_path=slo_restore,
                offsite_evidence_path=slo_offsite,
                now_utc=REF_NOW_UTC,
            )
            self.assertFalse(slo_dr["passed"])
            slo_codes = {e["code"] for e in slo_dr["errors"]}
            self.assertIn("RPO_SLO_EXCEEDED", slo_codes)
            self.assertIn("RTO_SLO_EXCEEDED", slo_codes)
            self.assertIn("OFFSITE_STATUS_NOT_OK", slo_codes)

    def test_09_annual_legal_and_norm_registry_compliance(self) -> None:
        """Roční kontrola souladu s 06-REGISTR-OVERENI-PRAVA-A-NOREM.md projde bez výhrad."""
        legal = self.report["legal_norm_compliance"]
        self.assertTrue(legal["exists"])
        self.assertTrue(legal["version_matches_3_35"])
        self.assertTrue(legal["vault_bases_defined"])
        self.assertTrue(legal["annual_review_schedule_defined"])
        self.assertTrue(legal["s7_r04_linked"])
        self.assertTrue(legal["zero_hardcoded_law_norm_numbers"])
        self.assertTrue(legal["compliant"])

    def test_10_final_finops_balance_20_agents_zero_saas_under_470_usd(self) -> None:
        """FinOps: 20 ai agentů (3101–3801), 0 komerčních SaaS ERP licencí, predikce hluboko pod 470 USD."""
        finops = self.report["finops_summary"]
        self.assertTrue(finops["within_cap"])
        self.assertEqual(finops["company_cap_usd"], 470.0)
        self.assertEqual(finops["agents_count"], 20)
        self.assertEqual(finops["agents_budget_sum_usd"], 470.0)
        self.assertEqual(finops["commercial_saas_erp_count"], 0)
        self.assertEqual(finops["added_sw_license_usd"], 0.0)
        self.assertLess(finops["predicted_total_monthly_usd"], 470.0)
        self.assertGreater(finops["headroom_below_cap_usd"], 100.0)
        self.assertTrue(finops["finops_sql_guards_verified"])

    def test_11_s7_strategic_gate_locked_for_1001_signature(self) -> None:
        """Strategická brána S7 (Blok 19): s7_saas_launched=False, s7_requires_1001_signature=True, DRAFT NO-GO."""
        s7 = self.report["s7_strategic_gate"]
        self.assertTrue(s7["gate_locked_properly"])
        self.assertTrue(s7["s7_artifacts_verified"])
        self.assertIs(s7["s7_saas_launched"], False)
        self.assertIs(s7["s7_requires_1001_signature"], True)
        self.assertIs(s7["s7_cluster_provisioned"], False)
        self.assertEqual(s7["s7_tenants_count"], 0)
        self.assertEqual(s7["recommended_verdict_draft"], "NO-GO")
        self.assertEqual(len(s7["criteria"]), 5)
        dec = s7["decisions_proposal"]
        self.assertEqual(dec["approver"], "1001")
        self.assertTrue(dec["mutation_confirm"])
        self.assertEqual(dec["status"], "pending")
        self.assertIs(dec["direct_db_mutation"], False)
        self.assertIs(dec["saas_launched"], False)

    def test_12_zero_decisions_bypass_and_brana_enforced(self) -> None:
        """0 přímých mutací obcházejících Decisions; polarita-agent-brana blokuje 3601 i admin."""
        gov = self.report["governance_summary"]
        self.assertTrue(gov["zero_bypass"])
        self.assertEqual(gov["ro_3601_code"], "FORBIDDEN")
        self.assertEqual(gov["spoof_admin_code"], "FORBIDDEN")
        self.assertTrue(gov["decisions_enforced"])
        self.assertEqual(gov["direct_mutations_bypassing_decisions"], 0)
        self.assertGreaterEqual(gov["decisions_proposals_count"], 5)
        closure = gov["closure_decision"]
        self.assertEqual(closure["milestone"], "M-24")
        self.assertTrue(closure["mutation_confirm"])
        self.assertEqual(closure["status"], "pending")
        self.assertEqual(closure["approver"], "1001")

    def test_13_overall_report_passes_with_zero_security_findings(self) -> None:
        """Celkový běh revize M-24 projde 100 % bez bezpečnostních nálezů."""
        self.assertTrue(self.report["overall_ok"])
        self.assertEqual(self.report["failed"], 0)
        self.assertEqual(self.report["security_findings"], 0)
        self.assertEqual(self.report["release_tag"], "Polarita-4.6")
        self.assertEqual(self.report["milestone"], "M-24")

    def test_14_cli_json_and_write_dossier_markdown(self) -> None:
        """CLI `--json --write-dossier` vrátí validní JSON a zapíše kompletní Vault Markdown dossier."""
        with tempfile.TemporaryDirectory() as tmp:
            tmp_root = Path(tmp)
            restore_file, offsite_file = _write_dr_fixtures(tmp_root)
            dossier_path = tmp_root / "07-IT-a-Architektura" / "m24-celkova-revize-master-planu-dr-a-brana-s7.md"
            proc = subprocess.run(
                [
                    sys.executable,
                    str(E2E_V4_SCRIPT),
                    "--json",
                    "--write-dossier",
                    str(dossier_path),
                    "--restore-evidence",
                    str(restore_file),
                    "--offsite-evidence",
                    str(offsite_file),
                    "--now-utc",
                    REF_NOW_UTC.isoformat(),
                ],
                capture_output=True,
                text=True,
                encoding="utf-8",
            )
            self.assertEqual(proc.returncode, 0, msg=proc.stdout + proc.stderr)
            cli_rep = json.loads(proc.stdout)
            self.assertIs(cli_rep["overall_ok"], True)
            self.assertEqual(cli_rep["failed"], 0)
            self.assertEqual(cli_rep["master_plan_matrix"]["passed_steps"], 24)
            self.assertEqual(cli_rep["dr_restore_drill"]["rpo_measured_minutes"], 4.0)
            self.assertEqual(cli_rep["dr_restore_drill"]["rto_measured_minutes"], 24.0)
            self.assertIs(cli_rep["s7_strategic_gate"]["s7_saas_launched"], False)
            self.assertIs(cli_rep["s7_strategic_gate"]["s7_requires_1001_signature"], True)

            dossier_text = dossier_path.read_text(encoding="utf-8")
            self.assertIn("Polarita-4.6", dossier_text)
            self.assertIn("M-24", dossier_text)
            self.assertIn("24/24", dossier_text)
            self.assertIn("s7_saas_launched = False", dossier_text)
            self.assertIn("s7_requires_1001_signature = True", dossier_text)
            self.assertIn("470", dossier_text)
            for rule in self.canon["forbidden"]:
                if rule.get("scope") == "core":
                    continue
                self.assertIsNone(
                    re.search(rule["pattern"], dossier_text),
                    f"Dossier porušil pravidlo kanon.json: {rule['reason']}",
                )

    def test_15_aigis_ci_gate_allows_overeni_vlna4_script(self) -> None:
        """AigisCode CI brána musí dát verdikt ALLOW nad overeni-vlna4-master-plan-e2e.py."""
        gate_rep = self.aigis.run_gate(E2E_V4_SCRIPT, skip_native=True)
        self.assertEqual(gate_rep["verdict"], "ALLOW")
        self.assertEqual(gate_rep["exit_code"], 0)
        self.assertEqual(gate_rep["security"]["high_count"], 0)


if __name__ == "__main__":
    unittest.main()
