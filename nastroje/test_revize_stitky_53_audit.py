#!/usr/bin/env python3
"""Souhrnný auditní test pro vlnu H-5:
- R1 & R2: Terénní PWA (koncepty bez duplicit, obnova po reloadu, konflikt 409, text závady v PDF)
- R3: SVJ portál (skutečné otevřitelné archivní PDF a SHA-256 shoda bez 91B vzoru)
- R4: Kniha objektu (zákaz založení termínu revize z faktury a neověřeného OCR)
- Š1 & Š2: Výroba štítků rozváděčů (skutečný tiskový soubor, otisk grafiky, zneplatnění po tisku a řízený dotisk)
- Oddělení historických instalačních vzorů od ostrých dat
"""

from __future__ import annotations

import base64
from datetime import date, timedelta
import hashlib
import importlib.util
from io import BytesIO
import json
from pathlib import Path
import re
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request

ROOT = Path(__file__).resolve().parents[1]
PROD_DIR = ROOT / "nasazeni" / "produkce"
KERNEL_DIR = ROOT / "nasazeni" / "test" / "metadata-schema-kernel"
ROZVADECE_DIR = ROOT / "nasazeni" / "test" / "inzenyring" / "rozvadece"
SANONY_DIR = ROOT / "nasazeni" / "test" / "sanony"


def _load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Nelze načíst modul z {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


pwa_mod = _load_module("h5_polarita_terenni_pwa", PROD_DIR / "polarita_terenni_pwa.py")
svj_mod = _load_module("h5_polarita_svj_portal", PROD_DIR / "polarita_svj_portal.py")
dilna_mod = _load_module("h5_polarita_dilensky_terminal", PROD_DIR / "polarita_dilensky_terminal.py")

if str(KERNEL_DIR) not in sys.path:
    sys.path.insert(0, str(KERNEL_DIR))
kniha_mod = _load_module("h5_kniha", KERNEL_DIR / "kniha.py")


def _extract_pdf_text_and_pages(pdf_bytes: bytes) -> tuple[int, str]:
    """Ověří strukturu PDF (včetně xref tabulky a stránek) a extrahuje čitelný text."""
    assert pdf_bytes.startswith(b"%PDF-"), "Soubor nezačíná hlavičkou %PDF-"
    assert b"xref" in pdf_bytes and b"startxref" in pdf_bytes and b"%%EOF" in pdf_bytes
    startxref_pos = pdf_bytes.rfind(b"startxref")
    xref_off = int(pdf_bytes[startxref_pos + len(b"startxref") :].strip().splitlines()[0])
    assert pdf_bytes[xref_off:].startswith(b"xref"), "Neplatný offset tabulky xref"

    # Pokud je k dispozici pypdf (nebo wheel v /tmp/venv), použijeme jej k plnému otevření stránek.
    try:
        from pypdf import PdfReader  # type: ignore

        reader = PdfReader(BytesIO(pdf_bytes))
        pages_count = len(reader.pages)
        text = "\n".join((p.extract_text() or "") for p in reader.pages)
        return pages_count, text
    except ImportError:
        pass

    count_match = re.search(rb"/Count\s+([1-9][0-9]*)", pdf_bytes)
    pages_count = int(count_match.group(1)) if count_match else 0
    # Extrakce řetězců uvnitř PDF operátorů `(...) Tj` z obsahových streamů
    literals = re.findall(rb"\(([^()]*(?:\\.[^()]*)*)\)\s*Tj", pdf_bytes)
    decoded_parts = []
    for raw in literals:
        txt = raw.decode("latin1").replace(r"\(", "(").replace(r"\)", ")").replace(r"\\", "\\")
        decoded_parts.append(txt)
    return pages_count, "\n".join(decoded_parts)


def _sample_photos(count: int = 5, *, today_iso: str = "2026-12-14") -> list[dict]:
    items = []
    for idx in range(1, count + 1):
        raw = f"POLARITA-H5-PHOTO-{idx}".encode("utf-8")
        items.append(
            {
                "filename": f"h5-foto-{idx:02d}.jpg",
                "captured_at": f"{today_iso}T09:{10 + idx:02d}:00+01:00",
                "gps": {"lat": 50.0755 + idx * 0.0001, "lon": 14.4378 + idx * 0.0001, "accuracy_m": 6.0},
                "content_b64": base64.b64encode(raw).decode("ascii"),
            }
        )
    return items


def _sample_signature(today_iso: str = "2026-12-14") -> dict:
    return {
        "signer_name": "Lukáš Král",
        "signed_at": f"{today_iso}T09:45:00+01:00",
        "signature_svg": (
            '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 200 80">'
            '<path d="M10 50 L60 20 L120 55" fill="none" stroke="#0f172a" stroke-width="2"/>'
            "</svg>"
        ),
        "signature_png_b64": base64.b64encode(b"\x89PNG\r\n\x1a\nH5SIGDATA").decode("ascii"),
    }


def _complete_checklist(dispatch_type: str = "revize_ez") -> dict:
    return {
        item["id"]: True
        for item in pwa_mod.CHECKLIST_TEMPLATES[dispatch_type]
        if item["required"]
    }


class TestR1R2TerenniPwa(unittest.TestCase):
    """R1 & R2: mobilní editor, koncepty bez duplicit, konflikt 409 a text závady v PDF."""

    def setUp(self) -> None:
        self.tmp_dir = tempfile.TemporaryDirectory(prefix="test_h5_pwa_")
        self.storage = Path(self.tmp_dir.name)
        self.today = date.today()
        self.valid_until = (self.today + timedelta(days=180)).isoformat()
        self.meters = {
            "MER-E2A-001": {
                "evidencni_cislo": "MER-E2A-001",
                "nazev": "Metrel EurotestXD MI 3155",
                "vyrobni_cislo": "MI3155-2026-001",
                "stav": "aktivni",
                "kalibrace_cislo": "KL-2026-0412",
                "kalibrace_platna_do": self.valid_until,
                "paperless_doc_id": 42,
                "paperless_url": "/archiv/documents/42/download/",
            }
        }
        self.engine = pwa_mod.FieldPwaEngine(storage_dir=self.storage, meters_catalog=self.meters)

    def tearDown(self) -> None:
        self.tmp_dir.cleanup()

    def _payload(self, **overrides) -> dict:
        today_iso = self.today.isoformat()
        data = {
            "client_sync_id": "draft-POL-2026-00901-1",
            "idempotency_key": "draft-POL-2026-00901-1",
            "spis_id": "POL-2026-00901",
            "protocol_id": "PROT-POL-2026-00901",
            "dispatch_type": "revize_ez",
            "technician_id": "3403",
            "locked_at": f"{today_iso}T10:15:00+01:00",
            "meter": {"evidencni_cislo": "MER-E2A-001"},
            "checklist": _complete_checklist("revize_ez"),
            "photos": _sample_photos(5, today_iso=today_iso),
            "signature": _sample_signature(today_iso),
            "voice_dictations": [
                {
                    "dictation_id": "dict-h5-01",
                    "mode": "offline_parakeet_queue",
                    "kanal_r": "FAIL_CLOSED",
                    "text_preview": "Prvotní poznámka z kontroly rozváděče.",
                }
            ],
        }
        data.update(overrides)
        return data

    def test_r1_mobile_html_updates_draft_restores_on_reload_and_handles_conflict(self) -> None:
        html = pwa_mod.render_mobile_html()
        # Koncepty podle spisu + úložiště drafts v IndexedDB
        self.assertIn('id="drafts-panel"', html)
        self.assertIn('id="drafts-list"', html)
        self.assertIn('createObjectStore("drafts", { keyPath: "spis_id" })', html)
        self.assertIn("saveOrUpdateDraftOffline", html)
        self.assertIn("restoreDraftsAndActiveForm", html)
        self.assertIn("applyDraftToForm", html)
        self.assertIn("applyChecklistAnswers", html)
        # Opakované uložení aktualizuje stávající koncept a maže duplicity pro tentýž spis
        self.assertIn("existingQueuedForSpis", html)
        self.assertIn("Pokračovat v konceptu", html)
        # UI pro zadání závady na položce checklistu a řešení konfliktu 409 dodatkem
        self.assertIn("data-defect-id", html)
        self.assertIn("data-note-id", html)
        self.assertIn('id="conflict-box"', html)
        self.assertIn('id="btn-create-amendment"', html)
        self.assertIn("Založit opravný dodatek", html)

    def test_r1_same_idempotency_key_modified_content_returns_409_conflict_and_allows_amendment(self) -> None:
        base_payload = self._payload()
        first = self.engine.sync_offline_batch(base_payload)
        self.assertFalse(first["deduplicated"])
        self.assertEqual(first["protocol_status"], "LOCKED")

        # Stejný obsah pod stejným klíčem -> idempotentní 200 deduplicated=True
        replay = self.engine.sync_offline_batch(base_payload)
        self.assertTrue(replay["deduplicated"])
        self.assertEqual(replay["protocol_sha256"], first["protocol_sha256"])

        # Změněná poznámka pod STEJNÝM idempotency klíčem -> MUSÍ vrátit HTTP 409 IDEMPOTENCY_CONFLICT!
        modified = self._payload(
            voice_dictations=[
                {
                    "dictation_id": "dict-h5-01",
                    "mode": "offline_parakeet_queue",
                    "kanal_r": "FAIL_CLOSED",
                    "text_preview": "UPRAVENÁ poznámka po zjištění závady na jističi.",
                }
            ]
        )
        with self.assertRaises(pwa_mod.FieldPwaError) as ctx:
            self.engine.sync_offline_batch(modified)
        self.assertEqual(ctx.exception.status_code, 409)
        self.assertEqual(ctx.exception.error_code, "IDEMPOTENCY_CONFLICT")
        self.assertEqual(ctx.exception.details["suggested_action"], "CREATE_AMENDMENT")
        self.assertEqual(ctx.exception.details["existing_protocol_id"], "PROT-POL-2026-00901")
        self.assertIn("voice_dictations", ctx.exception.details["changed_fields"])

        # Ověření přes živý HTTP endpoint POST /api/teren/sync -> HTTP 409
        server = pwa_mod.create_pwa_http_server(self.engine, host="127.0.0.1", port=0)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            req = urllib.request.Request(
                f"http://127.0.0.1:{port}/api/teren/sync",
                data=json.dumps(modified).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with self.assertRaises(urllib.error.HTTPError) as http_err:
                urllib.request.urlopen(req, timeout=5)
            try:
                self.assertEqual(http_err.exception.code, 409)
                err_json = json.loads(http_err.exception.read().decode("utf-8"))
            finally:
                http_err.exception.close()
            self.assertEqual(err_json["error_code"], "IDEMPOTENCY_CONFLICT")
            self.assertEqual(err_json["details"]["suggested_action"], "CREATE_AMENDMENT")

            # Založení opravného dodatku pod novým klíčem -> HTTP 200
            amendment_payload = self._payload(
                client_sync_id="dodatek-POL-2026-00901-1",
                idempotency_key="dodatek-POL-2026-00901-1",
                protocol_id=err_json["details"]["suggested_amendment_protocol_id"],
                amendment_of_protocol_id=err_json["details"]["existing_protocol_id"],
                amendment_reason="Doplnění dodatečně zjištěné závady na jističi",
                voice_dictations=modified["voice_dictations"],
            )
            req_ok = urllib.request.Request(
                f"http://127.0.0.1:{port}/api/teren/sync",
                data=json.dumps(amendment_payload).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req_ok, timeout=5) as resp:
                self.assertEqual(resp.status, 200)
                am_res = json.loads(resp.read().decode("utf-8"))
            self.assertEqual(am_res["amendment_of_protocol_id"], "PROT-POL-2026-00901")
            pdf_bytes = Path(am_res["spis_pdf_path"]).read_bytes()
            pages, pdf_text = _extract_pdf_text_and_pages(pdf_bytes)
            self.assertGreaterEqual(pages, 1)
            self.assertIn("Opravny dodatek k protokolu: PROT-POL-2026-00901", pdf_text)
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)

    def test_r2_defect_note_rendered_in_pdf_as_zavada_never_ok_and_persists_after_restart(self) -> None:
        defect_text = "Poskozeny kryt jistice FA2 a uvolneny ochranny vodic PE v rozvadeci R1"
        checklist = _complete_checklist("revize_ez")
        checklist["vizualni_prohlidka"] = {
            "checked": True,
            "defect": True,
            "defect_note": "Praskle viko svorkovnice",
        }
        checklist["poznamka_zavady"] = defect_text

        payload = self._payload(
            client_sync_id="draft-POL-2026-00902-1",
            idempotency_key="draft-POL-2026-00902-1",
            spis_id="POL-2026-00902",
            protocol_id="PROT-POL-2026-00902",
            checklist=checklist,
        )
        res = self.engine.sync_offline_batch(payload)
        self.assertTrue(res["has_defects"])
        self.assertEqual(res["defects_count"], 2)

        # Simulace restartu procesu: nová instance engine nad stejným diskovým úložištěm
        reloaded = pwa_mod.FieldPwaEngine(storage_dir=self.storage, meters_catalog=self.meters)
        saved_path = Path(reloaded._state["spis_documents"]["PROT-POL-2026-00902"])
        self.assertTrue(saved_path.is_file())
        pdf_bytes = saved_path.read_bytes()
        self.assertEqual(hashlib.sha256(pdf_bytes).hexdigest(), res["protocol_sha256"])

        pages, pdf_text = _extract_pdf_text_and_pages(pdf_bytes)
        self.assertGreaterEqual(pages, 1)
        # Položky se závadou NESMÍ být označeny jako [OK], musí mít [ZAVADA] a celý text závady!
        self.assertIn("[ZAVADA] vizualni_prohlidka:", pdf_text)
        self.assertNotIn("[OK] vizualni_prohlidka:", pdf_text)
        self.assertIn("[ZAVADA] poznamka_zavady:", pdf_text)
        self.assertNotIn("[OK] poznamka_zavady:", pdf_text)
        self.assertIn("Praskle viko svorkovnice", pdf_text)
        self.assertIn("Poskozeny kryt jistice FA2", pdf_text)
        self.assertIn("uvolneny ochranny vodic PE v rozvadeci R1", pdf_text)
        self.assertIn("ZJISTENY ZAVADY (2)", pdf_text)


class TestR3SvjArchivalPdf(unittest.TestCase):
    """R3: SVJ portál vrací reálné validní PDF shodné s archivním originálem (žádný 91B stub)."""

    def setUp(self) -> None:
        self.portal = svj_mod.SvjPortalService(qr_secret="test-h5-svj-secret-32bytes-minimum!!")
        self.session_a = svj_mod.ClientSession(
            principal_id="spravce.objA@alfa-facility.cz",
            org_id="SPRAVCE-1",
            allowed_building_ids=frozenset({"OBJ-A"}),
            realm=svj_mod.CLIENT_REALM,
            client_id=svj_mod.CLIENT_ID,
            roles=("spravce-objektu",),
        )

    def test_r3_default_document_is_real_openable_pdf_with_matching_sha256(self) -> None:
        doc = self.portal.download_document("DOC-A-01", self.session_a)
        pdf_bytes = doc["pdf_bytes"]
        self.assertGreater(len(pdf_bytes), 500, "PDF nesmí být 91bajtový neplatný vzor")
        self.assertTrue(doc["archive_verified"])
        self.assertEqual(hashlib.sha256(pdf_bytes).hexdigest(), doc["sha256"])

        pages, text = _extract_pdf_text_and_pages(pdf_bytes)
        self.assertGreaterEqual(pages, 1)
        self.assertIn("DOC-A-01", text)
        self.assertIn("OBJ-A", text)

        # Kontrola přes router + hlavička X-Content-SHA256
        self.portal.register_session_token("tok-h5-spravce-a", self.session_a)
        router = svj_mod.SvjPortalRouter(self.portal)
        st, hdrs, body = router.handle("GET", "/portal/documents/DOC-A-01", {"Authorization": "Bearer tok-h5-spravce-a"})
        self.assertEqual(st, 200)
        self.assertEqual(body, pdf_bytes)
        self.assertEqual(dict(hdrs).get("X-Content-SHA256"), doc["sha256"])

    def test_r3_registered_archival_original_matches_byte_for_byte_and_rejects_91b_stub(self) -> None:
        real_archive_pdf = (SANONY_DIR / "revize-vzor-test.pdf").read_bytes()
        expected_sha = hashlib.sha256(real_archive_pdf).hexdigest()
        reg = self.portal.register_document_pdf("DOC-A-01", real_archive_pdf, expected_sha256=expected_sha)
        self.assertEqual(reg["sha256"], expected_sha)

        downloaded = self.portal.download_document("DOC-A-01", self.session_a)
        self.assertEqual(downloaded["pdf_bytes"], real_archive_pdf)
        self.assertEqual(hashlib.sha256(downloaded["pdf_bytes"]).hexdigest(), expected_sha)
        pages, _text = _extract_pdf_text_and_pages(downloaded["pdf_bytes"])
        self.assertGreaterEqual(pages, 1)

        # 91bajtový neplatný stub musí být fail-closed odmítnut
        broken_stub = b"%PDF-1.4\n% broken stub\n1 0 obj<<>>endobj\ntrailer<<>>\n%%EOF\n"
        with self.assertRaises(svj_mod.PortalAccessError) as ctx:
            self.portal.register_document_pdf("DOC-A-01", broken_stub)
        self.assertEqual(ctx.exception.error_code, "INVALID_ARCHIVE_PDF")

        # Nesoulad SHA-256 musí být odmítnut
        with self.assertRaises(svj_mod.PortalAccessError) as ctx_sha:
            self.portal.register_document_pdf("DOC-A-01", real_archive_pdf, expected_sha256="0" * 64)
        self.assertEqual(ctx_sha.exception.error_code, "ARCHIVE_PDF_SHA256_MISMATCH")


class TestR4KnihaObjektu(unittest.TestCase):
    """R4: Kniha objektu blokuje fakturu a neověřené OCR (ke-kontrole / neovereno / pending_ocr)."""

    def test_r4_python_validator_blocks_invoice_and_unverified_ocr(self) -> None:
        rejected_cases = [
            {"dokument": 10, "stav": "ke-kontrole", "druh_dokumentu": "revizni-zprava"},
            {"dokument": 11, "stav": "ke kontrole", "druh_dokumentu": "revizni-zprava"},
            {"dokument": 12, "stav": "neovereno", "druh_dokumentu": "revizni-zprava"},
            {"dokument": 13, "stav": "pending_ocr", "druh_dokumentu": "revizni-zprava"},
            {"dokument": 14, "stav": "v-karantene", "druh_dokumentu": "revizni-zprava"},
            {"dokument": 15, "stav": "ocr-hotovo", "druh_dokumentu": "faktura"},
            {"dokument": 16, "stav": "ocr-hotovo", "druh_dokumentu": "invoice"},
            {"dokument": None, "stav": "ocr-hotovo", "druh_dokumentu": "revizni-zprava"},
        ]
        for case in rejected_cases:
            ok, _reason = kniha_mod.over_zpusobilost_prilohy(case)
            self.assertFalse(ok, msg=f"Příloha neměla projít: {case}")

        ok_valid, _ = kniha_mod.over_zpusobilost_prilohy(
            {"dokument": 20, "stav": "ocr-hotovo", "druh_dokumentu": "revizni-zprava", "druh_potvrzen": True}
        )
        self.assertTrue(ok_valid)

    def test_r4_sql_and_js_block_ke_kontrole_and_faktura(self) -> None:
        kniha_sql = (KERNEL_DIR / "kniha.sql").read_text(encoding="utf-8")
        sanony_sql = (KERNEL_DIR / "sanony.sql").read_text(encoding="utf-8")
        spisy_js = (KERNEL_DIR / "spisy.js").read_text(encoding="utf-8")
        zkouska_sql = (KERNEL_DIR / "zkouska_knihy.sql").read_text(encoding="utf-8")

        self.assertNotIn("IN ('ocr-hotovo','ke-kontrole')", kniha_sql)
        self.assertIn("p.stav = 'ocr-hotovo'", kniha_sql)
        self.assertIn("'faktura'", kniha_sql)
        self.assertIn("druh_dokumentu", sanony_sql)
        self.assertIn("oznac_druh_sanonu", sanony_sql)
        self.assertIn('r.stav === "ocr-hotovo"', spisy_js)
        self.assertIn("id_ke_kontrole", zkouska_sql)
        self.assertIn("id_faktura", zkouska_sql)


class TestS1S2VyrobaStitku(unittest.TestCase):
    """Š1 & Š2: skutečný tiskový soubor, grafický SHA-256, výrobce, zneplatnění po tisku a řízený dotisk."""

    def _prepare_signed_unit(
        self,
        *,
        unit_id: str = "U-H5-01",
        serial: str = "RH-2026-901",
        manufacturer_name: str = "",
        is_external_order: bool = False,
    ) -> tuple[dilna_mod.WorkshopTerminalService, str, date]:
        today = date(2026, 12, 14)
        ws = dilna_mod.WorkshopTerminalService()
        ws.set_person_competence(1001, True)
        ws.set_person_competence(1002, True)
        ws.register_instrument(
            {
                "evidencni_cislo": "MER-E2A-001",
                "stav": "aktivni",
                "kalibrace_cislo": "KL-2026-0412",
                "kalibrace_platna_do": (today + timedelta(days=120)).isoformat(),
            }
        )
        ws.register_unit(
            dilna_mod.SwitchboardUnit(
                unit_id=unit_id,
                case_id="POL-2026-00910",
                serial_number=serial,
                type_designation="ROZVADEC-NN-BYTOVY",
                design_verification_ref="DES-2026-00910",
                passport_ref="PAS-2026-00910-V1",
                manufacturer_name=manufacturer_name,
                is_external_order=is_external_order,
                datum_vyroby="2026-12-14",
                product_standard="vyrobkova-norma-rozvadece-nn",
                template_version="S4-LABEL-2026.2",
            )
        )
        ver = ws.open_verification(unit_id=unit_id, verifier_person_no=1002)
        for pt in dilna_mod.VERIFICATION_POINTS:
            code = pt["code"]
            if code == "SHOCK_PROTECTION_PE":
                ws.record_verification_point(
                    verification_id=ver["verification_id"],
                    point_code=code,
                    method="MEASUREMENT",
                    verdict="VYHOVUJE",
                    performed_by_person_no=1002,
                    instrument_code="MER-E2A-001",
                    measured_value="0.04",
                    measured_unit="Ohm",
                    test_date=today,
                )
            elif code == "DIELECTRIC_PROPERTIES":
                ws.record_verification_point(
                    verification_id=ver["verification_id"],
                    point_code=code,
                    method="ELECTRICAL_TEST",
                    verdict="VYHOVUJE",
                    performed_by_person_no=1002,
                    instrument_code="MER-E2A-001",
                    measured_value="500",
                    measured_unit="MOhm",
                    test_date=today,
                )
            elif code == "WIRING_FUNCTION":
                ws.record_verification_point(
                    verification_id=ver["verification_id"],
                    point_code=code,
                    method="FUNCTION_TEST",
                    verdict="VYHOVUJE",
                    performed_by_person_no=1002,
                    test_date=today,
                )
            else:
                ws.record_verification_point(
                    verification_id=ver["verification_id"],
                    point_code=code,
                    method="VISUAL",
                    verdict="VYHOVUJE",
                    performed_by_person_no=1002,
                    test_date=today,
                )
        closed = ws.close_verification(
            verification_id=ver["verification_id"],
            label_photo_keys=["garage://s4/h5/stitek.jpg"],
            test_date=today,
        )
        ws.sign_declaration_and_unlock_labels(
            declaration_id=closed["declaration"]["declaration_id"],
            signer_person_no=1001,
        )
        return ws, ver["verification_id"], today

    def test_s1_no_fake_printed_without_file_and_confirmation_graphic_sha_and_external_manufacturer(self) -> None:
        ws, _ver_id, _today = self._prepare_signed_unit()
        with tempfile.TemporaryDirectory(prefix="test_h5_labels_") as tmp:
            # 1. Volání print_label bez potvrzení fyzického tisku -> jen READY_FOR_PRINT, NE PRINTED/LABELLED!
            rendered = ws.print_label(
                unit_id="U-H5-01",
                label_type="CE_NAMEPLATE",
                person_no=1002,
                output_dir=tmp,
            )
            self.assertEqual(rendered["status"], "READY_FOR_PRINT")
            self.assertEqual(rendered["render_state"], "RENDERED")
            self.assertNotEqual(ws.units["U-H5-01"].status, "LABELLED")
            self.assertEqual(rendered["template_version"], "S4-LABEL-2026.2")
            self.assertEqual(rendered["datum_vyroby"], "2026-12-14")
            self.assertEqual(rendered["product_standard"], "vyrobkova-norma-rozvadece-nn")

            # Skutečný tiskový soubor existuje a otisk vychází z reálné grafiky (ne jen z ID)
            svg_path = Path(rendered["print_file_path"])
            self.assertTrue(svg_path.is_file())
            svg_bytes = svg_path.read_bytes()
            self.assertEqual(hashlib.sha256(svg_bytes).hexdigest(), rendered["artwork_sha256"])
            self.assertEqual(rendered["payload_hash"], rendered["artwork_sha256"])
            self.assertIn(b"S4-LABEL-2026.2", svg_bytes)
            self.assertIn(b"2026-12-14", svg_bytes)
            self.assertIn(b"vyrobkova-norma-rozvadece-nn", svg_bytes)

            # Potvrzení fyzického tisku se špatným otiskem nebo bez ID tiskárny -> 422
            with self.assertRaises(dilna_mod.TerminalProblem) as bad_sha:
                ws.confirm_label_printed(
                    unit_id="U-H5-01",
                    label_type="CE_NAMEPLATE",
                    person_no=1002,
                    print_file_sha256="0" * 64,
                    printer_job_id="PRN-001",
                )
            self.assertEqual(bad_sha.exception.status, 422)

            with self.assertRaises(dilna_mod.TerminalProblem) as no_prn:
                ws.confirm_label_printed(
                    unit_id="U-H5-01",
                    label_type="CE_NAMEPLATE",
                    person_no=1002,
                    print_file_sha256=rendered["artwork_sha256"],
                    printer_job_id="",
                )
            self.assertEqual(no_prn.exception.status, 422)

            # Správné potvrzení fyzického tisku + výslovná výstupní kontrola -> PRINTED + LABELLED
            printed = ws.confirm_label_printed(
                unit_id="U-H5-01",
                label_type="CE_NAMEPLATE",
                person_no=1002,
                print_file_sha256=rendered["artwork_sha256"],
                printer_job_id="PRN-MAIN101-42",
                photo_ref="garage://s4/h5/vytisteny-stitek.jpg",
                vystupni_kontrola_ok=True,
                kontrolor_person_no=1001,
            )
            self.assertEqual(printed["status"], "PRINTED")
            self.assertEqual(ws.units["U-H5-01"].status, "LABELLED")

        # 2. Cizí zakázka NESMÍ automaticky hardcodovat výrobce Polarita s.r.o.
        ws_ext, _, _ = self._prepare_signed_unit(
            unit_id="U-EXT-01",
            serial="EXT-2026-001",
            manufacturer_name="",
            is_external_order=True,
        )
        with self.assertRaises(dilna_mod.TerminalProblem) as ext_err:
            ws_ext.print_label(unit_id="U-EXT-01", label_type="CE_NAMEPLATE", person_no=1002)
        self.assertEqual(ext_err.exception.status, 422)
        self.assertEqual(ext_err.exception.error_code, "CHYBI_VYROBCE")

        ext_rendered = ws_ext.print_label(
            unit_id="U-EXT-01",
            label_type="CE_NAMEPLATE",
            person_no=1002,
            manufacturer_name="Elektro Partner Plzeň s.r.o.",
        )
        self.assertEqual(ext_rendered["manufacturer_name"], "Elektro Partner Plzeň s.r.o.")
        self.assertIn("Elektro Partner Plzeň s.r.o.", ext_rendered["print_file_svg"])
        self.assertNotIn("Polarita s.r.o.", ext_rendered["print_file_svg"])

        # 3. S1 šablona pas.typ + pas.py obsahuje datum výroby, výrobkovou normu, verzi šablony a parametrického výrobce
        pas_typ = (ROZVADECE_DIR / "pas.typ").read_text(encoding="utf-8")
        self.assertIn("#m.vyrobce", pas_typ)
        self.assertIn("#m.datum_vyroby", pas_typ)
        self.assertIn("#m.vyrobkova_norma", pas_typ)
        self.assertIn("#m.verze_sablony", pas_typ)

    def test_s2_void_after_print_revokes_label_tracks_recall_and_requires_controlled_reprint(self) -> None:
        ws, ver_id, today = self._prepare_signed_unit(unit_id="U-S2-01", serial="RH-2026-902")
        rendered = ws.print_label(
            unit_id="U-S2-01",
            label_type="CE_NAMEPLATE",
            person_no=1002,
            confirm_physical_print=True,
            printer_job_id="PRN-MAIN101-77",
            vystupni_kontrola_ok=True,
            kontrolor_person_no=1001,
        )
        old_label_id = rendered["label_id"]
        self.assertEqual(rendered["status"], "PRINTED")
        self.assertEqual(ws.units["U-S2-01"].status, "LABELLED")

        # Zneplatnění podkladu PO tisku -> štítek se MUSÍ přepnout do REVOKED / ZNEPLATNENO!
        voided = ws.void_passed_verification(
            verification_id=ver_id,
            confirmed_by_person_no=1001,
            reason="Dodatečná úprava hlavního jističe vyžaduje nové kusové ověření",
        )
        self.assertEqual(voided["unit_status"], "IN_VERIFICATION")
        ce_job = voided["label_jobs"]["CE_NAMEPLATE"]
        self.assertEqual(ce_job["status"], "REVOKED")
        self.assertEqual(ce_job["stav_cz"], "ZNEPLATNENO")
        self.assertEqual(ce_job["recall"]["status"], "PENDING_REMOVAL")
        self.assertEqual(ce_job["recall"]["old_label_id"], old_label_id)
        self.assertEqual(len(voided["revoked_labels"]), 1)

        # Evidence fyzického stažení starého štítku
        recall = ws.record_label_recall(
            unit_id="U-S2-01",
            label_type="CE_NAMEPLATE",
            person_no=1002,
            disposal_note="Štítek mechanicky sejmut z dvířek a skartován",
            photo_ref="garage://s4/s2/sejmuty-stitek.jpg",
        )
        self.assertEqual(recall["status"], "REMOVED")

        # Dotisk bez nového platného ověření / autorizace / vazby nesmí projít
        with self.assertRaises(dilna_mod.TerminalProblem) as err_prereq:
            ws.authorize_controlled_reprint(
                unit_id="U-S2-01",
                label_type="CE_NAMEPLATE",
                duvod="Náhrada po novém ověření",
                autorizace="DEC-1001-REPRINT-01",
                authorized_by_person_no=1001,
                nahrazuje_stitek_id=old_label_id,
            )
        self.assertEqual(err_prereq.exception.status, 422)

        # Nové platné kusové ověření + nový pas + podpis 1001
        ws.units["U-S2-01"].passport_ref = "PAS-2026-00910-V2"
        ver2 = ws.open_verification(unit_id="U-S2-01", verifier_person_no=1002)
        for pt in dilna_mod.VERIFICATION_POINTS:
            code = pt["code"]
            kwargs = {
                "verification_id": ver2["verification_id"],
                "point_code": code,
                "verdict": "VYHOVUJE",
                "performed_by_person_no": 1002,
                "test_date": today,
            }
            if code == "SHOCK_PROTECTION_PE":
                kwargs.update(method="MEASUREMENT", instrument_code="MER-E2A-001", measured_value="0.03", measured_unit="Ohm")
            elif code == "DIELECTRIC_PROPERTIES":
                kwargs.update(method="ELECTRICAL_TEST", instrument_code="MER-E2A-001", measured_value="550", measured_unit="MOhm")
            elif code == "WIRING_FUNCTION":
                kwargs.update(method="FUNCTION_TEST")
            else:
                kwargs.update(method="VISUAL")
            ws.record_verification_point(**kwargs)
        closed2 = ws.close_verification(
            verification_id=ver2["verification_id"],
            label_photo_keys=["garage://s4/s2/stitek-v2.jpg"],
            test_date=today,
        )
        ws.sign_declaration_and_unlock_labels(
            declaration_id=closed2["declaration"]["declaration_id"],
            signer_person_no=1001,
        )

        # Špatná vazba nahrazuje_stitek_id -> 422
        with self.assertRaises(dilna_mod.TerminalProblem) as bad_link:
            ws.authorize_controlled_reprint(
                unit_id="U-S2-01",
                label_type="CE_NAMEPLATE",
                duvod="Náhrada štítku po úpravě jističe",
                autorizace="DEC-1001-REPRINT-01",
                authorized_by_person_no=1001,
                nahrazuje_stitek_id="LBL-WRONG",
            )
        self.assertEqual(bad_link.exception.status, 422)

        # Řízený dotisk se všemi náležitostmi (duvod + autorizace + nahrazuje_stitek_id)
        reprint_job = ws.authorize_controlled_reprint(
            unit_id="U-S2-01",
            label_type="CE_NAMEPLATE",
            duvod="Výměna štítku po novém kusovém ověření V2",
            autorizace="DEC-1001-REPRINT-01",
            authorized_by_person_no=1001,
            nahrazuje_stitek_id=old_label_id,
        )
        self.assertEqual(reprint_job["status"], "READY")
        self.assertEqual(reprint_job["version"], 2)
        self.assertEqual(reprint_job["nahrazuje_stitek_id"], old_label_id)

        new_printed = ws.print_label(
            unit_id="U-S2-01",
            label_type="CE_NAMEPLATE",
            person_no=1002,
            confirm_physical_print=True,
            printer_job_id="PRN-MAIN101-88",
            vystupni_kontrola_ok=True,
            kontrolor_person_no=1001,
        )
        self.assertEqual(new_printed["status"], "PRINTED")
        self.assertIn(old_label_id, new_printed["print_file_svg"])
        self.assertNotEqual(new_printed["artwork_sha256"], rendered["artwork_sha256"])
        # Starý zneplatněný záznam v historii má vazbu na nahrazující štítek
        old_hist = [h for h in ws.units["U-S2-01"].label_history if h["label_id"] == old_label_id][0]
        self.assertEqual(old_hist["recall"]["status"], "REPLACED")
        self.assertEqual(old_hist["recall"]["replaced_by_label_id"], new_printed["label_id"])


class TestSampleSeparationMigration(unittest.TestCase):
    """Ověření idempotentní migrace pro oddělení historických instalačních vzorů."""

    def test_sample_migration_sql_marks_all_four_seed_records_and_creates_clean_views(self) -> None:
        mig_path = PROD_DIR / "migrace-revize-stitky-vzory.sql"
        self.assertTrue(mig_path.is_file())
        sql = mig_path.read_text(encoding="utf-8")
        for needle in (
            "is_sample BOOLEAN NOT NULL DEFAULT FALSE",
            "rezim TEXT NOT NULL DEFAULT 'OSTRY'",
            "idem-pol-2026-00101-rev1",
            "idem-pol-2026-00413-rev1",
            "VER-2026-001",
            "VER-2026-002",
            "v_pwa_protokol_ostry",
            "v_dilna_overeni_ostre",
        ):
            self.assertIn(needle, sql)


if __name__ == "__main__":
    unittest.main()
