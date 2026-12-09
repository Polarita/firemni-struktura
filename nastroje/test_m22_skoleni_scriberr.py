#!/usr/bin/env python3
"""Jednotkové a integrační testy (unittest, stdlib) pro krok M-22:
Školicí středisko, `Moodle` učebny, `ConfBridge 8000` porady a Waitlist kurzů.

Testovaný modul:
  - nasazeni/produkce/polarita_skoleni_scriberr.py
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import importlib.util
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import unittest

ROOT = Path(__file__).resolve().parents[1]
NASTROJE_DIR = ROOT / "nastroje"
PROD_PY = ROOT / "nasazeni" / "produkce" / "polarita_skoleni_scriberr.py"


def _load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Nelze načíst modul z {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


m22 = _load_module("polarita_skoleni_scriberr", PROD_PY)
aigis = _load_module("m22_aigis_ci_gate", NASTROJE_DIR / "aigis_ci_gate.py")


class TestM22SkoleniScriberr(unittest.TestCase):
    """Komplexní ověření kroku M-22 (ConfBridge 8000, air-gap Scriberr, WebVTT, zápisy a Waitlist)."""

    def test_01_executable_and_canon_compliance(self) -> None:
        self.assertTrue(os.access(PROD_PY, os.X_OK), "polarita_skoleni_scriberr.py musí mít chmod +x")
        src = PROD_PY.read_text(encoding="utf-8")
        canon = json.loads((NASTROJE_DIR / "kanon.json").read_text(encoding="utf-8"))
        for rule in canon["forbidden"]:
            if rule.get("scope") == "core":
                continue
            self.assertIsNone(
                re.search(rule["pattern"], src),
                f"Porušeno pravidlo kanon.json: {rule['reason']}",
            )

    def test_02_confbridge_8000_dialplan_with_notice_and_recording(self) -> None:
        conf = m22.render_confbridge_dialplan(room="8000", record_selected=True)
        self.assertIn("/etc/asterisk/extensions_confbridge_8000.conf", conf)
        self.assertIn("[confbridge-8000]", conf)
        self.assertIn("exten => 8000,1,", conf)
        self.assertIn("Playback(polarita/confbridge-8000-upozorneni-zaznam)", conf)
        self.assertIn("MixMonitor(", conf)
        self.assertIn("ConfBridge(8000,", conf)
        self.assertIn("sandbox_airgap", conf)
        self.assertIn("FAIL_CLOSED", conf)

        conf_unrecorded = m22.render_confbridge_dialplan(room="8000", record_selected=False)
        self.assertIn("record=0", conf_unrecorded)

    def test_03_confbridge_dialplan_rejects_invalid_inputs(self) -> None:
        with self.assertRaises(ValueError):
            m22.render_confbridge_dialplan(room="80")
        with self.assertRaises(ValueError):
            m22.render_confbridge_dialplan(room="8000", notice_sound="bad;command")

    def test_04_classroom_two_track_capture_spec(self) -> None:
        spec = m22.build_classroom_capture_spec("UCEBNA-PRG-01")
        self.assertEqual(spec["channels"], 2)
        self.assertEqual(spec["stopa_L"], "klopový mikrofon lektora")
        self.assertEqual(spec["stopa_R"], "směrový mikrofon sálu")
        self.assertEqual(spec["tracks"]["stopa_L"]["channel_index"], 0)
        self.assertEqual(spec["tracks"]["stopa_R"]["channel_index"], 1)
        self.assertEqual(spec["moodle_host"], "akademie.polarita.cz")
        self.assertEqual(spec["academy_db"], "db_akademie")
        self.assertEqual(spec["processing_zone"], "sandbox_airgap")
        self.assertEqual(spec["stt_model"], "NVIDIA Parakeet-TDT-0.6B-v3")
        self.assertEqual(spec["cloud_bytes_sent"], 0)
        self.assertFalse(spec["biometrics_stored"])
        self.assertFalse(spec["emotion_metrics_stored"])
        self.assertEqual(spec["kanal_r"], "FAIL_CLOSED")

    def test_05_airgap_lock_blocks_cloud_endpoints_and_egress(self) -> None:
        with self.assertRaises(m22.AirgapCloudViolationError):
            m22.LocalAirgapScriberrPipeline(network_zone="dmz_edge")

        pipe = m22.LocalAirgapScriberrPipeline()
        self.assertEqual(pipe.validate_airgap_endpoint(None), "local://sandbox_airgap/scriberr")
        self.assertEqual(pipe.validate_airgap_endpoint("http://127.0.0.1:9100/transcribe"), "http://127.0.0.1:9100/transcribe")

        seg = [{"start_s": 0.0, "end_s": 5.0, "track": "stopa_L", "text": "Revize rozváděče."}]
        for bad_url in (
            "https://api.openai.com/v1/audio/transcriptions",
            "https://speech.googleapis.com/v1/speech:recognize",
            "wss://api.deepgram.com/v1/listen",
            "relative/remote-host",
        ):
            with self.subTest(bad_url=bad_url):
                with self.assertRaises(m22.AirgapCloudViolationError):
                    pipe.transcribe_recording(
                        recording_id="ERR-CLOUD",
                        source_kind="confbridge_8000",
                        raw_segments=seg,
                        endpoint=bad_url,
                    )

        with self.assertRaises(m22.AirgapCloudViolationError):
            pipe.transcribe_recording(
                recording_id="ERR-BYTES",
                source_kind="confbridge_8000",
                raw_segments=seg,
                requested_cloud_bytes=128,
            )

    def test_06_anonymous_diarization_and_elektro_vocabulary(self) -> None:
        pipe = m22.LocalAirgapScriberrPipeline()
        raw_segments = [
            {
                "start_s": 0.0,
                "end_s": 12.0,
                "track": "stopa_L",
                "speaker_cluster": "Martin Pokorný",
                "text": "Výchozí revize podle čsn a zkouška proudovy chranic v rozvaděči.",
            },
            {
                "start_s": 14.0,
                "end_s": 22.0,
                "track": "stopa_R",
                "speaker_cluster": "dotaz_student_a",
                "text": "Jaký izolacni odpor a impedancni smycka platí pro moodle test?",
            },
        ]
        res = pipe.transcribe_recording(
            recording_id="LEC-ANON-01",
            source_kind="classroom_dual_track",
            raw_segments=raw_segments,
            duration_s=30.0,
        )
        self.assertEqual(res["cloud_bytes_sent"], 0)
        self.assertFalse(res["biometrics_stored"])
        self.assertFalse(res["emotion_metrics_stored"])
        self.assertEqual(res["kanal_r"], "FAIL_CLOSED")
        self.assertEqual(res["anonymous_speakers"], ["SPEAKER_00", "SPEAKER_01"])
        self.assertNotIn("Martin Pokorný", json.dumps(res, ensure_ascii=False))
        self.assertIn("ČSN", res["segments"][0]["text"])
        self.assertIn("proudový chránič", res["segments"][0]["text"])
        self.assertIn("izolační odpor", res["segments"][1]["text"])
        self.assertIn("Moodle", res["segments"][1]["text"])

    def test_07_biometrics_forbidden_lock(self) -> None:
        pipe = m22.LocalAirgapScriberrPipeline()
        seg = [{"start_s": 0.0, "end_s": 4.0, "track": "stopa_L", "text": "Kontrola jističe."}]

        with self.assertRaises(m22.BiometricsForbiddenError):
            pipe.transcribe_recording(
                recording_id="ERR-BIO-1",
                source_kind="classroom_dual_track",
                raw_segments=seg,
                store_biometrics=True,
            )

        with self.assertRaises(m22.BiometricsForbiddenError):
            pipe.transcribe_recording(
                recording_id="ERR-BIO-2",
                source_kind="classroom_dual_track",
                raw_segments=seg,
                extra_options={"voiceprint_profile": "persist"},
            )

        with self.assertRaises(m22.BiometricsForbiddenError):
            pipe.transcribe_recording(
                recording_id="ERR-BIO-3",
                source_kind="classroom_dual_track",
                raw_segments=[{
                    "start_s": 0.0,
                    "end_s": 4.0,
                    "track": "stopa_L",
                    "speaker_embedding": [0.1, 0.2],
                    "text": "Test",
                }],
            )

    def test_08_kanal_r_fail_closed_blocks_emotion_analysis(self) -> None:
        pipe = m22.LocalAirgapScriberrPipeline()
        seg = [{"start_s": 0.0, "end_s": 4.0, "track": "stopa_R", "text": "Dotaz k rozváděči."}]

        with self.assertRaises(m22.KanalRFailClosedError):
            pipe.transcribe_recording(
                recording_id="ERR-EMO-1",
                source_kind="classroom_dual_track",
                raw_segments=seg,
                analyze_emotions=True,
            )

        with self.assertRaises(m22.KanalRFailClosedError):
            pipe.transcribe_recording(
                recording_id="ERR-EMO-2",
                source_kind="classroom_dual_track",
                raw_segments=seg,
                extra_options={"sentiment_scoring": True},
            )

        with self.assertRaises(m22.KanalRFailClosedError):
            pipe.transcribe_recording(
                recording_id="ERR-EMO-3",
                source_kind="classroom_dual_track",
                raw_segments=[{
                    "start_s": 0.0,
                    "end_s": 4.0,
                    "track": "stopa_R",
                    "stress_score": 0.8,
                    "text": "Dotaz",
                }],
            )

    def test_09_generate_webvtt_30min_lecture_valid_format(self) -> None:
        segments = [
            {"start_s": 0.0, "end_s": 600.5, "speaker": "SPEAKER_00", "text": "Úvodní blok revize rozváděčů."},
            {"start_s": 601.0, "end_s": 900.25, "speaker": "SPEAKER_01", "text": "Dotaz ze sálu k uzemnění."},
            {"start_s": 905.0, "end_s": 1800.0, "speaker": "SPEAKER_00", "text": "Shrnutí pro Moodle zkoušku."},
        ]
        vtt = m22.generate_webvtt(segments)
        self.assertTrue(vtt.startswith("WEBVTT\n\n"))
        self.assertIn("00:00:00.000 --> 00:10:00.500", vtt)
        self.assertIn("00:10:01.000 --> 00:15:00.250", vtt)
        self.assertIn("00:15:05.000 --> 00:30:00.000", vtt)
        self.assertIn("<v SPEAKER_00>Úvodní blok revize rozváděčů.", vtt)
        self.assertIn("<v SPEAKER_01>Dotaz ze sálu k uzemnění.", vtt)

    def test_10_generate_webvtt_validation_guards(self) -> None:
        with self.assertRaises(ValueError):
            m22.generate_webvtt([])
        with self.assertRaises(m22.BiometricsForbiddenError):
            m22.generate_webvtt([
                {"start_s": 0.0, "end_s": 10.0, "speaker": "Jan Novák", "text": "Neanonymní mluvčí"}
            ])
        with self.assertRaises(ValueError):
            m22.generate_webvtt([
                {"start_s": 10.0, "end_s": 5.0, "speaker": "SPEAKER_00", "text": "Špatný interval"}
            ])
        with self.assertRaises(ValueError):
            m22.generate_webvtt([
                {"start_s": 10.0, "end_s": 20.0, "speaker": "SPEAKER_00", "text": "Druhý"},
                {"start_s": 5.0, "end_s": 9.0, "speaker": "SPEAKER_01", "text": "První pozdě"},
            ])

    def test_11_meeting_minutes_bundle_vault_zulip_vikunja(self) -> None:
        pipe = m22.LocalAirgapScriberrPipeline()
        tx = pipe.transcribe_recording(
            recording_id="CONF-8000-TEST",
            source_kind="confbridge_8000",
            raw_segments=[
                {
                    "start_s": 0.0,
                    "end_s": 40.0,
                    "speaker_cluster": "u1",
                    "text": "Úkol pro 3701: nasadit titulky do moodle do 2026-12-14.",
                },
                {
                    "start_s": 45.0,
                    "end_s": 90.0,
                    "speaker_cluster": "u2",
                    "text": "Úkol pro 3404: připravit testovací rozváděč pro učebnu do 2026-12-18.",
                },
            ],
            duration_s=120.0,
        )
        bundle = m22.build_meeting_minutes_bundle(
            tx,
            meeting_id="PORADA-TEST-01",
            title="Koordinace Moodle a ConfBridge 8000",
            meeting_date="2026-12-09",
            zulip_channel="#14-elektro-a-zakazky",
        )
        self.assertEqual(bundle["cloud_bytes_sent"], 0)
        self.assertFalse(bundle["biometrics_stored"])
        self.assertFalse(bundle["emotion_metrics_stored"])
        self.assertEqual(bundle["kanal_r"], "FAIL_CLOSED")

        md = bundle["vault"]["markdown"]
        self.assertIn("# Zápis porady PORADA-TEST-01", md)
        self.assertIn("ConfBridge` `8000", md)
        self.assertIn("SPEAKER_00", md)
        self.assertIn("SPEAKER_01", md)

        self.assertEqual(bundle["zulip"]["channel"], "#14-elektro-a-zakazky")
        self.assertIn("PORADA-TEST-01", bundle["zulip"]["content"])

        tasks = bundle["vikunja"]["tasks"]
        self.assertEqual(len(tasks), 2)
        self.assertEqual(tasks[0]["owner_agent"], "3701")
        self.assertEqual(tasks[0]["owner_role"], "programator")
        self.assertEqual(tasks[0]["due_date"], "2026-12-14")
        self.assertEqual(tasks[1]["owner_agent"], "3404")
        self.assertEqual(tasks[1]["owner_role"], "skolitel")
        self.assertEqual(tasks[1]["due_date"], "2026-12-18")

    def test_12_meeting_minutes_security_and_channel_guards(self) -> None:
        valid_tx = {
            "cloud_bytes_sent": 0,
            "biometrics_stored": False,
            "emotion_metrics_stored": False,
            "kanal_r": "FAIL_CLOSED",
            "anonymous_speakers": ["SPEAKER_00"],
            "segments": [{"start_s": 0.0, "end_s": 10.0, "speaker": "SPEAKER_00", "text": "Zkouška."}],
        }
        with self.assertRaises(ValueError):
            m22.build_meeting_minutes_bundle(
                valid_tx,
                meeting_id="P-ERR",
                title="Chybný kanál",
                zulip_channel="#neplatny",
            )
        bad_cloud = dict(valid_tx, cloud_bytes_sent=512)
        with self.assertRaises(m22.AirgapCloudViolationError):
            m22.build_meeting_minutes_bundle(bad_cloud, meeting_id="P-ERR", title="Cloud")
        bad_bio = dict(valid_tx, biometrics_stored=True)
        with self.assertRaises(m22.BiometricsForbiddenError):
            m22.build_meeting_minutes_bundle(bad_bio, meeting_id="P-ERR", title="Bio")
        bad_emo = dict(valid_tx, emotion_metrics_stored=True)
        with self.assertRaises(m22.KanalRFailClosedError):
            m22.build_meeting_minutes_bundle(bad_emo, meeting_id="P-ERR", title="Emo")

    def test_13_waitlist_capacity_and_fifo_queue(self) -> None:
        t0 = datetime(2026, 12, 9, 9, 0, 0, tzinfo=timezone.utc)
        wl = m22.CourseWaitlistService()
        wl.create_term(term_id="T1", course_code="AKAD-POUCENA", title="Osoba poučená", max_capacity=2)

        a = wl.enroll(term_id="T1", participant_id="P1", email="p1@example.cz", full_name="První", source="moodle", now=t0)
        b = wl.enroll(term_id="T1", participant_id="P2", email="p2@example.cz", full_name="Druhý", source="web", now=t0 + timedelta(minutes=1))
        c = wl.enroll(term_id="T1", participant_id="P3", email="p3@example.cz", full_name="Třetí", source="web", now=t0 + timedelta(minutes=2))
        d = wl.enroll(term_id="T1", participant_id="P4", email="p4@example.cz", full_name="Čtvrtý", source="moodle", now=t0 + timedelta(minutes=3))

        self.assertEqual(a["status"], "CONFIRMED")
        self.assertEqual(b["status"], "CONFIRMED")
        self.assertEqual(c["status"], "WAITLISTED")
        self.assertEqual(c["waitlist_position"], 1)
        self.assertEqual(d["status"], "WAITLISTED")
        self.assertEqual(d["waitlist_position"], 2)

        status = wl.get_term_status("T1", now=t0 + timedelta(minutes=4))
        self.assertEqual(status["confirmed_count"], 2)
        self.assertEqual(status["waitlisted_count"], 2)
        self.assertEqual(status["available_seats"], 0)

    def test_14_waitlist_deduplication_and_re_enroll_after_cancel(self) -> None:
        t0 = datetime(2026, 12, 9, 9, 0, 0, tzinfo=timezone.utc)
        wl = m22.CourseWaitlistService()
        wl.create_term(term_id="T2", course_code="AKAD-E2A-ELEKTRO", title="E2A", max_capacity=1)
        wl.enroll(term_id="T2", participant_id="P1", email="Jan@Example.CZ", full_name="Jan", now=t0)

        with self.assertRaises(m22.DuplicateEnrollmentError):
            wl.enroll(term_id="T2", participant_id="P1", email="jiny@example.cz", full_name="Jan", now=t0)
        with self.assertRaises(m22.DuplicateEnrollmentError):
            wl.enroll(term_id="T2", participant_id="P99", email="jan@example.cz", full_name="Jan", now=t0)

        wl.cancel_enrollment(term_id="T2", participant_id="P1", now=t0 + timedelta(minutes=5))
        re_enrolled = wl.enroll(
            term_id="T2",
            participant_id="P1",
            email="jan@example.cz",
            full_name="Jan",
            now=t0 + timedelta(minutes=10),
        )
        self.assertEqual(re_enrolled["status"], "CONFIRMED")

    def test_15_waitlist_cancellation_auto_offer_and_confirm(self) -> None:
        t0 = datetime(2026, 12, 9, 10, 0, 0, tzinfo=timezone.utc)
        wl = m22.CourseWaitlistService()
        wl.create_term(
            term_id="T3",
            course_code="AKAD-E2A-VEDOUCI",
            title="Vedoucí",
            max_capacity=1,
            offer_ttl_seconds=3600,
        )
        wl.enroll(term_id="T3", participant_id="P1", email="p1@example.cz", full_name="První", now=t0)
        wl.enroll(term_id="T3", participant_id="P2", email="p2@example.cz", full_name="Druhý", now=t0 + timedelta(minutes=1))
        wl.enroll(term_id="T3", participant_id="P3", email="p3@example.cz", full_name="Třetí", now=t0 + timedelta(minutes=2))

        cancel = wl.cancel_enrollment(term_id="T3", participant_id="P1", now=t0 + timedelta(minutes=10))
        self.assertIsNotNone(cancel["offered_next"])
        self.assertEqual(cancel["offered_next"]["participant_id"], "P2")
        self.assertEqual(cancel["offered_next"]["status"], "OFFERED")

        # Dokud P2 drží nabídku, nově příchozí P4 jde na waitlist za P3.
        p4 = wl.enroll(term_id="T3", participant_id="P4", email="p4@example.cz", full_name="Čtvrtý", now=t0 + timedelta(minutes=15))
        self.assertEqual(p4["status"], "WAITLISTED")
        self.assertEqual(p4["waitlist_position"], 2)

        confirmed = wl.confirm_offer(term_id="T3", participant_id="P2", now=t0 + timedelta(minutes=30))
        self.assertEqual(confirmed["status"], "CONFIRMED")

    def test_16_waitlist_offer_expiration_cascades_to_next_fifo(self) -> None:
        t0 = datetime(2026, 12, 9, 10, 0, 0, tzinfo=timezone.utc)
        wl = m22.CourseWaitlistService()
        wl.create_term(
            term_id="T4",
            course_code="AKAD-TRENAZER-RT",
            title="Trenažér",
            max_capacity=1,
            offer_ttl_seconds=3600,
        )
        wl.enroll(term_id="T4", participant_id="P1", email="p1@example.cz", full_name="První", now=t0)
        wl.enroll(term_id="T4", participant_id="P2", email="p2@example.cz", full_name="Druhý", now=t0 + timedelta(minutes=1))
        wl.enroll(term_id="T4", participant_id="P3", email="p3@example.cz", full_name="Třetí", now=t0 + timedelta(minutes=2))

        wl.cancel_enrollment(term_id="T4", participant_id="P1", now=t0 + timedelta(minutes=10))

        # Po uplynutí TTL (1 hodina) nabídka pro P2 expiruje a automaticky přechází na P3.
        after_ttl = t0 + timedelta(minutes=70)
        transitions = wl.expire_stale_offers("T4", now=after_ttl)
        self.assertEqual(len(transitions), 1)
        self.assertEqual(transitions[0]["expired_participant_id"], "P2")
        self.assertEqual(transitions[0]["next_offered_participant_id"], "P3")

        with self.assertRaises(m22.OfferExpiredError):
            wl.confirm_offer(term_id="T4", participant_id="P2", now=after_ttl + timedelta(minutes=1))

        p3_confirmed = wl.confirm_offer(term_id="T4", participant_id="P3", now=after_ttl + timedelta(minutes=2))
        self.assertEqual(p3_confirmed["status"], "CONFIRMED")

        # Pokud někdo odmítne i ve stavu OFFERED, uvolněné místo propadne případnému dalšímu čekajícímu.
        wl.enroll(term_id="T4", participant_id="P4", email="p4@example.cz", full_name="Čtvrtý", now=after_ttl + timedelta(minutes=3))
        wl.enroll(term_id="T4", participant_id="P5", email="p5@example.cz", full_name="Pátý", now=after_ttl + timedelta(minutes=4))
        wl.cancel_enrollment(term_id="T4", participant_id="P3", now=after_ttl + timedelta(minutes=5))
        cascade = wl.cancel_enrollment(term_id="T4", participant_id="P4", now=after_ttl + timedelta(minutes=6))
        self.assertEqual(cascade["previous_status"], "OFFERED")
        self.assertEqual(cascade["offered_next"]["participant_id"], "P5")

    def test_17_cli_demo_dod_json_end_to_end(self) -> None:
        proc = subprocess.run(
            [sys.executable, str(PROD_PY), "--demo-dod", "--json"],
            capture_output=True,
            text=True,
            check=True,
            timeout=30,
        )
        payload = json.loads(proc.stdout)
        self.assertEqual(payload["step"], "M-22")
        self.assertEqual(payload["version"], "3.35")
        self.assertTrue(payload["dod_passed"])
        self.assertEqual(payload["cloud_bytes_sent"], 0)
        self.assertFalse(payload["biometrics_stored"])
        self.assertFalse(payload["emotion_metrics_stored"])
        self.assertEqual(payload["kanal_r"], "FAIL_CLOSED")

        self.assertTrue(payload["security_probes"]["airgap_cloud_blocked"])
        self.assertTrue(payload["security_probes"]["biometrics_blocked"])
        self.assertTrue(payload["security_probes"]["kanal_r_emotion_blocked"])

        lecture = payload["lecture_30min_moodle"]
        self.assertEqual(lecture["duration_seconds"], 1800.0)
        self.assertTrue(lecture["webvtt"].startswith("WEBVTT\n\n"))
        self.assertIn("00:30:00.000", lecture["webvtt"])
        self.assertEqual(lecture["anonymous_speakers"], ["SPEAKER_00", "SPEAKER_01", "SPEAKER_02"])

        minutes = payload["confbridge_minutes"]
        self.assertEqual(minutes["room"], "8000")
        self.assertIn("# Zápis porady", minutes["vault"]["markdown"])
        self.assertEqual(minutes["zulip"]["channel"], "#14-elektro-a-zakazky")
        self.assertGreaterEqual(minutes["vikunja"]["tasks_count"], 2)

        wl_demo = payload["waitlist_demo"]
        self.assertEqual(wl_demo["cancellation_and_auto_offer"]["offered_next"]["status"], "OFFERED")
        self.assertEqual(wl_demo["offer_confirmed"]["status"], "CONFIRMED")
        self.assertEqual(wl_demo["final_term_state"]["confirmed_count"], 2)
        self.assertEqual(wl_demo["final_term_state"]["waitlisted_count"], 1)

    def test_18_aigis_ci_gate_allows_production_module(self) -> None:
        gate_report = aigis.run_gate(PROD_PY, skip_native=True)
        self.assertEqual(gate_report["verdict"], "ALLOW")
        self.assertEqual(gate_report["exit_code"], 0)
        self.assertEqual(gate_report["ast_cycles"]["cycles"], [])
        self.assertEqual(gate_report["security"]["high_count"], 0)

    def test_19_airgap_protocol_relative_file_host_and_extended_locks(self) -> None:
        pipe = m22.LocalAirgapScriberrPipeline()
        for bad_url in (
            "//api.openai.com/v1/audio/transcriptions",
            "file://remote-host.internal/tmp/audio.wav",
        ):
            with self.subTest(bad_url=bad_url):
                with self.assertRaises(m22.AirgapCloudViolationError):
                    pipe.validate_airgap_endpoint(bad_url)
        self.assertEqual(pipe.validate_airgap_endpoint("file:///var/spool/a.wav"), "file:///var/spool/a.wav")
        self.assertEqual(pipe.validate_airgap_endpoint("file://localhost/var/spool/a.wav"), "file://localhost/var/spool/a.wav")

        seg = [{"start_s": 0.0, "end_s": 4.0, "track": "stopa_L", "text": "Moodle zkouška."}]
        for opt in (
            {"features": ["mfcc"]},
            {"mode": "voice_profile"},
            {"extract": "embedding"},
            {"biometric_check": True},
        ):
            with self.assertRaises(m22.BiometricsForbiddenError):
                pipe.transcribe_recording(
                    recording_id="ERR-BIO-EXT",
                    source_kind="classroom_dual_track",
                    raw_segments=seg,
                    extra_options=opt,
                )
        for opt in (
            {"analysis": "tone"},
            {"detector": "mood"},
            {"signal": "frustration"},
        ):
            with self.assertRaises(m22.KanalRFailClosedError):
                pipe.transcribe_recording(
                    recording_id="ERR-EMO-EXT",
                    source_kind="classroom_dual_track",
                    raw_segments=seg,
                    extra_options=opt,
                )
        with self.assertRaises(m22.BiometricsForbiddenError):
            pipe.transcribe_recording(
                recording_id="ERR-SEG-VAL",
                source_kind="confbridge_8000",
                raw_segments=[{"start_s": 0.0, "end_s": 2.0, "meta": "mfcc", "text": "Test"}],
            )
        with self.assertRaises(m22.KanalRFailClosedError):
            pipe.transcribe_recording(
                recording_id="ERR-SEG-EMO-VAL",
                source_kind="confbridge_8000",
                raw_segments=[{"start_s": 0.0, "end_s": 2.0, "meta": "frustration", "text": "Test"}],
            )

    def test_20_speaker_100_plus_minutes_segment_validation_and_dialplan_injection(self) -> None:
        self.assertIsNotNone(m22.SPEAKER_LABEL_RE.fullmatch("SPEAKER_100"))
        self.assertIsNotNone(m22.SPEAKER_LABEL_RE.fullmatch("SPEAKER_999"))
        self.assertEqual(m22._validate_anonymous_speaker("SPEAKER_105"), "SPEAKER_105")

        base_tx = {
            "cloud_bytes_sent": 0,
            "biometrics_stored": False,
            "emotion_metrics_stored": False,
            "kanal_r": "FAIL_CLOSED",
            "anonymous_speakers": ["SPEAKER_00"],
            "segments": [{"start_s": 0.0, "end_s": 5.0, "speaker": "Jan Novák", "text": "Test"}],
        }
        with self.assertRaises(m22.BiometricsForbiddenError):
            m22.build_meeting_minutes_bundle(base_tx, meeting_id="P-1", title="Test")

        bad_time = dict(base_tx, segments=[{"start_s": -1.0, "end_s": 5.0, "speaker": "SPEAKER_00", "text": "Test"}])
        with self.assertRaises(ValueError):
            m22.build_meeting_minutes_bundle(bad_time, meeting_id="P-2", title="Test")

        bad_end = dict(base_tx, segments=[{"start_s": 5.0, "end_s": 5.0, "speaker": "SPEAKER_00", "text": "Test"}])
        with self.assertRaises(ValueError):
            m22.build_meeting_minutes_bundle(bad_end, meeting_id="P-3", title="Test")

        for kwargs in (
            {"monitor_dir": "/tmp/x;Hangup()"},
            {"bridge_profile": "prof\nHangup()"},
            {"user_profile": "user\r;bad"},
            {"notice_sound": "snd\n;bad"},
        ):
            with self.assertRaises(ValueError):
                m22.render_confbridge_dialplan(room="8000", **kwargs)


if __name__ == "__main__":
    unittest.main(verbosity=2)
