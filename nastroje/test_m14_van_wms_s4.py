#!/usr/bin/env python3
"""Jednotkové testy (unittest, stdlib) pro krok M-14:
Dodávkový „Jednoduchý sklad“ (`VAN-*`), čtečka `GS1` a dílenský terminál (`S4`).

Testované moduly:
  - nasazeni/produkce/polarita_van_wms.py
  - nasazeni/produkce/polarita_dilensky_terminal.py
"""

from __future__ import annotations

from datetime import date, datetime, timedelta
from decimal import Decimal
import importlib.util
import json
from pathlib import Path
import subprocess
import sys
import unittest

ROOT = Path(__file__).resolve().parents[1]
PROD_DIR = ROOT / "nasazeni" / "produkce"

VAN_WMS_PY = PROD_DIR / "polarita_van_wms.py"
TERMINAL_PY = PROD_DIR / "polarita_dilensky_terminal.py"


def _load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Nelze načíst modul z {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


van_wms = _load_module("polarita_van_wms", VAN_WMS_PY)
terminal_s4 = _load_module("polarita_dilensky_terminal", TERMINAL_PY)


class TestVanWmsAndGs1(unittest.TestCase):
    """Testy GS1 dekodéru, skladu VAN-*, kabelových bubnů, marží a prahu Decisions."""

    def test_01_parse_gs1_parenthesized_all_supported_ais(self) -> None:
        code = "(01)08594001234561(10)LOT26A(21)SN-9001(3103)012500(37)6"
        parsed = van_wms.parse_gs1_code(code)
        self.assertEqual(parsed["notation"], "parenthesized")
        self.assertEqual(parsed["gtin"], "08594001234561")
        self.assertEqual(parsed["lot"], "LOT26A")
        self.assertEqual(parsed["serial_number"], "SN-9001")
        self.assertEqual(parsed["measure_ai"], "3103")
        self.assertEqual(parsed["measure_value"], "12.5")
        self.assertEqual(parsed["quantity"], 6)
        self.assertEqual(parsed["warnings"], [])

    def test_02_parse_gs1_fnc1_raw_notation_with_symbology_prefix(self) -> None:
        fnc1 = "\x1d"
        raw = f"]d2010859400987654110LOT26B{fnc1}21SN-77{fnc1}31020350003712"
        parsed = van_wms.parse_gs1_code(raw)
        self.assertEqual(parsed["notation"], "fnc1")
        self.assertEqual(parsed["symbology"], "]d2")
        self.assertEqual(parsed["gtin"], "08594009876541")
        self.assertEqual(parsed["lot"], "LOT26B")
        self.assertEqual(parsed["serial_number"], "SN-77")
        self.assertEqual(parsed["measure_value"], "350")
        self.assertEqual(parsed["quantity"], 12)

    def test_03_parse_gs1_invalid_code_raises_400(self) -> None:
        for bad in ("", "   ", "(01)123", "99NEPLATNY"):
            with self.subTest(bad=bad):
                with self.assertRaises(van_wms.VanWmsProblem) as ctx:
                    van_wms.parse_gs1_code(bad)
                self.assertEqual(ctx.exception.status, 400)
                self.assertEqual(ctx.exception.error_code, "NEPLATNY_GS1_KOD")

    def test_04_van_issue_3_items_computes_cost_and_gross_margin(self) -> None:
        svc = van_wms.build_demo_dod_service()
        res = svc.issue_to_case(
            van_code="VAN-01",
            case_id="POL-2026-00101",
            person_no=1002,
            items=[
                {"gs1_code": "(01)08594001234561(10)LOT26CYKY01(3103)012500", "length_m": "12.500"},
                {"gs1_code": "(01)08594009876541(10)LOT26JIST08(21)SN-JIST-01(37)4", "quantity": 4},
                {"sku": "CHRANIC-40A-30MA", "quantity": 1},
            ],
        )
        self.assertEqual(res["status"], "APPLIED")
        self.assertFalse(res["decisions_required"])
        self.assertEqual(len(res["lines"]), 3)
        # 12.5 * 24 + 4 * 145 + 1 * 890 = 300 + 580 + 890 = 1770.00
        self.assertEqual(res["batch_cost_czk"], "1770.00")
        fin = res["case_financials"]
        self.assertEqual(fin["material_cost_czk"], "1770.00")
        # 6400 + 1770 = 8170.00; 28500 - 8170 = 20330.00
        self.assertEqual(fin["total_cost_czk"], "8170.00")
        self.assertEqual(fin["gross_margin_czk"], "20330.00")
        self.assertEqual(fin["gross_margin_pct"], "71.33")
        self.assertEqual(len(svc.audit_log), 1)

    def test_05_cable_drum_precision_in_mm_and_meters(self) -> None:
        svc = van_wms.build_demo_dod_service()
        res1 = svc.issue_to_case(
            van_code="VAN-01",
            case_id="POL-2026-00101",
            person_no=1002,
            items=[{"sku": "KAB-CYKY-3X15-BUBEN", "length_mm": 1250}],
        )
        line1 = res1["lines"][0]
        self.assertEqual(line1["issued_mm"], 1250)
        self.assertEqual(line1["remaining_mm_after"], 98750)
        self.assertEqual(line1["remaining_m_after"], "98.750")
        self.assertEqual(line1["line_cost_czk"], "30.00")

        res2 = svc.issue_to_case(
            van_code="VAN-01",
            case_id="POL-2026-00101",
            person_no=1002,
            items=[{"sku": "KAB-CYKY-3X15-BUBEN", "length_m": "0.750"}],
        )
        line2 = res2["lines"][0]
        self.assertEqual(line2["issued_mm"], 750)
        self.assertEqual(line2["remaining_mm_after"], 98000)
        self.assertEqual(line2["remaining_m_after"], "98.000")

    def test_06_negative_stock_rejected_422_and_rolls_back_atomically(self) -> None:
        svc = van_wms.build_demo_dod_service()
        with self.assertRaises(van_wms.VanWmsProblem) as ctx:
            svc.issue_to_case(
                van_code="VAN-01",
                case_id="POL-2026-00101",
                person_no=1002,
                items=[
                    {"sku": "JIST-B16-1P", "quantity": 2},
                    {"sku": "KAB-CYKY-3X15-BUBEN", "length_mm": 150000},
                ],
            )
        self.assertEqual(ctx.exception.status, 422)
        self.assertEqual(ctx.exception.error_code, "NEDOSTATEK_ZASOBY")
        # Atomický rollback: první položka nesmí být odečtena ani promítnuta do spisu
        self.assertEqual(svc.get_stock_item("VAN-01", "JIST-B16-1P").quantity, Decimal("12"))
        self.assertEqual(svc.cases["POL-2026-00101"].material_cost_czk, Decimal("0.00"))

    def test_07_decisions_threshold_and_mutations_pending_only(self) -> None:
        svc = van_wms.VanWmsService(decisions_threshold_czk=Decimal("1000.00"))
        svc.register_case(van_wms.CaseFinancialState("POL-2026-00101", "Zakázka", Decimal("30000.00")))
        svc.register_stock_item(
            van_wms.VanStockItem(
                van_code="VAN-01",
                sku="CHRANIC-40A-30MA",
                name="Chránič",
                gtin="08594005556664",
                unit="ks",
                unit_cost_czk=Decimal("890.00"),
                unit_price_czk=Decimal("1290.00"),
                quantity=Decimal("10"),
            )
        )
        # Výdej 2 ks = 1780 CZK > 1000 CZK -> jde jako pending do Decisions bez odpisu skladu
        res = svc.issue_to_case(
            van_code="VAN-01",
            case_id="POL-2026-00101",
            person_no=1002,
            items=[{"sku": "CHRANIC-40A-30MA", "quantity": 2}],
        )
        self.assertEqual(res["status"], "PENDING_DECISIONS")
        self.assertTrue(res["decisions_required"])
        self.assertEqual(res["decision"]["status"], "pending")
        self.assertEqual(svc.get_stock_item("VAN-01", "CHRANIC-40A-30MA").quantity, Decimal("10"))

        reorder = svc.propose_reorder(van_code="VAN-01", sku="CHRANIC-40A-30MA", quantity=5, person_no=1002, reason="Doplnění")
        writeoff = svc.propose_writeoff(van_code="VAN-01", sku="CHRANIC-40A-30MA", quantity=1, person_no=1002, reason="Poškozený obal při přepravě")
        price_mut = svc.propose_price_mutation(van_code="VAN-01", sku="CHRANIC-40A-30MA", new_unit_price_czk="1350.00", person_no=1002, reason="Úprava ceníku dodavatele")
        for prop in (reorder, writeoff, price_mut):
            self.assertEqual(prop["status"], "pending")
            self.assertTrue(prop["mutation_confirm_required"])
        self.assertEqual(svc.get_stock_item("VAN-01", "CHRANIC-40A-30MA").unit_price_czk, Decimal("1290.00"))

    def test_08_render_van_wms_html_contains_gs1_and_drums(self) -> None:
        svc = van_wms.build_demo_dod_service()
        html_out = van_wms.render_van_wms_html(svc, van_code="VAN-01", case_id="POL-2026-00101")
        self.assertIn("Jednoduchý sklad VAN-01", html_out)
        self.assertIn("GS1 skener", html_out)
        self.assertIn("Kabelové bubny (mm / m)", html_out)
        self.assertIn("BUB-VAN01-01", html_out)


class TestWorkshopTerminalAndRentalS4(unittest.TestCase):
    """Testy dílenského terminálu rozváděčů a půjčovny měřidel/elektrocentrál (S4)."""

    def _setup_workshop(self, cal_days_offset: int = 120) -> tuple[terminal_s4.WorkshopTerminalService, date]:
        today = date(2026, 12, 8)
        ws = terminal_s4.WorkshopTerminalService()
        ws.set_person_competence(1002, True)
        ws.set_person_competence(1003, False)
        ws.register_instrument(
            {
                "evidencni_cislo": "MER-E2A-001",
                "nazev": "Metrel EurotestXD MI 3155",
                "stav": "aktivni",
                "kalibrace_cislo": "KL-2026-0412",
                "kalibrace_platna_do": (today + timedelta(days=cal_days_offset)).isoformat(),
            }
        )
        ws.register_unit(
            terminal_s4.SwitchboardUnit(
                unit_id="U-01",
                case_id="POL-2026-00101",
                serial_number="RZ-2026-00010",
                type_designation="ROZVADEC-NN-BYTOVY",
                design_verification_ref="DES-OK-01",
                required_serialized_bom=["BOM-RCD-1"],
            )
        )
        ws.scan_component(
            unit_id="U-01",
            bom_line_ref="BOM-RCD-1",
            gtin="08594005556664",
            serial_number="SN-RCD-10",
            person_no=1002,
        )
        return ws, today

    def _fill_all_pass_points(
        self,
        ws: terminal_s4.WorkshopTerminalService,
        ver_id: str,
        today: date,
        instrument_code: str = "MER-E2A-001",
    ) -> None:
        for pt in terminal_s4.VERIFICATION_POINTS:
            code = pt["code"]
            if code == "SHOCK_PROTECTION_PE":
                ws.record_verification_point(
                    verification_id=ver_id,
                    point_code=code,
                    method="MEASUREMENT",
                    verdict="VYHOVUJE",
                    performed_by_person_no=1002,
                    instrument_code=instrument_code,
                    measured_value="0.03",
                    measured_unit="Ohm",
                    test_date=today,
                )
            elif code == "DIELECTRIC_PROPERTIES":
                ws.record_verification_point(
                    verification_id=ver_id,
                    point_code=code,
                    method="ELECTRICAL_TEST",
                    verdict="VYHOVUJE",
                    performed_by_person_no=1002,
                    instrument_code=instrument_code,
                    measured_value="520.0",
                    measured_unit="MOhm",
                    test_date=today,
                )
            elif code == "WIRING_FUNCTION":
                ws.record_verification_point(
                    verification_id=ver_id,
                    point_code=code,
                    method="FUNCTION_TEST",
                    verdict="VYHOVUJE",
                    performed_by_person_no=1002,
                    test_date=today,
                )
            else:
                ws.record_verification_point(
                    verification_id=ver_id,
                    point_code=code,
                    method="VISUAL",
                    verdict="VYHOVUJE",
                    performed_by_person_no=1002,
                    test_date=today,
                )

    def test_09_workshop_prerequisites_duplicate_sn_and_competence_hard_stop(self) -> None:
        ws, _ = self._setup_workshop()
        # Nezpůsobilá osoba 1003 nesmí otevřít ověření
        with self.assertRaises(terminal_s4.TerminalProblem) as ctx1:
            ws.open_verification(unit_id="U-01", verifier_person_no=1003)
        self.assertEqual(ctx1.exception.status, 422)
        self.assertEqual(ctx1.exception.error_code, "OSOBA_NEZPUSOBILA")

        # Stejné S/N přístroje v druhém rozváděči je odmítnuto
        ws.register_unit(
            terminal_s4.SwitchboardUnit(
                unit_id="U-02",
                case_id="POL-2026-00102",
                serial_number="RZ-2026-00011",
                type_designation="ROZVADEC-NN-BYTOVY",
                design_verification_ref=None,
            )
        )
        with self.assertRaises(terminal_s4.TerminalProblem) as ctx2:
            ws.scan_component(
                unit_id="U-02",
                bom_line_ref="BOM-RCD-1",
                gtin="08594005556664",
                serial_number="SN-RCD-10",
                person_no=1002,
            )
        self.assertEqual(ctx2.exception.status, 422)
        self.assertEqual(ctx2.exception.error_code, "DUPLICITNI_SN")

        # Rozváděč bez ověření návrhu (vč. oteplení výpočtem) nelze otevřít
        with self.assertRaises(terminal_s4.TerminalProblem) as ctx3:
            ws.open_verification(unit_id="U-02", verifier_person_no=1002)
        self.assertEqual(ctx3.exception.status, 422)
        self.assertEqual(ctx3.exception.error_code, "CHYBI_OVERENI_NAVRHU")

    def test_10_workshop_pe_and_insulation_require_instrument_and_sha256_protocol(self) -> None:
        ws, today = self._setup_workshop()
        ver = ws.open_verification(unit_id="U-01", verifier_person_no=1002)
        ver_id = ver["verification_id"]

        # Bod PE bez měřidla musí selhat
        with self.assertRaises(terminal_s4.TerminalProblem) as ctx:
            ws.record_verification_point(
                verification_id=ver_id,
                point_code="SHOCK_PROTECTION_PE",
                method="VISUAL",
                verdict="VYHOVUJE",
                performed_by_person_no=1002,
                test_date=today,
            )
        self.assertEqual(ctx.exception.status, 422)
        self.assertEqual(ctx.exception.error_code, "POVINNE_MERIDLO")

        self._fill_all_pass_points(ws, ver_id, today)
        closed = ws.close_verification(
            verification_id=ver_id,
            label_photo_keys=["garage://s4/U-01/stitek.jpg"],
            online_with_server=True,
            test_date=today,
        )
        self.assertEqual(closed["overall_verdict"], "VYHOVUJE")
        self.assertEqual(len(closed["protocol_sha256"]), 64)
        self.assertEqual(closed["declaration"]["status"], "DRAFT")
        self.assertFalse(closed["declaration"]["signed_by_ai_allowed"])

        # ai (3701) nesmí podepsat prohlášení o shodě
        with self.assertRaises(terminal_s4.TerminalProblem) as sign_err:
            ws.sign_declaration_and_unlock_labels(
                declaration_id=closed["declaration"]["declaration_id"],
                signer_person_no=3701,
            )
        self.assertEqual(sign_err.exception.status, 403)

    def test_11_workshop_expired_instrument_hard_stop_422(self) -> None:
        ws, today = self._setup_workshop(cal_days_offset=-2)
        ver = ws.open_verification(unit_id="U-01", verifier_person_no=1002)
        with self.assertRaises(terminal_s4.TerminalProblem) as ctx:
            ws.record_verification_point(
                verification_id=ver["verification_id"],
                point_code="DIELECTRIC_PROPERTIES",
                method="ELECTRICAL_TEST",
                verdict="VYHOVUJE",
                performed_by_person_no=1002,
                instrument_code="MER-E2A-001",
                measured_value="500",
                measured_unit="MOhm",
                test_date=today,
            )
        self.assertEqual(ctx.exception.status, 422)
        self.assertEqual(ctx.exception.error_code, "KALIBRACE_PROPADLA")

    def test_12_workshop_void_verification_atomically_locks_ready_labels(self) -> None:
        ws, today = self._setup_workshop()
        ver = ws.open_verification(unit_id="U-01", verifier_person_no=1002)
        self._fill_all_pass_points(ws, ver["verification_id"], today)
        closed = ws.close_verification(
            verification_id=ver["verification_id"],
            label_photo_keys=["garage://s4/U-01/stitek.jpg"],
            test_date=today,
        )
        unlocked = ws.sign_declaration_and_unlock_labels(
            declaration_id=closed["declaration"]["declaration_id"],
            signer_person_no=1001,
        )
        self.assertEqual(unlocked["label_jobs"]["CE_NAMEPLATE"]["status"], "READY")

        voided = ws.void_passed_verification(
            verification_id=ver["verification_id"],
            confirmed_by_person_no=1001,
            reason="Dodatečně zjištěna chyba zkušební svorky",
        )
        self.assertEqual(voided["verification_status"], "VOIDED")
        self.assertEqual(voided["label_jobs"]["CE_NAMEPLATE"]["status"], "BLOCKED")
        self.assertEqual(voided["label_jobs"]["PHE_BASIS"]["status"], "BLOCKED")
        with self.assertRaises(terminal_s4.TerminalProblem) as print_err:
            ws.print_label(unit_id="U-01", label_type="CE_NAMEPLATE", person_no=1002)
        self.assertEqual(print_err.exception.status, 422)

    def test_13_workshop_operations_and_idempotent_replay(self) -> None:
        ws, _ = self._setup_workshop()
        r1 = ws.record_operation_event(
            unit_id="U-01",
            operation_id="OP-1",
            person_no=1002,
            kind="START",
            idempotency_key="offline-key-1",
        )
        self.assertEqual(r1["status"], "RUNNING")
        r_dup = ws.record_operation_event(
            unit_id="U-01",
            operation_id="OP-1",
            person_no=1002,
            kind="START",
            idempotency_key="offline-key-1",
        )
        self.assertEqual(r_dup["status"], "IDEMPOTENT_REPLAY")
        # Jedna osoba nesmí mít spuštěnou druhou souběžnou operaci
        with self.assertRaises(terminal_s4.TerminalProblem) as ctx:
            ws.record_operation_event(
                unit_id="U-01",
                operation_id="OP-2",
                person_no=1002,
                kind="START",
                idempotency_key="offline-key-2",
            )
        self.assertEqual(ctx.exception.status, 409)
        self.assertEqual(ctx.exception.error_code, "SOUBEZNA_OPERACE")

    def _setup_rental(self, cal_days_offset: int = 90) -> tuple[terminal_s4.RentalService, date]:
        today = date(2026, 12, 8)
        rent = terminal_s4.RentalService(min_photos=4)
        rent.register_asset(
            {
                "evidencni_cislo": "MER-E2A-001",
                "nazev": "Metrel EurotestXD MI 3155",
                "category": "NETWORK_ANALYZER",
                "serial_number": "MI3155-01",
                "stav": "aktivni",
                "kalibrace_cislo": "KL-2026-0412",
                "kalibrace_platna_do": (today + timedelta(days=cal_days_offset)).isoformat(),
                "accessories": ["Vodice", "Krokosvorky"],
            }
        )
        rent.register_asset(
            {
                "evidencni_cislo": "GEN-15KVA-01",
                "nazev": "Elektrocentrála 15 kVA",
                "category": "GENERATOR",
                "serial_number": "EC-2026-15",
                "stav": "aktivni",
                "kalibrace_cislo": "REV-2026-100",
                "kalibrace_platna_do": (today + timedelta(days=cal_days_offset)).isoformat(),
                "accessories": ["Kabel 400V", "Zemnici tyc"],
            }
        )
        rent.register_renter({"renter_id": "R-01", "renter_type": "CERTIFIED_PARTNER_SUB", "status": "APPROVED"})
        rent.register_price_list(
            {
                "price_list_id": "PL-APPROVED",
                "status": "APPROVED",
                "lines": {
                    "NETWORK_ANALYZER": {"daily_rate_czk": "950.00", "deposit_amount_czk": "10000.00"},
                    "GENERATOR": {"daily_rate_czk": "1800.00", "deposit_amount_czk": "15000.00"},
                },
            }
        )
        return rent, today

    def test_14_rental_calibration_lock_expired_and_expires_mid_rental(self) -> None:
        rent_exp, today = self._setup_rental(cal_days_offset=-1)
        p_from = datetime(2026, 12, 9, 8, 0, tzinfo=terminal_s4.PRAGUE_TZ)
        p_to = datetime(2026, 12, 11, 8, 0, tzinfo=terminal_s4.PRAGUE_TZ)
        with self.assertRaises(terminal_s4.TerminalProblem) as ctx1:
            rent_exp.request_rental(
                case_id="POL-2026-00201",
                asset_code="MER-E2A-001",
                renter_id="R-01",
                period_from=p_from,
                period_to=p_to,
                today=today,
            )
        self.assertEqual(ctx1.exception.status, 422)
        self.assertEqual(ctx1.exception.error_code, "KALIBRACE_PROPADLA")

        # Kalibrace vyprší v průběhu rezervace (platí jen +2 dny, rezervace končí +3 dny)
        rent_mid, _ = self._setup_rental(cal_days_offset=2)
        with self.assertRaises(terminal_s4.TerminalProblem) as ctx2:
            rent_mid.request_rental(
                case_id="POL-2026-00202",
                asset_code="MER-E2A-001",
                renter_id="R-01",
                period_from=p_from,
                period_to=p_to,
                today=today,
            )
        self.assertEqual(ctx2.exception.status, 422)
        self.assertEqual(ctx2.exception.error_code, "KALIBRACE_VYPRSI_BEHEM_REZERVACE")

    def test_15_rental_collision_and_internal_revision_preemption(self) -> None:
        rent, today = self._setup_rental()
        p_from = datetime(2026, 12, 10, 8, 0, tzinfo=terminal_s4.PRAGUE_TZ)
        p_to = datetime(2026, 12, 12, 8, 0, tzinfo=terminal_s4.PRAGUE_TZ)
        req = rent.request_rental(
            case_id="POL-2026-00203",
            asset_code="MER-E2A-001",
            renter_id="R-01",
            period_from=p_from,
            period_to=p_to,
            today=today,
        )
        res_id = req["reservation"]["reservation_id"]
        # Překrývající se druhá výpůjčka musí selhat 409
        with self.assertRaises(terminal_s4.TerminalProblem) as col_err:
            rent.request_rental(
                case_id="POL-2026-00204",
                asset_code="MER-E2A-001",
                renter_id="R-01",
                period_from=p_from + timedelta(hours=2),
                period_to=p_to,
                today=today,
            )
        self.assertEqual(col_err.exception.status, 409)
        self.assertEqual(col_err.exception.error_code, "KOLIZE_KALENDARE")

        # Interní revizní výjezd vytlačí nepotvrzenou žádost (REQUESTED -> PREEMPTED)
        pre = rent.register_internal_booking(
            asset_code="MER-E2A-001",
            case_id="POL-2026-00205",
            period_from=p_from,
            period_to=p_to,
            kind="INTERNAL_REVISION",
        )
        self.assertIn(res_id, pre["preempted_reservations"])
        self.assertEqual(rent.reservations[res_id]["status"], "PREEMPTED")

    def test_16_rental_generator_full_lifecycle_motohodiny_deposit_and_invoice(self) -> None:
        rent, today = self._setup_rental()
        p_from = datetime(2026, 12, 10, 8, 0, tzinfo=terminal_s4.PRAGUE_TZ)
        p_to = datetime(2026, 12, 13, 8, 0, tzinfo=terminal_s4.PRAGUE_TZ)
        req = rent.request_rental(
            case_id="POL-2026-00210",
            asset_code="GEN-15KVA-01",
            renter_id="R-01",
            period_from=p_from,
            period_to=p_to,
            today=today,
        )
        res_id = req["reservation"]["reservation_id"]
        rent.confirm_rental(
            reservation_id=res_id,
            price_list_id="PL-APPROVED",
            confirmed_decisions_ref="DEC-1001-GEN-01",
            confirmed_by_person_no=1001,
            deposit_received=True,
            today=today,
        )
        # Chybějící motohodiny u elektrocentrály musí selhat 422
        with self.assertRaises(terminal_s4.TerminalProblem) as mh_err:
            rent.create_and_seal_protocol(
                reservation_id=res_id,
                direction="HANDOVER",
                polarita_person_no=1002,
                renter_signer_ref="SUB-01",
                condition="OK",
                accessories_check={"Kabel 400V": True, "Zemnici tyc": True},
                photo_keys=["g://1.jpg", "g://2.jpg", "g://3.jpg", "g://4.jpg"],
            )
        self.assertEqual(mh_err.exception.error_code, "CHYBI_MOTOHODINY")

        p_a = rent.create_and_seal_protocol(
            reservation_id=res_id,
            direction="HANDOVER",
            polarita_person_no=1002,
            renter_signer_ref="SUB-01",
            condition="OK",
            accessories_check={"Kabel 400V": True, "Zemnici tyc": True},
            photo_keys=["g://1.jpg", "g://2.jpg", "g://3.jpg", "g://4.jpg"],
            operating_hours="142.5",
            fuel_level_percent=100,
        )
        self.assertEqual(p_a["status"], "SEALED")
        ho = rent.hand_over_rental(reservation_id=res_id, today=today)
        self.assertEqual(ho["asset"]["status"], "OUT_RENTAL")

        # Náhrada protokolu nesmí zaměnit směr HANDOVER vs RETURN
        with self.assertRaises(terminal_s4.TerminalProblem) as rep_err:
            rent.create_and_seal_protocol(
                reservation_id=res_id,
                direction="RETURN",
                polarita_person_no=1002,
                renter_signer_ref="SUB-01",
                condition="OK",
                accessories_check={"Kabel 400V": True, "Zemnici tyc": True},
                photo_keys=["g://r1.jpg", "g://r2.jpg", "g://r3.jpg", "g://r4.jpg"],
                operating_hours="164.0",
                fuel_level_percent=75,
                supersedes_protocol_id=p_a["protocol_id"],
            )
        self.assertEqual(rep_err.exception.error_code, "NEPLATNA_NAHRADA_PROTOKOLU")

        rent.create_and_seal_protocol(
            reservation_id=res_id,
            direction="RETURN",
            polarita_person_no=1002,
            renter_signer_ref="SUB-01",
            condition="WEAR",
            accessories_check={"Kabel 400V": True, "Zemnici tyc": True},
            photo_keys=["g://r1.jpg", "g://r2.jpg", "g://r3.jpg", "g://r4.jpg"],
            operating_hours="164.0",
            fuel_level_percent=75,
        )
        tb = rent.take_back_rental(reservation_id=res_id)
        self.assertEqual(tb["asset"]["status"], "RETURN_INSPECTION")
        closed = rent.close_rental(reservation_id=res_id)
        self.assertEqual(closed["reservation"]["status"], "CLOSED")
        self.assertEqual(closed["booking"]["status"], "RELEASED")
        self.assertEqual(closed["invoice_draft_decision"]["payload"]["net_amount_czk"], "5400.00")

    def test_17_render_terminal_html_touch_kiosk(self) -> None:
        ws, _ = self._setup_workshop()
        rent, _ = self._setup_rental()
        html_out = terminal_s4.render_terminal_html(ws, rent, station_code="KIOSK-101-01")
        self.assertIn("Dílenský terminál rozváděčů", html_out)
        self.assertIn("START operace", html_out)
        self.assertIn("Checklist kusového ověření (9 bodů)", html_out)
        self.assertIn("MER-E2A-001", html_out)

    def test_18_cli_van_wms_demo_dod_json(self) -> None:
        proc = subprocess.run(
            [sys.executable, str(VAN_WMS_PY), "--demo-dod", "--json"],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, msg=proc.stderr)
        data = json.loads(proc.stdout)
        self.assertEqual(data["status"], "ok")
        self.assertEqual(data["issued_count"], 3)
        self.assertTrue(data["negative_stock_guard"]["rejected"])
        self.assertEqual(data["cable_drums"][0]["remaining_mm"], 87500)
        self.assertEqual(data["issue_result"]["case_financials"]["gross_margin_czk"], "20330.00")

    def test_19_cli_dilensky_terminal_demo_dod_json(self) -> None:
        proc = subprocess.run(
            [sys.executable, str(TERMINAL_PY), "--demo-dod", "--json"],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, msg=proc.stderr)
        data = json.loads(proc.stdout)
        self.assertEqual(data["status"], "ok")
        self.assertEqual(data["routine_verification"]["overall_verdict"], "VYHOVUJE")
        self.assertEqual(len(data["routine_verification"]["protocol_sha256"]), 64)
        self.assertEqual(data["rental_valid_instrument"]["asset_code"], "MER-E2A-001")
        self.assertTrue(data["rental_expired_calibration_guard"]["rejected"])
        self.assertEqual(
            data["rental_expired_calibration_guard"]["response"]["error_code"],
            "KALIBRACE_PROPADLA",
        )

    def test_20_security_regressions_voided_resurrection_and_van_wms_guards(self) -> None:
        # 1. VOIDED / CLOSED_PASS verifikace nesmí jít znovu uzavřít (409), ani podepsat znovu (409)
        ws, today = self._setup_workshop()
        ver = ws.open_verification(unit_id="U-01", verifier_person_no=1002)
        self._fill_all_pass_points(ws, ver["verification_id"], today)
        closed = ws.close_verification(
            verification_id=ver["verification_id"],
            label_photo_keys=["garage://s4/U-01/stitek.jpg"],
            test_date=today,
        )
        with self.assertRaises(terminal_s4.TerminalProblem) as reclose_err:
            ws.close_verification(
                verification_id=ver["verification_id"],
                label_photo_keys=["garage://s4/U-01/stitek.jpg"],
                test_date=today,
            )
        self.assertEqual(reclose_err.exception.status, 409)

        ws.sign_declaration_and_unlock_labels(
            declaration_id=closed["declaration"]["declaration_id"],
            signer_person_no=1001,
        )
        with self.assertRaises(terminal_s4.TerminalProblem) as resign_err:
            ws.sign_declaration_and_unlock_labels(
                declaration_id=closed["declaration"]["declaration_id"],
                signer_person_no=1001,
            )
        self.assertEqual(resign_err.exception.status, 409)

        ws.void_passed_verification(
            verification_id=ver["verification_id"],
            confirmed_by_person_no=1001,
            reason="Test zákazu vzkříšení zneplatněného ověření",
        )
        with self.assertRaises(terminal_s4.TerminalProblem) as voided_reclose_err:
            ws.close_verification(
                verification_id=ver["verification_id"],
                label_photo_keys=["garage://s4/U-01/stitek.jpg"],
                test_date=today,
            )
        self.assertEqual(voided_reclose_err.exception.status, 409)

        # 2. create_and_seal_protocol nesmí přepsat orig["status"] = SUPERSEDED, když selže validace nového protokolu
        rent, r_today = self._setup_rental()
        p_from = datetime(2026, 12, 10, 8, 0, tzinfo=terminal_s4.PRAGUE_TZ)
        p_to = datetime(2026, 12, 12, 8, 0, tzinfo=terminal_s4.PRAGUE_TZ)
        req = rent.request_rental(
            case_id="POL-2026-00299",
            asset_code="GEN-15KVA-01",
            renter_id="R-01",
            period_from=p_from,
            period_to=p_to,
            today=r_today,
        )
        res_id = req["reservation"]["reservation_id"]
        rent.confirm_rental(
            reservation_id=res_id,
            price_list_id="PL-APPROVED",
            confirmed_decisions_ref="DEC-1001-GEN-99",
            confirmed_by_person_no=1001,
            deposit_received=True,
            today=r_today,
        )
        orig_proto = rent.create_and_seal_protocol(
            reservation_id=res_id,
            direction="HANDOVER",
            polarita_person_no=1002,
            renter_signer_ref="SUB-01",
            condition="OK",
            accessories_check={"Kabel 400V": True},
            photo_keys=["g://1.jpg", "g://2.jpg", "g://3.jpg", "g://4.jpg"],
            operating_hours="100.0",
            fuel_level_percent=90,
        )
        with self.assertRaises(terminal_s4.TerminalProblem) as fail_sup:
            rent.create_and_seal_protocol(
                reservation_id=res_id,
                direction="HANDOVER",
                polarita_person_no=1002,
                renter_signer_ref="SUB-01",
                condition="OK",
                accessories_check={"Kabel 400V": True},
                photo_keys=["g://only-one.jpg"],
                operating_hours="100.0",
                fuel_level_percent=90,
                supersedes_protocol_id=orig_proto["protocol_id"],
            )
        self.assertEqual(fail_sup.exception.status, 422)
        self.assertEqual(rent.protocols[orig_proto["protocol_id"]]["status"], "SEALED")

        # 3. VanWmsService: idempotency_key, záporné hodnoty a přísné find_by_gs1
        svc = van_wms.build_demo_dod_service()
        before_qty = svc.get_stock_item("VAN-01", "JIST-B16-1P").quantity
        r1 = svc.issue_to_case(
            van_code="VAN-01",
            case_id="POL-2026-00101",
            person_no=1002,
            items=[{"sku": "JIST-B16-1P", "quantity": 2}],
            idempotency_key="van-idem-001",
        )
        r2 = svc.issue_to_case(
            van_code="VAN-01",
            case_id="POL-2026-00101",
            person_no=1002,
            items=[{"sku": "JIST-B16-1P", "quantity": 2}],
            idempotency_key="van-idem-001",
        )
        self.assertFalse(r1["idempotent_replay"])
        self.assertTrue(r2["idempotent_replay"])
        self.assertEqual(r1["movement_id"], r2["movement_id"])
        self.assertEqual(svc.get_stock_item("VAN-01", "JIST-B16-1P").quantity, before_qty - Decimal("2"))

        with self.assertRaises(van_wms.VanWmsProblem):
            van_wms.VanStockItem("VAN-01", "BAD-QTY", "X", "08594001234561", "ks", Decimal("10"), Decimal("20"), quantity=Decimal("-1"))
        with self.assertRaises(van_wms.VanWmsProblem):
            van_wms.VanStockItem("VAN-01", "BAD-COST", "X", "08594001234561", "ks", Decimal("-10"), Decimal("20"), quantity=Decimal("1"))
        with self.assertRaises(van_wms.VanWmsProblem):
            van_wms.CaseFinancialState("POL-2026-00199", "Bad", Decimal("-100"))

        with self.assertRaises(van_wms.VanWmsProblem) as gtin_err:
            svc.find_by_gs1("VAN-01", {"lot": "LOT26JIST08"})
        self.assertEqual(gtin_err.exception.status, 400)
        with self.assertRaises(van_wms.VanWmsProblem) as lot_err:
            svc.find_by_gs1("VAN-01", {"gtin": "08594009876541", "lot": "NEEXISTUJICI-LOT"})
        self.assertEqual(lot_err.exception.status, 404)


if __name__ == "__main__":
    unittest.main(verbosity=2)
