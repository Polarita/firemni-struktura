#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Jednotkové testy (unittest, stdlib) pro krok M-20:
13týdenní predikce cash-flow a 4 samostatné osy stavu zakázky (`Polarita-4.8`).

Testovaný modul:
  - nasazeni/produkce/polarita_cashflow_osy.py

Spuštění:
  python3 -m unittest -v nastroje/test_m20_cashflow_osy.py
"""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
import importlib.util
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import unittest

ROOT = Path(__file__).resolve().parents[1]
PROD_PY = ROOT / "nasazeni" / "produkce" / "polarita_cashflow_osy.py"
NASTROJE_DIR = ROOT / "nastroje"


def _load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Nelze načíst modul z {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


m20 = _load_module("polarita_cashflow_osy", PROD_PY)
aigis = _load_module("m20_aigis_gate", NASTROJE_DIR / "aigis_ci_gate.py")


class TestM20CashFlow13WeekPredictor(unittest.TestCase):
    """Testy 13týdenního prediktoru cash-flow nad daty z db_erp_lhutnik."""

    def test_01_executable_and_canon_and_aigis_compliance(self) -> None:
        """Skript je spustitelný (+x), splňuje pravidla kanon.json (malé `ai`) a projde aigis bránou."""
        self.assertTrue(os.access(PROD_PY, os.X_OK), "polarita_cashflow_osy.py musí mít +x")
        src = PROD_PY.read_text(encoding="utf-8")
        canon = json.loads((NASTROJE_DIR / "kanon.json").read_text(encoding="utf-8"))
        for rule in canon["forbidden"]:
            if rule.get("scope") == "core":
                continue
            self.assertIsNone(
                re.search(rule["pattern"], src),
                f"Porušeno pravidlo kanon.json: {rule['reason']}",
            )
        findings = aigis.scan_security(PROD_PY)
        self.assertEqual(findings, [], f"Bezpečnostní brána našla nálezy: {findings}")

    def test_02_thirteen_weeks_three_scenarios_and_ordering(self) -> None:
        """Prediktor vrací 13 týdnů (T+1..T+13) pro 3 scénáře s invariantem optimisticky >= zakladni >= konzervativni."""
        horizon = date(2026, 12, 14)
        ds = m20.build_demo_dataset(horizon_start=horizon)
        pred = m20.CashFlow13WeekPredictor(ds).predict(horizon_start=horizon)

        self.assertEqual(pred.source_database, "db_erp_lhutnik")
        self.assertEqual(pred.horizon_start, horizon)
        self.assertEqual(pred.horizon_end, horizon + timedelta(days=90))
        self.assertEqual(tuple(pred.scenarios.keys()), ("optimisticky", "zakladni", "konzervativni"))

        for sc_name in m20.SCENARIO_ORDER:
            sc = pred.scenarios[sc_name]
            self.assertEqual(len(sc.weeks), 13)
            self.assertEqual([w.week_label for w in sc.weeks], [f"T+{i}" for i in range(1, 14)])
            self.assertEqual(sc.weeks[0].week_start, horizon)
            self.assertEqual(sc.weeks[-1].week_end, horizon + timedelta(days=90))

        opt = pred.scenarios["optimisticky"].weeks
        base = pred.scenarios["zakladni"].weeks
        cons = pred.scenarios["konzervativni"].weeks
        for i in range(13):
            self.assertGreaterEqual(opt[i].closing_balance_czk, base[i].closing_balance_czk)
            self.assertGreaterEqual(base[i].closing_balance_czk, cons[i].closing_balance_czk)

    def test_03_decimal_precision_without_float_drift(self) -> None:
        """Finanční výpočty používají přesný Decimal a zaokrouhlují haléře deterministicky (ROUND_HALF_UP)."""
        horizon = date(2026, 12, 14)
        ds = m20.CashFlowDataset(
            opening_balance_czk="100000.10",
            min_reserve_czk="50000.00",
            issued_invoices=(
                m20.IssuedInvoice("FV-1", "POL-2026-00001", "Klient A", horizon, "0.10"),
                m20.IssuedInvoice("FV-2", "POL-2026-00002", "Klient B", horizon, "0.20"),
            ),
            expected_deposits=(
                m20.ExpectedDeposit("ZAL-1", "POL-2026-00003", "Klient C", horizon, "100.05", Decimal("0.50")),
            ),
        )
        pred = m20.CashFlow13WeekPredictor(ds).predict(horizon_start=horizon)
        t1_base = pred.scenarios["zakladni"].weeks[0]
        # 0.10 + 0.20 = 0.30 přesně; 100.05 * 0.50 = 50.025 -> ROUND_HALF_UP -> 50.03
        self.assertEqual(t1_base.inflow_invoices_czk, Decimal("0.30"))
        self.assertEqual(t1_base.inflow_deposits_czk, Decimal("50.03"))
        self.assertEqual(t1_base.closing_balance_czk, Decimal("100050.43"))
        self.assertIsInstance(t1_base.closing_balance_czk, Decimal)

    def test_04_m19_odlozit_kvuli_cashflow_is_respected(self) -> None:
        """Přijatá faktura ve stavu odlozit_kvuli_cashflow z M-19 nezatíží splatný odtok v původním týdnu."""
        horizon = date(2026, 12, 14)
        ds = m20.CashFlowDataset(
            opening_balance_czk=Decimal("300000.00"),
            min_reserve_czk=Decimal("250000.00"),
            received_invoices=(
                m20.ReceivedInvoice("FP-OK", "Dodavatel A", horizon + timedelta(days=2), Decimal("40000.00"), approval_status="schvalit_k_uhrade"),
                m20.ReceivedInvoice("FP-DEFER", "Dodavatel B", horizon + timedelta(days=2), Decimal("150000.00"), approval_status="odlozit_kvuli_cashflow"),
                m20.ReceivedInvoice("FP-DEFER-DATE", "Dodavatel C", horizon + timedelta(days=2), Decimal("25000.00"), approval_status="odlozit_kvuli_cashflow", defer_until=horizon + timedelta(days=21)),
                m20.ReceivedInvoice("FP-PAID", "Dodavatel D", horizon + timedelta(days=2), Decimal("99000.00"), approval_status="uhrazeno"),
            ),
        )
        pred = m20.CashFlow13WeekPredictor(ds).predict(horizon_start=horizon)
        base_weeks = pred.scenarios["zakladni"].weeks

        self.assertEqual(pred.deferred_payables_czk, Decimal("175000.00"))
        self.assertEqual(pred.deferred_invoice_ids, ("FP-DEFER", "FP-DEFER-DATE"))
        # V T+1 odejde jen FP-OK (40 000), FP-DEFER bez data odložení nejde a FP-DEFER-DATE jde až do T+4
        self.assertEqual(base_weeks[0].outflow_invoices_czk, Decimal("40000.00"))
        self.assertEqual(base_weeks[0].closing_balance_czk, Decimal("260000.00"))
        self.assertEqual(base_weeks[3].outflow_invoices_czk, Decimal("25000.00"))
        self.assertEqual(base_weeks[3].closing_balance_czk, Decimal("235000.00"))

    def test_05_mrr_and_payroll_monthly_expansion_with_february_clamp(self) -> None:
        """Měsíční MRR paušály i mzdy se správně rozvinou přes přelom února (ořez dne 31 -> 28)."""
        horizon = date(2027, 1, 25)  # pokrývá konec ledna, celý únor 2027 (28 dní), březen a duben
        ds = m20.CashFlowDataset(
            opening_balance_czk=Decimal("500000.00"),
            min_reserve_czk=Decimal("100000.00"),
            mrr_contracts=(
                m20.MrrContract("MRR-31", "SVJ Konec Měsíce", Decimal("30000.00"), billing_day=31),
                m20.MrrContract("MRR-OFF", "Neaktivní", Decimal("99999.00"), billing_day=15, active=False),
            ),
            payroll_obligations=(
                m20.PayrollObligation("PAY-1", "Mzdy", Decimal("120000.00"), pay_day=10),
            ),
        )
        pred = m20.CashFlow13WeekPredictor(ds).predict(horizon_start=horizon)
        base = pred.scenarios["zakladni"]
        # V horizontu 2027-01-25 .. 2027-04-25 nastanou 3 inkasa MRR (31.1., 28.2., 31.3.) = 90 000
        # a 3 výplaty mezd (10.2., 10.3., 10.4.) = 360 000
        self.assertEqual(base.total_inflow_czk, Decimal("90000.00"))
        self.assertEqual(base.total_outflow_czk, Decimal("360000.00"))
        self.assertEqual(base.ending_balance_czk, Decimal("230000.00"))

    def test_06_conservative_delay_14_days_and_deposit_conversion(self) -> None:
        """Konzervativní scénář posouvá inkasa o +14 dní a snižuje konverzi záloh na polovinu."""
        horizon = date(2026, 12, 14)
        ds = m20.CashFlowDataset(
            opening_balance_czk=Decimal("300000.00"),
            min_reserve_czk=Decimal("250000.00"),
            issued_invoices=(
                m20.IssuedInvoice("FV-1", "POL-2026-00010", "SVJ", horizon + timedelta(days=1), Decimal("100000.00")),
            ),
            expected_deposits=(
                m20.ExpectedDeposit("ZAL-1", "POL-2026-00011", "Firma", horizon + timedelta(days=1), Decimal("100000.00"), Decimal("0.80")),
            ),
        )
        pred = m20.CashFlow13WeekPredictor(ds).predict(horizon_start=horizon)

        # Optimisticky: FV-1 (100k) v T+1, záloha 100k * min(1.0, 0.8*1.25=1.0) = 100k v T+1
        self.assertEqual(pred.scenarios["optimisticky"].weeks[0].inflow_invoices_czk, Decimal("100000.00"))
        self.assertEqual(pred.scenarios["optimisticky"].weeks[0].inflow_deposits_czk, Decimal("100000.00"))

        # Zakladni: FV-1 v T+1, záloha 80k v T+1
        self.assertEqual(pred.scenarios["zakladni"].weeks[0].inflow_invoices_czk, Decimal("100000.00"))
        self.assertEqual(pred.scenarios["zakladni"].weeks[0].inflow_deposits_czk, Decimal("80000.00"))

        # Konzervativni: +14 dní -> oba příjmy až v T+3, záloha 0.8 * 0.5 = 0.4 -> 40k
        cons_w = pred.scenarios["konzervativni"].weeks
        self.assertEqual(cons_w[0].total_inflow_czk, Decimal("0.00"))
        self.assertEqual(cons_w[2].inflow_invoices_czk, Decimal("100000.00"))
        self.assertEqual(cons_w[2].inflow_deposits_czk, Decimal("40000.00"))

    def test_07_reserve_breach_1001_warning_details(self) -> None:
        """Pokles pod minimální rezervu 1001 vyvolá strukturované varování RESERVE_BREACH pro 3601 a 1001."""
        horizon = date(2026, 12, 14)
        ds = m20.CashFlowDataset(
            opening_balance_czk=Decimal("300000.00"),
            min_reserve_czk=Decimal("250000.00"),
            received_invoices=(
                m20.ReceivedInvoice("FP-1", "Dodavatel", horizon + timedelta(days=8), Decimal("90000.00")),
            ),
        )
        pred = m20.CashFlow13WeekPredictor(ds).predict(horizon_start=horizon)
        base = pred.scenarios["zakladni"]

        self.assertEqual(base.reserve_breach_weeks[0], "T+2")
        self.assertEqual(len(base.reserve_breach_weeks), 12)  # T+2 .. T+13
        first_warn = base.warnings[0]
        self.assertEqual(first_warn.code, "RESERVE_BREACH")
        self.assertEqual(first_warn.severity, "WARNING")
        self.assertEqual(first_warn.week_label, "T+2")
        self.assertEqual(first_warn.closing_balance_czk, Decimal("210000.00"))
        self.assertEqual(first_warn.deficit_czk, Decimal("40000.00"))
        self.assertTrue(any("3601" in msg for msg in first_warn.actions_for_3601))
        self.assertTrue(any("1001" in msg for msg in first_warn.actions_for_1001))

    def test_08_negative_cashflow_critical_warning(self) -> None:
        """Pokles pod 0.00 CZK vyvolá kritické varování NEGATIVE_CASHFLOW i RESERVE_BREACH."""
        horizon = date(2026, 12, 14)
        ds = m20.CashFlowDataset(
            opening_balance_czk=Decimal("100000.00"),
            min_reserve_czk=Decimal("250000.00"),
            received_invoices=(
                m20.ReceivedInvoice("FP-BIG", "Velký Dodavatel", horizon + timedelta(days=1), Decimal("150000.00")),
            ),
        )
        pred = m20.CashFlow13WeekPredictor(ds).predict(horizon_start=horizon)
        t1_warns = [w for w in pred.scenarios["zakladni"].warnings if w.week_label == "T+1"]
        codes = {w.code: w for w in t1_warns}

        self.assertIn("RESERVE_BREACH", codes)
        self.assertIn("NEGATIVE_CASHFLOW", codes)
        self.assertEqual(codes["NEGATIVE_CASHFLOW"].severity, "CRITICAL")
        self.assertEqual(codes["NEGATIVE_CASHFLOW"].closing_balance_czk, Decimal("-50000.00"))
        self.assertEqual(codes["NEGATIVE_CASHFLOW"].deficit_czk, Decimal("50000.00"))

    def test_09_cockpit_svg_and_html_render_with_xss_escaping(self) -> None:
        """SVG/HTML výstup pro Kokpit obsahuje 3 křivky, rezervu 1001, T+1..T+13 a escapuje HTML."""
        horizon = date(2026, 12, 14)
        pred = m20.CashFlow13WeekPredictor(m20.build_demo_dataset(horizon)).predict(horizon_start=horizon)
        tracker = m20.FourAxisCaseTracker()
        tracker.register_case(
            case_id="POL-2026-00999",
            client_name='<script>alert("xss")</script>',
            contract_value_czk=Decimal("50000.00"),
            technicka="dokonceno_technicky",
            fakturacni="nefakturovano",
        )
        leak_report = tracker.find_unbilled_completed_cases()
        html_out = m20.render_cashflow_cockpit_html(pred, leak_report=leak_report)

        self.assertIn("<!DOCTYPE html>", html_out)
        self.assertIn("<svg", html_out)
        self.assertEqual(html_out.count("<polyline"), 3)
        self.assertIn("T+1", html_out)
        self.assertIn("T+13", html_out)
        self.assertIn("Rezerva 1001", html_out)
        self.assertIn("db_erp_lhutnik", html_out)
        self.assertNotIn("<script>alert", html_out)
        self.assertIn("&lt;script&gt;alert", html_out)

    def test_10_from_erp_payload_constructor(self) -> None:
        """Prediktor lze sestavit přímo ze slovníkového výpisu z db_erp_lhutnik."""
        payload = {
            "opening_balance_czk": "400000.00",
            "min_reserve_czk": "250000.00",
            "issued_invoices": [
                {
                    "invoice_id": "FV-100",
                    "case_id": "POL-2026-00100",
                    "client_name": "SVJ Test",
                    "due_date": "2026-12-16",
                    "amount_czk": "100000.00",
                    "paid_czk": "25000.00",
                    "status": "castecne_uhrazeno",
                }
            ],
            "received_invoices": [],
            "mrr_contracts": [],
            "payroll_obligations": [],
            "expected_deposits": [],
        }
        pred = m20.CashFlow13WeekPredictor.from_erp_payload(payload).predict(horizon_start="2026-12-14")
        self.assertEqual(pred.scenarios["zakladni"].weeks[0].inflow_invoices_czk, Decimal("75000.00"))
        self.assertEqual(pred.scenarios["zakladni"].weeks[0].closing_balance_czk, Decimal("475000.00"))


class TestM20FourAxisCaseTracker(unittest.TestCase):
    """Testy 4 nezávislých stavových os zakázky ve /spisy."""

    def setUp(self) -> None:
        self.now_holder = [datetime(2026, 12, 14, 10, 0, 0, tzinfo=timezone.utc)]
        self.tracker = m20.FourAxisCaseTracker(now_fn=lambda: self.now_holder[0])

    def test_11_four_axes_are_strictly_independent(self) -> None:
        """Změna jedné osy zakázky nikdy nezmění zbývající 3 osy."""
        self.tracker.register_case(
            case_id="POL-2026-00501",
            client_name="SVJ Modřínová 3",
            contract_value_czk=Decimal("120000.00"),
            obchodni="smlouva_podepsana",
            technicka="naplanovano",
            fakturacni="nefakturovano",
            revizni_zarucni="ceka_na_revizi",
        )

        # Posun pouze technické osy -> obchodní, fakturační i revizní zůstávají beze změny
        rec = self.tracker.update_axis("POL-2026-00501", "technicka", "dokonceno_technicky")
        self.assertEqual(rec.axes["obchodni"], "smlouva_podepsana")
        self.assertEqual(rec.axes["technicka"], "dokonceno_technicky")
        self.assertEqual(rec.axes["fakturacni"], "nefakturovano")
        self.assertEqual(rec.axes["revizni_zarucni"], "ceka_na_revizi")

        # Posun pouze revizní osy -> ostatní 3 osy nedotčeny
        rec = self.tracker.update_axis("POL-2026-00501", "revizni_zarucni", "revize_se_zavadami")
        self.assertEqual(rec.axes["obchodni"], "smlouva_podepsana")
        self.assertEqual(rec.axes["technicka"], "dokonceno_technicky")
        self.assertEqual(rec.axes["fakturacni"], "nefakturovano")
        self.assertEqual(rec.axes["revizni_zarucni"], "revize_se_zavadami")

    def test_12_rejects_invalid_axis_state_and_case_id(self) -> None:
        """Neplatná hodnota osy, neznámá osa nebo chybný formát POL-RRRR-NNNNN vyhodí ValueError."""
        with self.assertRaises(ValueError):
            self.tracker.register_case(
                case_id="BAD-123",
                client_name="Chybný spis",
                contract_value_czk=Decimal("10000.00"),
            )
        with self.assertRaises(ValueError):
            self.tracker.register_case(
                case_id="POL-2026-00502",
                client_name="SVJ Test",
                contract_value_czk=Decimal("10000.00"),
                technicka="neexistujici_stav",
            )

        self.tracker.register_case(
            case_id="POL-2026-00502",
            client_name="SVJ Test",
            contract_value_czk=Decimal("10000.00"),
        )
        with self.assertRaises(ValueError):
            self.tracker.update_axis("POL-2026-00502", "neznama_osa", "poptavka")
        with self.assertRaises(ValueError):
            self.tracker.update_axis("POL-2026-00502", "fakturacni", "dokonceno_technicky")

    def test_13_audit_log_records_axis_transitions(self) -> None:
        """Auditní log zaznamená založení spisu i každou změnu osy s časem a aktérem."""
        self.tracker.register_case(
            case_id="POL-2026-00503",
            client_name="Průmyslová zóna s.r.o.",
            contract_value_czk=Decimal("85000.00"),
        )
        self.now_holder[0] = self.now_holder[0] + timedelta(hours=2)
        self.tracker.update_axis(
            "POL-2026-00503",
            "fakturacni",
            "zaloha_vystavena",
            actor_pid="3601",
            reason="Vystavena zálohová faktura 30 %",
            billed_amount_czk=Decimal("25500.00"),
        )
        log = self.tracker.get_audit_log("POL-2026-00503")
        self.assertEqual(len(log), 5)  # 4 inicializační osy + 1 změna
        last = log[-1]
        self.assertEqual(last.axis, "fakturacni")
        self.assertEqual(last.old_state, "nefakturovano")
        self.assertEqual(last.new_state, "zaloha_vystavena")
        self.assertEqual(last.actor_pid, "3601")
        self.assertIn("+01:00", last.timestamp_prague)

    def test_14_filter_cases_across_axes(self) -> None:
        """Filtrování podporuje jednotlivé i vícehodnotové filtry napříč všemi 4 osami."""
        self.tracker.register_case(
            case_id="POL-2026-00510",
            client_name="SVJ Sluneční",
            contract_value_czk=Decimal("100000.00"),
            technicka="dokonceno_technicky",
            fakturacni="nefakturovano",
        )
        self.tracker.register_case(
            case_id="POL-2026-00511",
            client_name="SVJ Větrná",
            contract_value_czk=Decimal("100000.00"),
            technicka="v_realizaci",
            fakturacni="nefakturovano",
        )
        self.tracker.register_case(
            case_id="POL-2026-00512",
            client_name="Kovomat s.r.o.",
            contract_value_czk=Decimal("100000.00"),
            technicka="dokonceno_technicky",
            fakturacni="uhrazeno",
        )

        unbilled_tech = self.tracker.filter_cases(
            technicka=["dokonceno_technicky", "v_realizaci"],
            fakturacni="nefakturovano",
        )
        self.assertEqual([c.case_id for c in unbilled_tech], ["POL-2026-00510", "POL-2026-00511"])

        svj_completed = self.tracker.filter_cases(
            technicka="dokonceno_technicky",
            client_query="svj",
        )
        self.assertEqual([c.case_id for c in svj_completed], ["POL-2026-00510"])

        with self.assertRaises(ValueError):
            self.tracker.filter_cases(fakturacni="neplatny_filtr")

    def test_15_find_unbilled_completed_and_in_progress_cases_and_defects(self) -> None:
        """Detektor úniků odhalí dokončené i rozpracované nevyfakturované zakázky a revize se závadami."""
        self.tracker.register_case(
            case_id="POL-2026-00520",
            client_name="Klient 1",
            contract_value_czk=Decimal("150000.00"),
            obchodni="smlouva_podepsana",
            technicka="dokonceno_technicky",
            fakturacni="nefakturovano",
            revizni_zarucni="revize_bez_zavad",
        )
        self.tracker.register_case(
            case_id="POL-2026-00521",
            client_name="Klient 2",
            contract_value_czk=Decimal("80000.00"),
            obchodni="objednano",
            technicka="v_realizaci",
            fakturacni="nefakturovano",
            revizni_zarucni="ceka_na_revizi",
        )
        self.tracker.register_case(
            case_id="POL-2026-00522",
            client_name="Klient 3 (závada + nefakturováno)",
            contract_value_czk=Decimal("50000.00"),
            obchodni="smlouva_podepsana",
            technicka="dokonceno_technicky",
            fakturacni="nefakturovano",
            revizni_zarucni="revize_se_zavadami",
        )
        self.tracker.register_case(
            case_id="POL-2026-00523",
            client_name="Klient 4 (čistý)",
            contract_value_czk=Decimal("100000.00"),
            obchodni="smlouva_podepsana",
            technicka="dokonceno_technicky",
            fakturacni="uhrazeno",
            revizni_zarucni="v_zaruce",
        )
        self.tracker.register_case(
            case_id="POL-2026-00524",
            client_name="Klient 5 (zrušeno)",
            contract_value_czk=Decimal("90000.00"),
            obchodni="zruseno",
            technicka="v_realizaci",
            fakturacni="nefakturovano",
        )

        report = self.tracker.find_unbilled_completed_cases()
        self.assertEqual(report.total_cases_scanned, 5)
        self.assertEqual(report.total_findings, 3)
        self.assertEqual(report.unresolved_defect_count, 1)
        # 150 000 + 80 000 + 50 000 = 280 000.00 (bez dvojího započítání POL-2026-00522)
        self.assertEqual(report.unbilled_total_czk, Decimal("280000.00"))
        self.assertEqual(report.unbilled_completed_total_czk, Decimal("200000.00"))
        self.assertEqual(report.unbilled_in_progress_total_czk, Decimal("80000.00"))

        finding_522 = next(f for f in report.findings if f.case.case_id == "POL-2026-00522")
        self.assertEqual(
            finding_522.reasons,
            ("DOKONCENO_NEFAKTUROVANO", "REVIZE_SE_ZAVADAMI_BEZ_ODSTRANENI"),
        )
        self.assertEqual(finding_522.severity, "HIGH")

    def test_16_unbilled_total_accounts_for_partial_billing(self) -> None:
        """Nevyfakturovaná částka zohledňuje již vystavené zálohy (contract_value - billed_amount)."""
        self.tracker.register_case(
            case_id="POL-2026-00530",
            client_name="SVJ Částečná Záloha",
            contract_value_czk=Decimal("100000.00"),
            obchodni="smlouva_podepsana",
            technicka="dokonceno_technicky",
            fakturacni="castecne_fakturovano",
            revizni_zarucni="revize_se_zavadami",
            billed_amount_czk=Decimal("35000.00"),
        )
        report = self.tracker.find_unbilled_completed_cases()
        self.assertEqual(report.total_findings, 1)
        self.assertEqual(report.unbilled_total_czk, Decimal("65000.00"))

    def test_17_cli_demo_dod_json_end_to_end(self) -> None:
        """CLI `--demo-dod --json` doběhne s kódem 0, ověří 3 scénáře, varování 1001 i 4 osy."""
        proc = subprocess.run(
            [sys.executable, str(PROD_PY), "--demo-dod", "--json"],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, f"stderr: {proc.stderr}")
        payload = json.loads(proc.stdout)
        self.assertEqual(payload["step"], "M-20")
        self.assertEqual(payload["release"], "Polarita-4.8")
        self.assertTrue(payload["dod_passed"])
        self.assertTrue(all(payload["dod_checks"].values()))

        cf = payload["cashflow_prediction"]
        self.assertEqual(cf["source_database"], "db_erp_lhutnik")
        self.assertEqual(cf["deferred_payables_czk"], "145000.00")
        self.assertEqual(len(cf["scenarios"]["konzervativni"]["weeks"]), 13)
        self.assertGreaterEqual(len(cf["scenarios"]["konzervativni"]["reserve_breach_weeks"]), 1)

        leaks = payload["four_axis_leak_report"]
        self.assertEqual(leaks["total_findings"], 3)
        self.assertEqual(leaks["unbilled_total_czk"], "321000.00")

    def test_18_ignore_pre_horizon_oneoff_payroll_and_expected_deposits(self) -> None:
        """Jednorázové mzdy a očekávané zálohy před horizon_start se nepromítají do T+1."""
        horizon = date(2026, 12, 14)
        ds = m20.CashFlowDataset(
            opening_balance_czk=Decimal("200000.00"),
            min_reserve_czk=Decimal("100000.00"),
            payroll_obligations=(
                m20.PayrollObligation("PAY-OLD", "Historická výplata", Decimal("50000.00"), due_date=horizon - timedelta(days=10)),
                m20.PayrollObligation("PAY-NEW", "Budoucí bonus", Decimal("10000.00"), due_date=horizon + timedelta(days=3)),
            ),
            expected_deposits=(
                m20.ExpectedDeposit("ZAL-OLD", "POL-2026-00001", "Klient Old", horizon - timedelta(days=5), Decimal("80000.00"), Decimal("1.00")),
                m20.ExpectedDeposit("ZAL-NEW", "POL-2026-00002", "Klient New", horizon + timedelta(days=2), Decimal("20000.00"), Decimal("0.50")),
            ),
        )
        pred = m20.CashFlow13WeekPredictor(ds).predict(horizon_start=horizon)
        base = pred.scenarios["zakladni"]
        self.assertEqual(base.total_outflow_czk, Decimal("10000.00"))
        self.assertEqual(base.total_inflow_czk, Decimal("10000.00"))
        self.assertEqual(base.ending_balance_czk, Decimal("200000.00"))

    def test_19_reset_billed_amount_on_nefakturovano_and_svg_validation(self) -> None:
        """Vrácení fakturační osy na nefakturovano resetuje billed_amount_czk; SVG validuje rozměry."""
        self.tracker.register_case(
            case_id="POL-2026-00599",
            client_name="SVJ Reset",
            contract_value_czk=Decimal("100000.00"),
            fakturacni="vyfakturovano",
            billed_amount_czk=Decimal("100000.00"),
        )
        rec = self.tracker.update_axis("POL-2026-00599", "fakturacni", "nefakturovano")
        self.assertEqual(rec.billed_amount_czk, Decimal("0.00"))

        pred = m20.CashFlow13WeekPredictor(m20.build_demo_dataset(date(2026, 12, 14))).predict(horizon_start=date(2026, 12, 14))
        with self.assertRaises(ValueError):
            m20.render_cashflow_svg(pred, width=0, height=360)
        with self.assertRaises(ValueError):
            m20.render_cashflow_svg(pred, width=920, height=-10)

    def test_20_x05_n06_fx_conversion_and_paid_invoice_exclusion(self) -> None:
        """X05/N06: 100 000 Kč - 1 000 EUR @ 25 = 75 000 Kč; předem uhrazená faktura 1 000 Kč -> 100 000 Kč."""
        horizon = date(2026, 12, 14)

        # 1. Cizoměnová faktura 1 000 EUR s kurzem 25 -> odtok 25 000 Kč, zůstatek 75 000 Kč
        ds_eur = m20.CashFlowDataset(
            opening_balance_czk=Decimal("100000.00"),
            min_reserve_czk=Decimal("50000.00"),
            received_invoices=(
                m20.ReceivedInvoice(
                    "FP-EUR-1",
                    "Dodavatel EUR",
                    horizon + timedelta(days=2),
                    Decimal("1000.00"),
                    currency="EUR",
                    fx_rate_czk=Decimal("25"),
                ),
            ),
        )
        pred_eur = m20.CashFlow13WeekPredictor(ds_eur).predict(horizon_start=horizon)
        w1_eur = pred_eur.scenarios["zakladni"].weeks[0]
        self.assertEqual(w1_eur.total_outflow_czk, Decimal("25000.00"))
        self.assertEqual(w1_eur.closing_balance_czk, Decimal("75000.00"))

        # 2. Předem uhrazená faktura 1 000 Kč (paid_at / is_paid / payment_status='PAID') -> odtok 0 Kč, zůstatek 100 000 Kč
        ds_paid = m20.CashFlowDataset(
            opening_balance_czk=Decimal("100000.00"),
            min_reserve_czk=Decimal("50000.00"),
            received_invoices=(
                m20.ReceivedInvoice("FP-PAID-1", "Dodavatel A", horizon + timedelta(days=2), Decimal("1000.00"), is_paid=True),
                m20.ReceivedInvoice("FP-PAID-2", "Dodavatel B", horizon + timedelta(days=2), Decimal("1000.00"), paid_at=horizon - timedelta(days=2)),
                m20.ReceivedInvoice("FP-PAID-3", "Dodavatel C", horizon + timedelta(days=2), Decimal("1000.00"), payment_status="PAID"),
            ),
        )
        pred_paid = m20.CashFlow13WeekPredictor(ds_paid).predict(horizon_start=horizon)
        w1_paid = pred_paid.scenarios["zakladni"].weeks[0]
        self.assertEqual(w1_paid.total_outflow_czk, Decimal("0.00"))
        self.assertEqual(w1_paid.closing_balance_czk, Decimal("100000.00"))

        # 3. Cizoměnová faktura bez kurzu musí vyhodit ValueError (nikdy se nesmí započítat 1:1 jako CZK)
        with self.assertRaises(ValueError):
            m20.ReceivedInvoice("FP-EUR-NORATE", "Dodavatel EUR", horizon + timedelta(days=2), Decimal("1000.00"), currency="EUR")


if __name__ == "__main__":
    unittest.main(verbosity=2)
