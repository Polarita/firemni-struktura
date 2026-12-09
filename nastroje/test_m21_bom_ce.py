#!/usr/bin/env python3
"""Jednotkové testy (unittest, stdlib) pro krok M-21:
Verzované kusovníky rozváděčů (`BOM`), sklad `MAIN-101`, `3302` + `Decisions` a pas `CE`.

Testovaný modul:
  - nasazeni/produkce/polarita_bom_rozvadece.py
"""

from __future__ import annotations

from decimal import Decimal
import hashlib
import importlib.util
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
BOM_PY = ROOT / "nasazeni" / "produkce" / "polarita_bom_rozvadece.py"


def _load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Nelze načíst modul z {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


bom_mod = _load_module("polarita_bom_rozvadece", BOM_PY)


class TestVersionedBomAndCePassport(unittest.TestCase):
    """Testy M-21: verzování BOM, neměnnost v1, MAIN-101, 3302/Decisions, pas CE a CLI."""

    def _base_v1_items(self) -> list[dict[str, object]]:
        return [
            {"sku": "SKRIN-RH-36M", "quantity": 1, "position": "-A1"},
            {"sku": "VYP-HLAVNI-63A", "quantity": 1, "position": "-QS1"},
            {"sku": "CHRANIC-40A-30MA", "quantity": 2, "position": "-FA1,-FA2"},
            {"sku": "JISTIC-B16-1P", "quantity": 6, "position": "-FB1..-FB6"},
            {"sku": "SVORKOVNICE-PE-N", "quantity": 1, "position": "-X1"},
            {"sku": "LISTA-3F-12M", "quantity": 1, "position": "-W1"},
        ]

    def test_01_create_bom_v1_snapshot_and_decimal_cost(self) -> None:
        svc = bom_mod.build_demo_service()
        v1 = svc.create_bom_v1(
            case_id="POL-2026-00210",
            switchboard_serial="RH-2026-021",
            type_designation="RH-36M-NN-3x400V",
            author_pid=3401,
            items=self._base_v1_items(),
            created_at="2026-12-09T08:00:00+01:00",
        )
        self.assertEqual(v1["version_label"], "v1")
        self.assertEqual(v1["version_number"], 1)
        self.assertIsNone(v1["parent_version"])
        self.assertIsNone(v1["diff_from_parent"])
        self.assertEqual(len(v1["immutable_snapshot_sha256"]), 64)
        # 2450 + 680 + 2*890 + 6*165 + 210 + 320 = 6430.00; + 1800 + 650 = 8880.00
        self.assertEqual(v1["cost_summary"]["material_cost_czk"], "6430.00")
        self.assertEqual(v1["cost_summary"]["total_cost_czk"], "8880.00")
        # 0 + 4.20 + 2*3.60 + 6*2.10 + 0.50 + 0.40 = 24.90 W
        self.assertEqual(v1["cost_summary"]["total_power_loss_w"], "24.90")

    def test_02_duplicate_bom_id_rejected_409(self) -> None:
        svc = bom_mod.build_demo_service()
        svc.create_bom_v1(
            bom_id="BOM-RH-2026-021",
            case_id="POL-2026-00210",
            switchboard_serial="RH-2026-021",
            type_designation="RH-36M",
            author_pid=3401,
            items=self._base_v1_items(),
        )
        with self.assertRaises(bom_mod.BomProblem) as ctx:
            svc.create_bom_v1(
                bom_id="BOM-RH-2026-021",
                case_id="POL-2026-00210",
                switchboard_serial="RH-2026-021",
                type_designation="RH-36M",
                author_pid=3401,
                items=self._base_v1_items(),
            )
        self.assertEqual(ctx.exception.status, 409)
        self.assertEqual(ctx.exception.error_code, "KUSOVNIK_JIZ_EXISTUJE")

    def test_03_revise_v1_to_v2_preserves_immutable_v1_and_sha256(self) -> None:
        svc = bom_mod.build_demo_service()
        v1_before = svc.create_bom_v1(
            case_id="POL-2026-00210",
            switchboard_serial="RH-2026-021",
            type_designation="RH-36M",
            author_pid=3401,
            items=self._base_v1_items(),
            created_at="2026-12-09T08:00:00+01:00",
        )
        v1_sha_before = v1_before["immutable_snapshot_sha256"]

        v2 = svc.revise_bom(
            bom_id="BOM-RH-2026-021",
            author_pid=3402,
            change_reason="Výměna 1 jističe B16/1 za C20/1",
            replacements=[{"old_sku": "JISTIC-B16-1P", "new_sku": "JISTIC-C20-1P", "quantity": 1}],
            created_at="2026-12-09T08:15:00+01:00",
        )
        self.assertEqual(v2["version_label"], "v2")
        self.assertEqual(v2["parent_version"], "v1")
        self.assertEqual(v2["parent_sha256"], v1_sha_before)
        self.assertNotEqual(v2["immutable_snapshot_sha256"], v1_sha_before)

        v1_after = svc.get_version("BOM-RH-2026-021", "v1")
        self.assertEqual(v1_after, v1_before)
        self.assertEqual(v1_after["immutable_snapshot_sha256"], v1_sha_before)
        self.assertTrue(svc.verify_version_integrity("BOM-RH-2026-021", "v1")["valid"])

        # Mutace vráceného slovníku nesmí narušit uloženou v1
        v1_after["items"][0]["quantity"] = "999"
        v1_recheck = svc.get_version("BOM-RH-2026-021", "v1")
        self.assertEqual(v1_recheck, v1_before)
        self.assertTrue(svc.verify_version_integrity("BOM-RH-2026-021", "v1")["valid"])

    def test_04_exact_diff_v1_to_v2_added_removed_changed_delta_cost(self) -> None:
        svc = bom_mod.build_demo_service()
        svc.create_bom_v1(
            case_id="POL-2026-00210",
            switchboard_serial="RH-2026-021",
            type_designation="RH-36M",
            author_pid=3401,
            items=self._base_v1_items(),
        )
        v2 = svc.revise_bom(
            bom_id="BOM-RH-2026-021",
            author_pid=3402,
            change_reason="Posílení větve čerpadla jističem C20/1",
            replacements=[{"old_sku": "JISTIC-B16-1P", "new_sku": "JISTIC-C20-1P", "quantity": 1}],
        )
        diff = v2["diff_from_parent"]
        self.assertEqual(diff["from_version"], "v1")
        self.assertEqual(diff["to_version"], "v2")
        self.assertEqual(len(diff["added"]), 1)
        self.assertEqual(diff["added"][0]["sku"], "JISTIC-C20-1P")
        self.assertEqual(diff["added"][0]["quantity"], "1")
        self.assertEqual(diff["added"][0]["line_cost_czk"], "580.00")
        self.assertEqual(diff["removed"], [])
        self.assertEqual(len(diff["changed"]), 1)
        chg = diff["changed"][0]
        self.assertEqual(chg["sku"], "JISTIC-B16-1P")
        self.assertEqual(chg["old_quantity"], "6")
        self.assertEqual(chg["new_quantity"], "5")
        self.assertEqual(chg["delta_quantity"], "-1")
        self.assertEqual(chg["delta_cost_czk"], "-165.00")
        # 580.00 - 165.00 = +415.00 CZK; 8880 + 415 = 9295.00 CZK
        self.assertEqual(diff["delta_material_cost_czk"], "415.00")
        self.assertEqual(diff["delta_cost_czk"], "415.00")
        self.assertEqual(diff["delta_power_loss_w"], "0.70")
        self.assertEqual(v2["cost_summary"]["total_cost_czk"], "9295.00")
        self.assertEqual(svc.diff_versions("BOM-RH-2026-021", "v1", "v2"), diff)

    def test_05_multi_version_v1_v2_v3_chain_and_full_removal(self) -> None:
        svc = bom_mod.build_demo_service()
        v1 = svc.create_bom_v1(
            case_id="POL-2026-00211",
            switchboard_serial="RH-2026-022",
            type_designation="RH-36M",
            author_pid=3401,
            items=self._base_v1_items(),
        )
        v2 = svc.revise_bom(
            bom_id="BOM-RH-2026-022",
            author_pid=3402,
            change_reason="Přidán C20/1",
            replacements=[{"old_sku": "JISTIC-B16-1P", "new_sku": "JISTIC-C20-1P", "quantity": 1}],
        )
        v3 = svc.revise_bom(
            bom_id="BOM-RH-2026-022",
            author_pid=3401,
            change_reason="Odebrána lišta 3F a přidán pomocný blok",
            remove_skus=["LISTA-3F-12M"],
            add_items=[
                {
                    "sku": "POM-BLOK-DIN",
                    "name": "Rozbočovací blok DIN 80A",
                    "designation": "RB-80A",
                    "quantity": 1,
                    "unit": "ks",
                    "unit_cost_czk": "410.00",
                    "power_loss_w": "0.80",
                }
            ],
        )
        versions = svc.list_versions("BOM-RH-2026-022")
        self.assertEqual([v["version_label"] for v in versions], ["v1", "v2", "v3"])
        self.assertEqual(v3["parent_version"], "v2")
        self.assertEqual(v3["parent_sha256"], v2["immutable_snapshot_sha256"])
        self.assertEqual(v3["diff_from_parent"]["removed"][0]["sku"], "LISTA-3F-12M")
        self.assertEqual(v3["diff_from_parent"]["added"][0]["sku"], "POM-BLOK-DIN")
        # 9295 - 320 + 410 = 9385.00
        self.assertEqual(v3["cost_summary"]["total_cost_czk"], "9385.00")
        self.assertEqual(svc.get_version("BOM-RH-2026-022", "v1"), v1)
        self.assertEqual(svc.get_version("BOM-RH-2026-022", "v2"), v2)

    def test_06_decimal_precision_fractional_quantities_and_rounding(self) -> None:
        wh = bom_mod.Main101Warehouse()
        svc = bom_mod.VersionedBomService(wh, assembly_labor_czk="0.00", engineering_overhead_czk="0.00")
        v1 = svc.create_bom_v1(
            case_id="POL-2026-00212",
            switchboard_serial="RH-2026-023",
            type_designation="RH-12M",
            author_pid=3402,
            items=[
                {
                    "sku": "VODIC-CY-10",
                    "name": "Vodič CYA 10 mm2",
                    "designation": "CYA-10",
                    "quantity": "1.335",
                    "unit": "m",
                    "unit_cost_czk": "45.55",
                    "power_loss_w": "0.10",
                }
            ],
        )
        # 1.335 * 45.55 = 60.80925 -> 60.81
        self.assertEqual(v1["items"][0]["line_cost_czk"], "60.81")
        self.assertEqual(v1["cost_summary"]["material_cost_czk"], "60.81")
        self.assertEqual(v1["cost_summary"]["total_cost_czk"], "60.81")

    def test_07_main101_stock_reservation_v1_fully_reserved(self) -> None:
        svc = bom_mod.build_demo_service()
        svc.create_bom_v1(
            case_id="POL-2026-00210",
            switchboard_serial="RH-2026-021",
            type_designation="RH-36M",
            author_pid=3401,
            items=self._base_v1_items(),
        )
        res = svc.check_stock_and_reserve(bom_id="BOM-RH-2026-021", version_label="v1")
        self.assertEqual(res["warehouse_code"], "MAIN-101")
        self.assertEqual(res["reservation"]["status"], "FULLY_RESERVED")
        self.assertEqual(res["shortage_items"], [])
        self.assertIsNone(res["purchase_requisition"])
        self.assertIsNone(res["decision"])

        b16_stock = svc.warehouse.get_item("JISTIC-B16-1P")
        self.assertEqual(b16_stock["reserved_qty"], "6")
        self.assertEqual(b16_stock["available_qty"], "6")

    def test_08_main101_transition_v1_to_v2_releases_v1_and_updates_reservation(self) -> None:
        svc = bom_mod.build_demo_service()
        svc.create_bom_v1(
            case_id="POL-2026-00210",
            switchboard_serial="RH-2026-021",
            type_designation="RH-36M",
            author_pid=3401,
            items=self._base_v1_items(),
        )
        r1 = svc.check_stock_and_reserve(bom_id="BOM-RH-2026-021", version_label="v1")
        r1_id = r1["reservation"]["reservation_id"]

        svc.revise_bom(
            bom_id="BOM-RH-2026-021",
            author_pid=3402,
            change_reason="Výměna 1 jističe B16/1 -> C20/1",
            replacements=[{"old_sku": "JISTIC-B16-1P", "new_sku": "JISTIC-C20-1P", "quantity": 1}],
        )
        r2 = svc.check_stock_and_reserve(bom_id="BOM-RH-2026-021", version_label="v2")
        r2_id = r2["reservation"]["reservation_id"]

        self.assertNotEqual(r1_id, r2_id)
        self.assertTrue(r2["reservation"]["previous_reservation_released"])
        self.assertEqual(svc.warehouse.reservations[r1_id]["status"], "RELEASED")
        self.assertEqual(svc.warehouse.reservations[r1_id]["superseded_by_reservation_id"], r2_id)
        self.assertEqual(r2["reservation"]["status"], "PARTIAL_RESERVED")

        # B16/1 se snížilo z 6 na 5 rezervovaných => volných v MAIN-101 stouplo ze 6 na 7
        b16_stock = svc.warehouse.get_item("JISTIC-B16-1P")
        self.assertEqual(b16_stock["reserved_qty"], "5")
        self.assertEqual(b16_stock["available_qty"], "7")
        # Skříň zůstala rezervována jen 1x (nebyla dvojitě rezervována)
        skrin_stock = svc.warehouse.get_item("SKRIN-RH-36M")
        self.assertEqual(skrin_stock["reserved_qty"], "1")
        self.assertEqual(skrin_stock["available_qty"], "2")

    def test_09_bulk_purchase_requisition_for_3302_above_threshold_creates_pending_decision(self) -> None:
        svc = bom_mod.build_demo_service()
        svc.create_bom_v1(
            case_id="POL-2026-00210",
            switchboard_serial="RH-2026-021",
            type_designation="RH-36M",
            author_pid=3401,
            items=self._base_v1_items(),
        )
        svc.revise_bom(
            bom_id="BOM-RH-2026-021",
            author_pid=3402,
            change_reason="Výměna B16/1 -> C20/1",
            replacements=[{"old_sku": "JISTIC-B16-1P", "new_sku": "JISTIC-C20-1P", "quantity": 1}],
        )
        res = svc.check_stock_and_reserve(bom_id="BOM-RH-2026-021", version_label="v2")
        req = res["purchase_requisition"]
        dec = res["decision"]

        self.assertIsNotNone(req)
        self.assertEqual(req["assignee_pid"], 3302)
        self.assertEqual(req["assignee_sysid"], "nakupci")
        self.assertEqual(req["assignee_name"], "Petra Veselá")
        self.assertEqual(req["status"], "pending")
        self.assertTrue(req["exceeds_limit"])
        self.assertEqual(req["estimated_total_czk"], "580.00")
        self.assertEqual(req["items"][0]["sku"], "JISTIC-C20-1P")
        self.assertEqual(req["items"][0]["shortage_qty"], "1")

        self.assertIsNotNone(dec)
        self.assertEqual(dec["status"], "pending")
        self.assertEqual(dec["approver_pid"], 1001)
        self.assertEqual(dec["assignee_pid"], 3302)
        self.assertEqual(dec["amount_czk"], "580.00")
        self.assertEqual(req["decision_id"], dec["decision_id"])

    def test_10_bulk_purchase_requisition_multiple_shortages_aggregated(self) -> None:
        svc = bom_mod.build_demo_service()
        # Skříní je v MAIN-101 3 ks, objednáme 5 ks (chybí 2 ks * 2450 = 4900) + C20/1 (chybí 2 ks * 580 = 1160)
        svc.create_bom_v1(
            case_id="POL-2026-00215",
            switchboard_serial="RH-2026-025",
            type_designation="RH-SESTAVA",
            author_pid=3401,
            items=[
                {"sku": "SKRIN-RH-36M", "quantity": 5},
                {"sku": "JISTIC-C20-1P", "quantity": 2},
            ],
        )
        res = svc.check_stock_and_reserve(bom_id="BOM-RH-2026-025", version_label="v1")
        req = res["purchase_requisition"]
        self.assertEqual(len(svc.purchase_requisitions), 1)
        self.assertEqual(req["item_count"], 2)
        self.assertEqual(req["estimated_total_czk"], "6060.00")
        self.assertEqual(svc.warehouse.get_item("SKRIN-RH-36M")["reserved_qty"], "3")
        self.assertEqual(svc.warehouse.get_item("SKRIN-RH-36M")["available_qty"], "0")

    def test_11_below_threshold_purchase_requisition_no_decisions_entry(self) -> None:
        svc = bom_mod.build_demo_service(purchase_decisions_threshold_czk="500.00")
        svc.warehouse.register_item(
            sku="SVORKA-DIN-16",
            name="Svorka řadová DIN 16mm2",
            designation="RSA-16",
            unit="ks",
            on_hand_qty=0,
            unit_cost_czk="45.00",
        )
        svc.create_bom_v1(
            case_id="POL-2026-00216",
            switchboard_serial="RH-2026-026",
            type_designation="RH-12M",
            author_pid=3401,
            items=[{"sku": "SVORKA-DIN-16", "quantity": 4}],
        )
        res = svc.check_stock_and_reserve(bom_id="BOM-RH-2026-026", version_label="v1")
        req = res["purchase_requisition"]
        self.assertIsNotNone(req)
        self.assertEqual(req["assignee_pid"], 3302)
        self.assertFalse(req["exceeds_limit"])
        self.assertEqual(req["status"], "APPROVED_WITHIN_LIMIT")
        self.assertEqual(req["estimated_total_czk"], "180.00")
        self.assertIsNone(res["decision"])
        self.assertEqual(svc.decisions, [])

    def test_12_decisions_approval_restricted_to_1001(self) -> None:
        svc = bom_mod.build_demo_service()
        svc.create_bom_v1(
            case_id="POL-2026-00217",
            switchboard_serial="RH-2026-027",
            type_designation="RH-36M",
            author_pid=3401,
            items=[{"sku": "JISTIC-C20-1P", "quantity": 2}],
        )
        res = svc.check_stock_and_reserve(bom_id="BOM-RH-2026-027", version_label="v1")
        dec_id = res["decision"]["decision_id"]

        with self.assertRaises(bom_mod.BomProblem) as ctx:
            svc.approve_decision(decision_id=dec_id, approver_pid=3302)
        self.assertEqual(ctx.exception.status, 403)
        self.assertEqual(ctx.exception.error_code, "VYHRAZENO_1001")

        approved = svc.approve_decision(decision_id=dec_id, approver_pid=1001, note="Schváleno jednatelem")
        self.assertEqual(approved["status"], "approved")
        self.assertEqual(approved["approved_by_pid"], 1001)
        self.assertEqual(svc.purchase_requisitions[0]["status"], "APPROVED")

    def test_13_generate_ce_passport_pdf_v14_valid_and_deterministic(self) -> None:
        svc = bom_mod.build_demo_service()
        svc.create_bom_v1(
            case_id="POL-2026-00210",
            switchboard_serial="RH-2026-021",
            type_designation="RH-36M",
            author_pid=3401,
            items=self._base_v1_items(),
            created_at="2026-12-09T09:00:00+01:00",
        )
        p1 = svc.generate_ce_passport_pdf(bom_id="BOM-RH-2026-021", version_label="v1")
        p2 = svc.generate_ce_passport_pdf(bom_id="BOM-RH-2026-021", version_label="v1")

        pdf1 = p1["pdf_bytes"]
        self.assertTrue(pdf1.startswith(b"%PDF-1.4\n"))
        self.assertIn(b"\nxref\n", pdf1)
        self.assertTrue(pdf1.endswith(b"%%EOF\n"))
        self.assertEqual(pdf1, p2["pdf_bytes"])
        self.assertEqual(p1["passport_sha256"], p2["passport_sha256"])
        self.assertEqual(p1["pdf_sha256"], hashlib.sha256(pdf1).hexdigest())

    def test_14_ce_passport_pdf_contains_v2_replaced_breaker_cost_and_draft_1001(self) -> None:
        svc = bom_mod.build_demo_service()
        svc.create_bom_v1(
            case_id="POL-2026-00210",
            switchboard_serial="RH-2026-021",
            type_designation="RH-36M-NN-3x400V",
            author_pid=3401,
            items=self._base_v1_items(),
        )
        svc.revise_bom(
            bom_id="BOM-RH-2026-021",
            author_pid=3402,
            change_reason="Výměna 1 jističe B16/1 za C20/1",
            replacements=[{"old_sku": "JISTIC-B16-1P", "new_sku": "JISTIC-C20-1P", "quantity": 1}],
        )
        svc.check_stock_and_reserve(bom_id="BOM-RH-2026-021", version_label="v2")
        pas = svc.generate_ce_passport_pdf(bom_id="BOM-RH-2026-021", version_label="v2")
        txt = pas["pdf_bytes"].decode("latin1")

        self.assertIn("POL-2026-00210", txt)
        self.assertIn("RH-2026-021", txt)
        self.assertIn("bom_version: v2", txt)
        self.assertIn(pas["bom_sha256"], txt)
        self.assertIn("JISTIC-C20-1P", txt)
        self.assertIn("C20/1", txt)
        self.assertIn("9295.00 CZK", txt)
        self.assertIn(pas["passport_sha256"], txt)
        self.assertIn("stav: DRAFT | k podpisu jednatele: 1001", txt)
        self.assertEqual(pas["draft_declaration"]["status"], "DRAFT")
        self.assertEqual(pas["draft_declaration"]["requires_signature_pid"], 1001)

    def test_15_ce_passport_pdf_write_to_disk_and_v1_vs_v2_distinct_hashes(self) -> None:
        svc = bom_mod.build_demo_service()
        svc.create_bom_v1(
            case_id="POL-2026-00210",
            switchboard_serial="RH-2026-021",
            type_designation="RH-36M",
            author_pid=3401,
            items=self._base_v1_items(),
        )
        pas_v1 = svc.generate_ce_passport_pdf(bom_id="BOM-RH-2026-021", version_label="v1")

        svc.revise_bom(
            bom_id="BOM-RH-2026-021",
            author_pid=3402,
            change_reason="Výměna B16/1 -> C20/1",
            replacements=[{"old_sku": "JISTIC-B16-1P", "new_sku": "JISTIC-C20-1P", "quantity": 1}],
        )
        with tempfile.TemporaryDirectory() as tmpdir:
            out_pdf = Path(tmpdir) / "pas-rh-2026-021-v2.pdf"
            pas_v2 = svc.generate_ce_passport_pdf(
                bom_id="BOM-RH-2026-021",
                version_label="v2",
                output_path=out_pdf,
            )
            self.assertTrue(out_pdf.is_file())
            disk_bytes = out_pdf.read_bytes()
            self.assertEqual(disk_bytes, pas_v2["pdf_bytes"])
            self.assertTrue(disk_bytes.startswith(b"%PDF-1.4"))

        self.assertNotEqual(pas_v1["bom_sha256"], pas_v2["bom_sha256"])
        self.assertNotEqual(pas_v1["passport_sha256"], pas_v2["passport_sha256"])
        self.assertNotEqual(pas_v1["pdf_sha256"], pas_v2["pdf_sha256"])

    def test_16_validation_guards_and_error_codes(self) -> None:
        svc = bom_mod.build_demo_service()
        with self.assertRaises(bom_mod.BomProblem) as e1:
            svc.create_bom_v1(
                case_id="BAD-CASE",
                switchboard_serial="RH-2026-021",
                type_designation="RH-36M",
                author_pid=3401,
                items=self._base_v1_items(),
            )
        self.assertEqual(e1.exception.error_code, "NEPLATNY_SPIS")

        with self.assertRaises(bom_mod.BomProblem) as e2:
            svc.create_bom_v1(
                case_id="POL-2026-00210",
                switchboard_serial="RH-2026-021",
                type_designation="RH-36M",
                author_pid=3401,
                items=[],
            )
        self.assertEqual(e2.exception.error_code, "PRAZDNY_KUSOVNIK")

        with self.assertRaises(bom_mod.BomProblem) as e3:
            svc.create_bom_v1(
                case_id="POL-2026-00210",
                switchboard_serial="RH-2026-021",
                type_designation="RH-36M",
                author_pid=999,
                items=self._base_v1_items(),
            )
        self.assertEqual(e3.exception.error_code, "NEPLATNA_OSOBA")

    def test_17_main101_atomic_rollback_on_reservation_error(self) -> None:
        wh = bom_mod.Main101Warehouse()
        wh.register_item(
            sku="JISTIC-B16-1P",
            name="Jistič B16/1",
            unit="ks",
            on_hand_qty=10,
            unit_cost_czk="165.00",
        )
        with self.assertRaises(bom_mod.BomProblem):
            wh.reserve_components(
                case_id="POL-2026-00210",
                bom_id="BOM-ERR",
                bom_version="v1",
                bom_sha256="a" * 64,
                switchboard_serial="RH-2026-099",
                items=[
                    {"sku": "JISTIC-B16-1P", "quantity": 4, "unit_cost_czk": "165.00"},
                    {"sku": "INVALID SKU WITH SPACES", "quantity": 1, "unit_cost_czk": "100.00"},
                ],
            )
        self.assertEqual(wh.get_item("JISTIC-B16-1P")["reserved_qty"], "0")
        self.assertEqual(wh.reservations, {})

    def test_18_cli_demo_dod_json_end_to_end(self) -> None:
        proc = subprocess.run(
            [sys.executable, str(BOM_PY), "--demo-dod", "--json"],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, msg=proc.stderr)
        data = json.loads(proc.stdout)
        self.assertEqual(data["status"], "ok")
        self.assertEqual(data["release"], "Polarita-3.35")
        self.assertEqual(data["switchboard_serial"], "RH-2026-021")
        self.assertEqual(data["warehouse_code"], "MAIN-101")
        self.assertTrue(data["v1"]["v1_unchanged"])
        self.assertEqual(data["v1"]["v1_sha256"], data["v1"]["v1_sha256_after_v2"])
        self.assertEqual(data["v2"]["diff"]["delta_cost_czk"], "415.00")
        self.assertEqual(data["v2"]["cost_summary"]["total_cost_czk"], "9295.00")
        self.assertTrue(data["v2"]["previous_reservation_released"])
        self.assertEqual(data["purchase_requisition_3302"]["assignee_pid"], 3302)
        self.assertEqual(data["decision_pending"]["status"], "pending")
        self.assertTrue(data["ce_passport"]["pdf_header_valid"])
        self.assertTrue(data["ce_passport"]["pdf_contains_v2"])
        self.assertTrue(data["ce_passport"]["pdf_contains_replaced_breaker"])
        self.assertEqual(data["ce_passport"]["declaration"]["status"], "DRAFT")
        self.assertEqual(data["ce_passport"]["declaration"]["requires_signature_pid"], 1001)

    def test_19_reserve_qty_positive_no_double_approve_diff_metadata_and_pdf_ascii(self) -> None:
        wh = bom_mod.Main101Warehouse()
        with self.assertRaises(ValueError):
            wh.reserve_components(
                case_id="POL-2026-00210",
                bom_id="BOM-ZERO",
                bom_version="v1",
                bom_sha256="b" * 64,
                switchboard_serial="RH-2026-098",
                items=[{"sku": "JISTIC-B16-1P", "quantity": 0, "unit_cost_czk": "165.00"}],
            )
        with self.assertRaises(ValueError):
            wh.reserve_components(
                case_id="POL-2026-00210",
                bom_id="BOM-NEG",
                bom_version="v1",
                bom_sha256="c" * 64,
                switchboard_serial="RH-2026-097",
                items=[{"sku": "JISTIC-B16-1P", "quantity": -2, "unit_cost_czk": "165.00"}],
            )

        svc = bom_mod.build_demo_service()
        svc.create_bom_v1(
            case_id="POL-2026-00217",
            switchboard_serial="RH-2026-027",
            type_designation="RH-36M",
            author_pid=3401,
            items=[{"sku": "JISTIC-C20-1P", "quantity": 2}],
        )
        res = svc.check_stock_and_reserve(bom_id="BOM-RH-2026-027", version_label="v1")
        dec_id = res["decision"]["decision_id"]
        svc.approve_decision(decision_id=dec_id, approver_pid=1001)
        with self.assertRaises(bom_mod.BomProblem) as ctx:
            svc.approve_decision(decision_id=dec_id, approver_pid=1001)
        self.assertEqual(ctx.exception.status, 409)

        old_ver = {
            "version_label": "v1",
            "items": [{
                "sku": "SKU-1", "name": "Stary", "designation": "D1",
                "unit": "ks", "manufacturer": "A", "power_loss_w": "1.00",
                "quantity": "1", "unit_cost_czk": "100.00", "line_cost_czk": "100.00",
            }],
            "cost_summary": {"total_cost_czk": "100.00", "material_cost_czk": "100.00", "total_power_loss_w": "1.00"},
        }
        new_items = [{
            "sku": "SKU-1", "name": "Novy", "designation": "D1",
            "unit": "bal", "manufacturer": "B", "power_loss_w": "2.50",
            "quantity": "1", "unit_cost_czk": "100.00", "line_cost_czk": "100.00",
        }]
        diff = bom_mod.VersionedBomService._compute_diff(
            old_ver,
            new_items,
            {"total_cost_czk": "100.00", "material_cost_czk": "100.00", "total_power_loss_w": "2.50"},
            "v2",
        )
        self.assertEqual(len(diff["changed"]), 1)
        self.assertEqual(diff["changed"][0]["new_manufacturer"], "B")
        self.assertEqual(diff["changed"][0]["new_power_loss_w"], "2.50")

        self.assertEqual(bom_mod._pdf_ascii_cz("A—B–C „test“ 40°C · OK"), 'A-B-C "test" 40 degC * OK')
        pages = bom_mod._build_pdf_v14_pages([(False, "X" * 120)], "Test")
        self.assertEqual(pages[0].count(b" Tj"), 3)  # header + 2 wrapped lines


if __name__ == "__main__":
    unittest.main(verbosity=2)
