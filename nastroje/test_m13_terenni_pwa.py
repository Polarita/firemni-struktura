#!/usr/bin/env python3
"""Jednotkové testy (unittest, stdlib) pro krok M-13:
Offline-first terénní PWA pro revizní a montážní techniky.

Testovaný modul:
  - nasazeni/produkce/polarita_terenni_pwa.py
"""

from __future__ import annotations

import base64
from datetime import date, timedelta
import hashlib
import importlib.util
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request

ROOT = Path(__file__).resolve().parents[1]
PROD_DIR = ROOT / "nasazeni" / "produkce"
PWA_PY = PROD_DIR / "polarita_terenni_pwa.py"


def _load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Nelze načíst modul z {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


pwa_mod = _load_module("polarita_terenni_pwa", PWA_PY)


def _sample_photos(count: int = 5, *, today_iso: str = "2026-05-10") -> list[dict]:
    items = []
    for idx in range(1, count + 1):
        raw = f"POLARITA-TEST-PHOTO-{idx}".encode("utf-8")
        items.append(
            {
                "filename": f"foto-{idx:02d}.jpg",
                "captured_at": f"{today_iso}T08:{10 + idx:02d}:00+02:00",
                "gps": {"lat": 50.0755 + idx * 0.0001, "lon": 14.4378 + idx * 0.0001, "accuracy_m": 8.0},
                "content_b64": base64.b64encode(raw).decode("ascii"),
            }
        )
    return items


def _sample_signature() -> dict:
    return {
        "signer_name": "Lukáš Král",
        "signed_at": "2026-05-10T08:45:00+02:00",
        "signature_svg": (
            '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 200 80">'
            '<path d="M10 50 L60 20 L120 55" fill="none" stroke="#0f172a" stroke-width="2"/>'
            "</svg>"
        ),
        "signature_png_b64": base64.b64encode(b"\x89PNG\r\n\x1a\nSIGDATA").decode("ascii"),
    }


def _complete_checklist(dispatch_type: str) -> dict[str, bool]:
    return {
        item["id"]: True
        for item in pwa_mod.CHECKLIST_TEMPLATES[dispatch_type]
        if item["required"]
    }


class TestM13TerenniPwa(unittest.TestCase):
    """Komplexní testy offline-first terénní PWA a synchronizačního jádra M-13."""

    def setUp(self) -> None:
        self.tmp_dir = tempfile.TemporaryDirectory(prefix="test_m13_")
        self.storage = Path(self.tmp_dir.name)
        self.today = date.today()
        self.valid_until = (self.today + timedelta(days=180)).isoformat()
        self.expired_date = (self.today - timedelta(days=5)).isoformat()
        self.engine = pwa_mod.FieldPwaEngine(
            storage_dir=self.storage,
            meters_catalog={
                "MER-E2A-001": {
                    "evidencni_cislo": "MER-E2A-001",
                    "nazev": "Metrel EurotestXD MI 3155",
                    "vyrobni_cislo": "MI3155-2026-001",
                    "stav": "aktivni",
                    "kalibrace_cislo": "KL-2026-0412",
                    "kalibrace_platna_do": self.valid_until,
                    "paperless_doc_id": 42,
                    "paperless_url": "/archiv/documents/42/download/",
                },
                "MER-E2A-EXP": {
                    "evidencni_cislo": "MER-E2A-EXP",
                    "nazev": "Expirované měřidlo",
                    "vyrobni_cislo": "EXP-001",
                    "stav": "aktivni",
                    "kalibrace_cislo": "KL-2024-0001",
                    "kalibrace_platna_do": self.expired_date,
                    "paperless_doc_id": 11,
                    "paperless_url": "/archiv/documents/11/download/",
                },
            },
            dispatches_catalog={
                "POL-2026-00413": {
                    "spis_id": "POL-2026-00413",
                    "dispatch_type": "revize_ez",
                    "technician_id": "3403",
                    "scheduled_date": self.today.isoformat(),
                    "meter_code": "MER-E2A-001",
                }
            },
        )

    def tearDown(self) -> None:
        self.tmp_dir.cleanup()

    def _valid_batch(self, **overrides) -> dict:
        payload = {
            "client_sync_id": "sync-POL-2026-00413-001",
            "idempotency_key": "sync-POL-2026-00413-001",
            "spis_id": "POL-2026-00413",
            "protocol_id": "PROT-POL-2026-00413",
            "dispatch_type": "revize_ez",
            "technician_id": "3403",
            "locked_at": f"{self.today.isoformat()}T10:15:00+02:00",
            "meter": {"evidencni_cislo": "MER-E2A-001"},
            "checklist": _complete_checklist("revize_ez"),
            "photos": _sample_photos(5, today_iso=self.today.isoformat()),
            "signature": _sample_signature(),
            "voice_dictations": [
                {
                    "dictation_id": "dict-001",
                    "mode": "offline_parakeet_queue",
                    "kanal_r": "FAIL_CLOSED",
                    "text_preview": "Rozváděč v suterénu zkontrolován, bez závad.",
                    "audio_b64": base64.b64encode(b"RIFF-TEST-WAV").decode("ascii"),
                }
            ],
        }
        payload.update(overrides)
        return payload

    def test_01_pwa_manifest_service_worker_indexeddb_and_offline_ui(self) -> None:
        bundle = pwa_mod.build_pwa_bundle()
        manifest = json.loads(bundle["manifest.webmanifest"])
        self.assertEqual(manifest["start_url"], "/teren")
        self.assertEqual(manifest["display"], "standalone")
        self.assertEqual(manifest["version"], "3.35")

        sw_js = bundle["sw.js"]
        self.assertIn("polarita_field_pwa_v1", sw_js)
        self.assertIn("caches.match(req)", sw_js)
        self.assertIn("OFFLINE_FALLBACK_URL", sw_js)
        self.assertIn("/teren/offline", sw_js)

        html = bundle["teren.html"]
        self.assertIn("polarita_field_pwa_v1", html)
        self.assertIn("indexedDB.open", html)
        self.assertIn("Letadlo / Offline", html)
        self.assertIn('capture="environment"', html)
        self.assertIn('id="signature-pad"', html)
        self.assertIn("Parakeet", html)
        self.assertIn("Kanál R = FAIL_CLOSED", html)

    def test_02_morning_download_dispatches_for_offline_work(self) -> None:
        pack = self.engine.download_daily_dispatches("3403", target_date=self.today.isoformat())
        self.assertTrue(pack["offline_ready"])
        self.assertEqual(pack["pwa_idb_name"], "polarita_field_pwa_v1")
        self.assertEqual(pack["kanal_r"], "FAIL_CLOSED")
        self.assertEqual(len(pack["dispatches"]), 1)
        self.assertEqual(pack["dispatches"][0]["spis_id"], "POL-2026-00413")
        self.assertEqual(pack["dispatches"][0]["meter_snapshot"]["kalibrace_cislo"], "KL-2026-0412")

    def test_03_server_checklist_enforcement_missing_required_returns_422(self) -> None:
        incomplete = _complete_checklist("revize_ez")
        del incomplete["izolacni_odpor"]
        payload = self._valid_batch(checklist=incomplete)

        with self.assertRaises(pwa_mod.FieldPwaError) as ctx:
            self.engine.sync_offline_batch(payload)

        self.assertEqual(ctx.exception.status_code, 422)
        self.assertEqual(ctx.exception.error_code, "CHECKLIST_NEKOMPLETNI")
        self.assertIn("izolacni_odpor", ctx.exception.details["missing_items"])
        self.assertEqual(self.engine.count_spis_pdfs(), 0)

    def test_04_checklist_supported_for_montaz_rozvadece_and_havarie_p1(self) -> None:
        for idx, dispatch_type in enumerate(("montaz_rozvadece", "havarie_p1"), 1):
            with self.subTest(dispatch_type=dispatch_type):
                spis_id = f"POL-2026-0050{idx}"
                res = self.engine.sync_offline_batch(
                    self._valid_batch(
                        client_sync_id=f"sync-{spis_id}",
                        idempotency_key=f"sync-{spis_id}",
                        spis_id=spis_id,
                        protocol_id=f"PROT-{spis_id}",
                        dispatch_type=dispatch_type,
                        checklist=_complete_checklist(dispatch_type),
                    )
                )
                self.assertEqual(res["protocol_status"], "LOCKED")
                self.assertEqual(res["dispatch_type"], dispatch_type)

    def test_05_calibration_lock_expired_meter_returns_422(self) -> None:
        payload = self._valid_batch(meter={"evidencni_cislo": "MER-E2A-EXP"})
        with self.assertRaises(pwa_mod.FieldPwaError) as ctx:
            self.engine.sync_offline_batch(payload)

        self.assertEqual(ctx.exception.status_code, 422)
        self.assertEqual(ctx.exception.error_code, "KALIBRACE_PROPADLA")
        self.assertEqual(ctx.exception.details["evidencni_cislo"], "MER-E2A-EXP")
        self.assertEqual(self.engine.count_spis_pdfs(), 0)

    def test_06_calibration_lock_inactive_meter_returns_422(self) -> None:
        self.engine.register_meter(
            {
                "evidencni_cislo": "MER-E2A-SRV",
                "nazev": "Měřidlo v servisu",
                "stav": "servis",
                "kalibrace_cislo": "KL-2026-0999",
                "kalibrace_platna_do": self.valid_until,
            }
        )
        payload = self._valid_batch(meter={"evidencni_cislo": "MER-E2A-SRV"})
        with self.assertRaises(pwa_mod.FieldPwaError) as ctx:
            self.engine.sync_offline_batch(payload)

        self.assertEqual(ctx.exception.status_code, 422)
        self.assertEqual(ctx.exception.error_code, "KALIBRACE_PROPADLA")

    def test_07_photos_require_minimum_five_with_gps_and_compute_sha256(self) -> None:
        fewer_photos = _sample_photos(4, today_iso=self.today.isoformat())
        with self.assertRaises(pwa_mod.FieldPwaError) as ctx_count:
            self.engine.sync_offline_batch(self._valid_batch(photos=fewer_photos))
        self.assertEqual(ctx_count.exception.status_code, 422)
        self.assertEqual(ctx_count.exception.error_code, "FOTODOKUMENTACE_NEKOMPLETNI")

        no_gps_photos = _sample_photos(5, today_iso=self.today.isoformat())
        del no_gps_photos[2]["gps"]
        with self.assertRaises(pwa_mod.FieldPwaError) as ctx_gps:
            self.engine.sync_offline_batch(self._valid_batch(photos=no_gps_photos))
        self.assertEqual(ctx_gps.exception.status_code, 422)
        self.assertEqual(ctx_gps.exception.error_code, "FOTODOKUMENTACE_NEKOMPLETNI")

        res = self.engine.sync_offline_batch(self._valid_batch())
        self.assertEqual(res["photos_count"], 5)
        expected_first_sha = hashlib.sha256(b"POLARITA-TEST-PHOTO-1").hexdigest()
        self.assertEqual(res["photo_sha256s"][0], expected_first_sha)

    def test_08_photo_sha256_mismatch_rejected(self) -> None:
        tampered = _sample_photos(5, today_iso=self.today.isoformat())
        tampered[0]["sha256"] = "0" * 64
        with self.assertRaises(pwa_mod.FieldPwaError) as ctx:
            self.engine.sync_offline_batch(self._valid_batch(photos=tampered))
        self.assertEqual(ctx.exception.status_code, 422)
        self.assertEqual(ctx.exception.error_code, "FOTODOKUMENTACE_NEKOMPLETNI")

    def test_09_finger_signature_required_svg_or_png(self) -> None:
        with self.assertRaises(pwa_mod.FieldPwaError) as ctx:
            self.engine.sync_offline_batch(self._valid_batch(signature={"signer_name": "Lukáš Král"}))
        self.assertEqual(ctx.exception.status_code, 422)
        self.assertEqual(ctx.exception.error_code, "PODPIS_CHYBI")

        svg_only = self.engine.sync_offline_batch(
            self._valid_batch(
                client_sync_id="sync-svg-only",
                idempotency_key="sync-svg-only",
                spis_id="POL-2026-00414",
                protocol_id="PROT-POL-2026-00414",
                signature={
                    "signer_name": "Lukáš Král",
                    "signed_at": f"{self.today.isoformat()}T09:00:00+02:00",
                    "signature_svg": '<svg xmlns="http://www.w3.org/2000/svg"><path d="M0 0 L40 40"/></svg>',
                },
            )
        )
        self.assertEqual(len(svg_only["signature_sha256"]), 64)

    def test_10_offline_voice_dictation_queued_for_parakeet_and_kanal_r_fail_closed(self) -> None:
        res = self.engine.sync_offline_batch(self._valid_batch())
        self.assertEqual(res["kanal_r"], "FAIL_CLOSED")
        self.assertEqual(res["parakeet_zone"], "sandbox_airgap")
        self.assertEqual(len(res["parakeet_queue_refs"]), 1)

        job_file = self.storage / "parakeet_queue" / "dict-001.json"
        self.assertTrue(job_file.is_file())
        job_meta = json.loads(job_file.read_text(encoding="utf-8"))
        self.assertEqual(job_meta["target_engine"], "parakeet")
        self.assertEqual(job_meta["target_zone"], "sandbox_airgap")
        self.assertEqual(job_meta["kanal_r"], "FAIL_CLOSED")
        self.assertFalse(job_meta["kanal_r_evaluated"])

        bad_dictation = [
            {
                "dictation_id": "dict-bad",
                "mode": "offline_parakeet_queue",
                "kanal_r": "ALLOW",
                "emotion_analysis": True,
            }
        ]
        with self.assertRaises(pwa_mod.FieldPwaError) as ctx:
            self.engine.sync_offline_batch(
                self._valid_batch(
                    client_sync_id="sync-bad-kanal-r",
                    idempotency_key="sync-bad-kanal-r",
                    spis_id="POL-2026-00415",
                    protocol_id="PROT-POL-2026-00415",
                    voice_dictations=bad_dictation,
                )
            )
        self.assertEqual(ctx.exception.status_code, 422)
        self.assertEqual(ctx.exception.error_code, "KANAL_R_FAIL_CLOSED")

    def test_11_immutable_pdf_v14_structure_and_deterministic_sha256(self) -> None:
        res = self.engine.sync_offline_batch(self._valid_batch())
        spis_pdf = Path(res["spis_pdf_path"])
        paperless_pdf = Path(res["paperless_pdf_path"])
        self.assertTrue(spis_pdf.is_file())
        self.assertTrue(paperless_pdf.is_file())

        pdf_bytes = spis_pdf.read_bytes()
        self.assertEqual(pdf_bytes, paperless_pdf.read_bytes())
        self.assertTrue(pdf_bytes.startswith(b"%PDF-1.4\n"))
        self.assertTrue(pdf_bytes.endswith(b"%%EOF\n"))
        self.assertIn(b"xref\n", pdf_bytes)
        self.assertIn(b"POL-2026-00413", pdf_bytes)
        self.assertIn(b"LOCKED", pdf_bytes)
        self.assertEqual(hashlib.sha256(pdf_bytes).hexdigest(), res["protocol_sha256"])

        # Ověření platných offsetů v tabulce xref.
        startxref_pos = pdf_bytes.rfind(b"startxref\n")
        self.assertGreater(startxref_pos, 0)
        xref_off = int(pdf_bytes[startxref_pos + len(b"startxref\n") :].splitlines()[0])
        self.assertTrue(pdf_bytes[xref_off:].startswith(b"xref\n"))

    def test_12_idempotent_sync_zero_duplicates_on_repeated_submit(self) -> None:
        payload = self._valid_batch()
        first = self.engine.sync_offline_batch(payload)
        second = self.engine.sync_offline_batch(payload)
        third = self.engine.sync_offline_batch(payload)

        self.assertFalse(first["deduplicated"])
        self.assertTrue(second["deduplicated"])
        self.assertTrue(third["deduplicated"])
        self.assertEqual(first["protocol_sha256"], second["protocol_sha256"])
        self.assertEqual(first["paperless_doc_ref"], second["paperless_doc_ref"])
        self.assertEqual(self.engine.count_spis_pdfs(), 1)
        self.assertEqual(self.engine.count_paperless_pdfs(), 1)
        self.assertEqual(self.engine.count_parakeet_jobs(), 1)

    def test_13_locked_protocol_cannot_be_modified_under_new_sync_id(self) -> None:
        self.engine.sync_offline_batch(self._valid_batch())
        mutated = self._valid_batch(
            client_sync_id="sync-POL-2026-00413-002",
            idempotency_key="sync-POL-2026-00413-002",
        )
        with self.assertRaises(pwa_mod.FieldPwaError) as ctx:
            self.engine.sync_offline_batch(mutated)
        self.assertEqual(ctx.exception.status_code, 409)
        self.assertEqual(ctx.exception.error_code, "PROTOKOL_UZAMCEN")

    def test_14_http_server_routes_and_422_responses(self) -> None:
        server = pwa_mod.create_pwa_http_server(self.engine, host="127.0.0.1", port=0)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/teren", timeout=5) as resp:
                self.assertEqual(resp.status, 200)
                html = resp.read().decode("utf-8")
                self.assertIn("polarita_field_pwa_v1", html)

            with urllib.request.urlopen(f"http://127.0.0.1:{port}/teren/manifest.webmanifest", timeout=5) as resp:
                self.assertEqual(resp.status, 200)
                manifest = json.loads(resp.read().decode("utf-8"))
                self.assertEqual(manifest["start_url"], "/teren")

            with urllib.request.urlopen(f"http://127.0.0.1:{port}/teren/sw.js", timeout=5) as resp:
                self.assertEqual(resp.status, 200)
                self.assertEqual(resp.headers.get("Service-Worker-Allowed"), "/teren")
                self.assertIn("CACHE_NAME", resp.read().decode("utf-8"))

            # HTTP 422 CHECKLIST_NEKOMPLETNI přes reálný POST /api/teren/sync
            bad_req = urllib.request.Request(
                f"http://127.0.0.1:{port}/api/teren/sync",
                data=json.dumps(self._valid_batch(checklist={"vizualni_prohlidka": True})).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with self.assertRaises(urllib.error.HTTPError) as http_err:
                urllib.request.urlopen(bad_req, timeout=5)
            try:
                self.assertEqual(http_err.exception.code, 422)
                err_body = json.loads(http_err.exception.read().decode("utf-8"))
            finally:
                http_err.exception.close()
            self.assertEqual(err_body["error_code"], "CHECKLIST_NEKOMPLETNI")

            # HTTP 200 úspěšný sync přes reálný POST /api/teren/sync
            ok_req = urllib.request.Request(
                f"http://127.0.0.1:{port}/api/teren/sync",
                data=json.dumps(self._valid_batch()).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(ok_req, timeout=5) as resp:
                self.assertEqual(resp.status, 200)
                ok_body = json.loads(resp.read().decode("utf-8"))
                self.assertEqual(ok_body["protocol_status"], "LOCKED")
                self.assertFalse(ok_body["deduplicated"])
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)

    def test_15_batch_items_sync_mode_supported(self) -> None:
        item1 = self._valid_batch(
            client_sync_id="batch-item-1",
            idempotency_key="batch-item-1",
            spis_id="POL-2026-00420",
            protocol_id="PROT-POL-2026-00420",
        )
        res_first = self.engine.sync_offline_batch({"items": [item1]})
        res_second = self.engine.sync_offline_batch({"items": [item1]})
        self.assertEqual(res_first["count"], 1)
        self.assertEqual(res_first["deduplicated_count"], 0)
        self.assertEqual(res_second["deduplicated_count"], 1)
        self.assertTrue(res_second["deduplicated"])

    def test_16_cli_demo_offline_sync_json(self) -> None:
        proc = subprocess.run(
            [sys.executable, str(PWA_PY), "--demo-offline-sync", "--json"],
            capture_output=True,
            text=True,
            timeout=15,
            check=True,
        )
        data = json.loads(proc.stdout)
        self.assertEqual(data["module"], "M-13")
        self.assertEqual(data["release"], "Polarita-4.9")
        self.assertTrue(data["airplane_mode_simulated"])
        self.assertTrue(data["idempotency_verified"])
        self.assertTrue(data["zero_duplicates_verified"])
        self.assertTrue(data["pdf_v14_valid"])
        self.assertEqual(data["kanal_r"], "FAIL_CLOSED")
        self.assertEqual(data["first_sync"]["photos_count"], 5)
        self.assertFalse(data["first_sync"]["deduplicated"])
        self.assertTrue(data["second_sync"]["deduplicated"])
        self.assertEqual(
            data["first_sync"]["protocol_sha256"],
            data["second_sync"]["protocol_sha256"],
        )

    def test_17_security_path_traversal_protocol_and_dictation_id_rejected(self) -> None:
        for bad_proto in ("../evil", "a/b", "..", "a\\b", "PROT-" + "X" * 80):
            with self.subTest(bad_proto=bad_proto):
                with self.assertRaises(pwa_mod.FieldPwaError) as ctx:
                    self.engine.sync_offline_batch(
                        self._valid_batch(
                            client_sync_id=f"sync-trav-{hash(bad_proto)}",
                            idempotency_key=f"sync-trav-{hash(bad_proto)}",
                            protocol_id=bad_proto,
                        )
                    )
                self.assertEqual(ctx.exception.status_code, 422)
                self.assertEqual(ctx.exception.error_code, "NEPLATNY_IDENTIFIKATOR")

        for bad_dict in ("../escape", "dir/job", "..", "x\\y"):
            with self.subTest(bad_dict=bad_dict):
                with self.assertRaises(pwa_mod.FieldPwaError) as ctx:
                    self.engine.sync_offline_batch(
                        self._valid_batch(
                            client_sync_id=f"sync-dict-{hash(bad_dict)}",
                            idempotency_key=f"sync-dict-{hash(bad_dict)}",
                            spis_id="POL-2026-00430",
                            protocol_id="PROT-POL-2026-00430",
                            voice_dictations=[{"dictation_id": bad_dict, "mode": "offline_parakeet_queue"}],
                        )
                    )
                self.assertEqual(ctx.exception.status_code, 422)
                self.assertEqual(ctx.exception.error_code, "NEPLATNY_IDENTIFIKATOR")

    def test_18_security_unknown_meter_backdated_ref_and_min_photos_floor(self) -> None:
        # Neznámé měřidlo nesmí projít ani s podvrženým stavem a datem z klienta
        with self.assertRaises(pwa_mod.FieldPwaError) as ctx_unknown:
            self.engine.sync_offline_batch(
                self._valid_batch(
                    client_sync_id="sync-unknown-meter",
                    idempotency_key="sync-unknown-meter",
                    spis_id="POL-2026-00431",
                    protocol_id="PROT-POL-2026-00431",
                    meter={
                        "evidencni_cislo": "MER-NEEXISTUJE",
                        "stav": "aktivni",
                        "kalibrace_platna_do": "2099-12-31",
                    },
                )
            )
        self.assertEqual(ctx_unknown.exception.status_code, 422)
        self.assertEqual(ctx_unknown.exception.error_code, "KALIBRACE_PROPADLA")

        # Zpětné datování reference_date nebo locked_at v payloadu nesmí obejít dnešní prošlou kalibraci
        with self.assertRaises(pwa_mod.FieldPwaError) as ctx_backdate:
            self.engine.sync_offline_batch(
                self._valid_batch(
                    client_sync_id="sync-backdate-ref",
                    idempotency_key="sync-backdate-ref",
                    spis_id="POL-2026-00432",
                    protocol_id="PROT-POL-2026-00432",
                    locked_at="2020-01-01T10:00:00+01:00",
                    reference_date="2020-01-01",
                    meter={"evidencni_cislo": "MER-E2A-EXP"},
                )
            )
        self.assertEqual(ctx_backdate.exception.status_code, 422)
        self.assertEqual(ctx_backdate.exception.error_code, "KALIBRACE_PROPADLA")

        # Interní parametr server_today pro deterministické testy musí fungovat
        ok_det = self.engine.sync_offline_batch(
            self._valid_batch(
                client_sync_id="sync-server-today",
                idempotency_key="sync-server-today",
                spis_id="POL-2026-00433",
                protocol_id="PROT-POL-2026-00433",
                meter={"evidencni_cislo": "MER-E2A-EXP"},
            ),
            server_today=date.fromisoformat(self.expired_date) - timedelta(days=1),
        )
        self.assertEqual(ok_det["protocol_status"], "LOCKED")

        # min_photos z klienta nesmí snížit serverový limit
        with self.assertRaises(pwa_mod.FieldPwaError) as ctx_photos:
            self.engine.sync_offline_batch(
                self._valid_batch(
                    client_sync_id="sync-low-photos",
                    idempotency_key="sync-low-photos",
                    spis_id="POL-2026-00434",
                    protocol_id="PROT-POL-2026-00434",
                    min_photos=1,
                    photos=_sample_photos(2, today_iso=self.today.isoformat()),
                )
            )
        self.assertEqual(ctx_photos.exception.status_code, 422)
        self.assertEqual(ctx_photos.exception.error_code, "FOTODOKUMENTACE_NEKOMPLETNI")

    def test_19_security_unsafe_svg_js_fixes_and_http_limits(self) -> None:
        unsafe_svgs = (
            '<svg xmlns="http://www.w3.org/2000/svg"><script>alert(1)</script><path d="M0 0 L10 10"/></svg>',
            '<svg xmlns="http://www.w3.org/2000/svg" onload="alert(1)"><path d="M0 0 L10 10"/></svg>',
            '<svg xmlns="http://www.w3.org/2000/svg"><a href="javascript:alert(1)"><path d="M0 0 L10 10"/></a></svg>',
            '<svg xmlns="http://www.w3.org/2000/svg"><foreignObject><div>x</div></foreignObject><path d="M0 0"/></svg>',
        )
        for idx, bad_svg in enumerate(unsafe_svgs, 1):
            with self.subTest(idx=idx):
                with self.assertRaises(pwa_mod.FieldPwaError) as ctx_svg:
                    self.engine.validate_signature({"signer_name": "Test", "signature_svg": bad_svg})
                self.assertEqual(ctx_svg.exception.status_code, 422)

        bundle = pwa_mod.build_pwa_bundle()
        html = bundle["teren.html"]
        sw_js = bundle["sw.js"]
        self.assertNotIn("${AIRGAP_ZONE}", html)
        self.assertIn("stream.getTracks().forEach(t => t.stop())", html)
        self.assertIn('idbDelete("sync_queue"', html)
        self.assertIn("url.origin !== self.location.origin", sw_js)

        server = pwa_mod.create_pwa_http_server(self.engine, host="127.0.0.1", port=0)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            bad_cl_req = urllib.request.Request(
                f"http://127.0.0.1:{port}/api/teren/sync",
                data=b"{}",
                headers={"Content-Type": "application/json", "Content-Length": "abc"},
                method="POST",
            )
            with self.assertRaises(urllib.error.HTTPError) as cl_err:
                urllib.request.urlopen(bad_cl_req, timeout=5)
            self.assertEqual(cl_err.exception.code, 400)
            cl_err.exception.close()

            too_big_req = urllib.request.Request(
                f"http://127.0.0.1:{port}/api/teren/sync",
                data=b"{}",
                headers={"Content-Type": "application/json", "Content-Length": str(10_485_761)},
                method="POST",
            )
            with self.assertRaises(urllib.error.HTTPError) as big_err:
                urllib.request.urlopen(too_big_req, timeout=5)
            self.assertEqual(big_err.exception.code, 413)
            big_err.exception.close()
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)

    def test_20_n02_x06_persists_original_photos_signature_and_no_hardcoded_tech_id_in_client(self) -> None:
        bundle = pwa_mod.build_pwa_bundle()
        html = bundle["teren.html"]
        self.assertNotIn("?technician_id=3403", html)
        self.assertIn('fetch("/api/teren/vyjezdy"', html)

        payload = self._valid_batch()
        res = self.engine.sync_offline_batch(payload)
        self.assertEqual(len(res["persisted_photos"]), 5)
        for idx, ph in enumerate(res["persisted_photos"]):
            p_path = Path(ph["path"])
            self.assertTrue(p_path.is_file())
            self.assertEqual(p_path.read_bytes(), base64.b64decode(payload["photos"][idx]["content_b64"]))

        psig = res["persisted_signature"]
        self.assertTrue(Path(psig["svg_path"]).is_file())
        self.assertEqual(Path(psig["svg_path"]).read_text(encoding="utf-8"), payload["signature"]["signature_svg"])
        self.assertTrue(Path(psig["png_path"]).is_file())
        self.assertEqual(Path(psig["png_path"]).read_bytes(), base64.b64decode(payload["signature"]["signature_png_b64"]))


if __name__ == "__main__":
    unittest.main()
