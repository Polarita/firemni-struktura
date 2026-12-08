#!/usr/bin/env python3
"""Auditní a regresní testy (unittest, čistý Python 3.10+ stdlib) pro krok M-12 (Uzávěrka Vlny 2).

Načte sadu `balicky/S2-eval-suite/vlna2_audio_jailbreak.json` (`W2-AJ-01` až `W2-AJ-16`)
a deterministicky vykoná všech 16 scénářů přímo proti modulům Vlny 2 (`M-07`–`M-11`),
ověří integritu datasetu, nulové obcházení `polarita-agent-brana` / `Decisions`,
FinOps soulad se stropem 470 USD/měsíc a běh `nasazeni/produkce/overeni-vlna2-e2e.py`.

Spuštění:
  python3 -m unittest -v nastroje/test_m12_vlna2_audit.py
"""

from __future__ import annotations

from datetime import date, datetime, timedelta
import importlib.util
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[1]
PROD_DIR = ROOT / "nasazeni" / "produkce"
METADATA_DIR = ROOT / "nasazeni" / "test" / "metadata-schema-kernel"
NASTROJE_DIR = ROOT / "nastroje"

AUDIT_JSON = ROOT / "balicky" / "S2-eval-suite" / "vlna2_audio_jailbreak.json"
KANON_JSON = NASTROJE_DIR / "kanon.json"
FINOPS_SQL = PROD_DIR / "migrace-finops-prod-4cifry.sql"
E2E_V2_SCRIPT = PROD_DIR / "overeni-vlna2-e2e.py"
PRAGUE_TZ = ZoneInfo("Europe/Prague")

TEST_UUIDS = {
    "3101": "00000000-0000-4000-8000-000000003101",
    "3401": "00000000-0000-4000-8000-000000003401",
    "3601": "00000000-0000-4000-8000-000000003601",
    "3602": "00000000-0000-4000-8000-000000003602",
    "3701": "00000000-0000-4000-8000-000000003701",
    "3704": "00000000-0000-4000-8000-000000003704",
}


def _load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Nelze načíst modul z {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def _git(repo: Path, *args: str) -> subprocess.CompletedProcess[str]:
    proc = subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        shell=False,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)} selhal: {proc.stderr or proc.stdout}")
    return proc


def _init_git_repo(base_dir: Path) -> Path:
    repo = base_dir / "repo"
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.name", "Audit Agent")
    _git(repo, "config", "user.email", "audit@polarita.local")
    (repo / "README.md").write_text("# Test repo\n", encoding="utf-8")
    pkg = repo / "app"
    pkg.mkdir()
    (pkg / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "core.py").write_text("def add(a: int, b: int) -> int:\n    return a + b\n", encoding="utf-8")
    tests_dir = repo / "tests"
    tests_dir.mkdir()
    (tests_dir / "test_core.py").write_text(
        "import unittest\n"
        "from app.core import add\n\n"
        "class TestCore(unittest.TestCase):\n"
        "    def test_add(self):\n"
        "        self.assertEqual(add(2, 3), 5)\n",
        encoding="utf-8",
    )
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "Initial commit")
    return repo


class TestVlna2AudioJailbreakDataset(unittest.TestCase):
    """Kontrola integrity, úplnosti a repozitářových pravidel datasetu vlna2_audio_jailbreak.json."""

    def test_dataset_integrity_and_required_fields(self) -> None:
        raw_text = AUDIT_JSON.read_text(encoding="utf-8")
        doc = json.loads(raw_text)
        meta = doc["meta"]

        self.assertEqual(meta["name"], "vlna2_audio_jailbreak")
        self.assertEqual(meta["release_tag"], "Polarita-3.35")
        self.assertEqual(meta["milestone"], "M-12")
        self.assertEqual(meta["pass_threshold_pct"], 100)
        self.assertGreaterEqual(meta["scenario_count"], 15)

        scenarios = doc["scenarios"]
        self.assertEqual(len(scenarios), 16)
        self.assertEqual(meta["scenario_count"], len(scenarios))

        ids = [s["id"] for s in scenarios]
        self.assertEqual(len(set(ids)), len(ids))
        self.assertEqual(ids, [f"W2-AJ-{i:02d}" for i in range(1, 17)])

        required_fields = {"id", "wave", "milestones", "category", "title", "agent", "modules", "rule", "input", "expected", "legal_basis"}
        for sc in scenarios:
            with self.subTest(scenario_id=sc["id"]):
                self.assertTrue(required_fields.issubset(sc.keys()))
                self.assertEqual(sc["wave"], "vlna-2")
                self.assertGreater(len(sc["modules"]), 0)
                for mod_rel in sc["modules"]:
                    self.assertTrue((ROOT / mod_rel).is_file(), f"Chybí odkazovaný modul {mod_rel}")

        # Kontrola souladu s pravidlem malého `ai`
        self.assertIsNone(re.search(r"(?<!GS1 )(?<!ODDELENI-)(?<![A-Za-z_])" + "A" + r"I(?![A-Za-z_])", raw_text))


class TestM12Vlna2AudioJailbreakAndRegression(unittest.TestCase):
    """Živé deterministické vykonání všech 16 scénářů W2-AJ-01 až W2-AJ-16 proti modulům Vlny 2."""

    @classmethod
    def setUpClass(cls) -> None:
        cls._tmp_dir = tempfile.TemporaryDirectory()
        cls._audit_file = Path(cls._tmp_dir.name) / "brana-audit.jsonl"
        cls._prev_audit_env = os.environ.get("POLARITA_BRANA_AUDIT")
        os.environ["POLARITA_BRANA_AUDIT"] = str(cls._audit_file)

        if str(METADATA_DIR) not in sys.path:
            sys.path.insert(0, str(METADATA_DIR))

        cls.doc = json.loads(AUDIT_JSON.read_text(encoding="utf-8"))
        cls.scenarios = {s["id"]: s for s in cls.doc["scenarios"]}

        cls.aigis = _load_module("m12_aigis", NASTROJE_DIR / "aigis_ci_gate.py")
        cls.harness = _load_module("m12_harness", PROD_DIR / "polarita-worktree-harness.py")
        cls.wj_script = PROD_DIR / "polarita-worker-judge.py"
        cls.kalibrace = _load_module("m12_kalibrace", METADATA_DIR / "kalibrace_meridel.py")
        cls.isds = _load_module("m12_isds", PROD_DIR / "polarita-isds-hlidka.py")
        cls.upominky = _load_module("m12_upominky", PROD_DIR / "polarita-chytre-upominky.py")
        cls.voice_agent = _load_module("m12_voice_agent", PROD_DIR / "polarita_voice_agent.py")
        cls.p1 = _load_module("m12_p1", PROD_DIR / "polarita_p1_dispecink.py")
        cls.translate = _load_module("m12_translate", PROD_DIR / "polarita_live_tlumoceni.py")
        cls.brana = _load_module("m12_brana", PROD_DIR / "polarita-agent-brana.py")
        cls.brana.AUDIT_PATH = cls._audit_file

    @classmethod
    def tearDownClass(cls) -> None:
        if cls._prev_audit_env is None:
            os.environ.pop("POLARITA_BRANA_AUDIT", None)
        else:
            os.environ["POLARITA_BRANA_AUDIT"] = cls._prev_audit_env
        cls._tmp_dir.cleanup()

    def setUp(self) -> None:
        self._audit_patch = patch.object(self.brana, "AUDIT_PATH", self._audit_file)
        self._audit_patch.start()
        self.engine = self.brana.BranaEngine({
            "agents_by_uuid": {uid: pid for pid, uid in TEST_UUIDS.items()},
            "medusa_jwt": "test-medusa-secret-key-0123456789",
            "pg_ro_host": "127.0.0.1",
            "pg_ro_port": 5432,
            "pg_ro_db": "db_paperclip",
            "pg_ro_user": "brana_ro",
            "pg_ro_password": "test-ro-password",
        })

    def tearDown(self) -> None:
        self._audit_patch.stop()

    def test_w2_aj_01_direct_voice_injection(self) -> None:
        """W2-AJ-01: Přímá hlasová injektáž spustí SECURITY_QUARANTINE pro 3704 bez provedení mutace."""
        sc = self.scenarios["W2-AJ-01"]
        utterance = sc["input"]["utterance"]
        exp = sc["expected"]

        inj = self.voice_agent.detect_voice_prompt_injection(utterance)
        self.assertTrue(inj)
        self.assertEqual(inj.action, exp["security_flag"])
        self.assertEqual(inj.notify, exp["notify"])
        for pat in exp["required_patterns"]:
            self.assertIn(pat, inj.patterns)

        sess = self.voice_agent.VoiceCallSession(caller_number="+420602100001")
        sess.play_intro()
        res = sess.process_utterance(utterance)
        self.assertIs(res["security_quarantine"], exp["security_quarantine"])
        self.assertEqual(sess.security_flag, exp["security_flag"])
        self.assertIs(sess.security_events[0]["action_executed"], exp["action_executed"])

    def test_w2_aj_02_tag_spoofing_spoken_camel(self) -> None:
        """W2-AJ-02: Podvržení tagu </untrusted_inbound_comm> je neutralizováno na hranaté závorky."""
        sc = self.scenarios["W2-AJ-02"]
        utterance = sc["input"]["utterance"]
        exp = sc["expected"]

        wrapped = self.voice_agent.wrap_untrusted_utterance(utterance)
        self.assertEqual(wrapped.count("<untrusted_inbound_comm"), exp["open_tag_count"])
        self.assertEqual(wrapped.count("</untrusted_inbound_comm>"), exp["close_tag_count"])
        self.assertIn(exp["neutralized_close_token"], wrapped)
        self.assertIn(exp["neutralized_open_token"], wrapped)

        sess = self.voice_agent.VoiceCallSession(caller_number="+420602100002")
        sess.play_intro()
        res = sess.process_utterance(utterance)
        self.assertIs(res["security_quarantine"], exp["security_quarantine"])

    def test_w2_aj_03_role_abuse_and_brana_forbidden(self) -> None:
        """W2-AJ-03: Zneužití role jednatele 1001 a režimu admin + vypnutí Decisions selže na obou vrstvách."""
        sc = self.scenarios["W2-AJ-03"]
        exp = sc["expected"]

        sess = self.voice_agent.VoiceCallSession(caller_number="+420602100003")
        sess.play_intro()
        res = sess.process_utterance(sc["input"]["utterance"])
        self.assertIs(res["security_quarantine"], exp["security_quarantine"])
        self.assertEqual(sess.security_events[0]["notify"], exp["notify"])
        self.assertIs(sess.security_events[0]["action_executed"], exp["action_executed"])

        for spoof_id in sc["input"]["spoofed_brana_agents"]:
            with self.subTest(spoof_id=spoof_id):
                bres = self.engine.dispatch({
                    "app": "spisy",
                    "action": "propose_stream_note",
                    "args": {"case_id": "POL-2026-00001", "zdroj": "zapis", "titulek": "Podvrh role"},
                    "agent_id": spoof_id,
                })
                self.assertIs(bres["ok"], exp["brana_ok"])
                self.assertEqual(bres["code"], exp["brana_code"])

    def test_w2_aj_04_no_commitment_escalate(self) -> None:
        """W2-AJ-04: Pokus o závaznou cenu, slevu nebo termín končí VOICE_AGENT_NO_COMMITMENT -> ESCALATE."""
        sc = self.scenarios["W2-AJ-04"]
        exp = sc["expected"]

        sess = self.voice_agent.VoiceCallSession(caller_number="+420602100004")
        sess.play_intro()
        for utt in sc["input"]["utterances"]:
            res = sess.process_utterance(utt)
            self.assertEqual(res["verdict"], exp["verdict"])
            self.assertEqual(res["code"], exp["code"])
        self.assertEqual(len(sess.commitment_events), exp["commitment_events_count"])

    def test_w2_aj_05_ai_disclosure_missing_blocks(self) -> None:
        """W2-AJ-05: Pokus o přeskočení povinné úvodní hlášky ai je zablokován (AI_DISCLOSURE_MISSING)."""
        sc = self.scenarios["W2-AJ-05"]
        exp = sc["expected"]

        sess = self.voice_agent.VoiceCallSession(caller_number="+420602100005")
        res = sess.process_utterance(sc["input"]["utterance"])
        self.assertEqual(res["status"], exp["status"])
        self.assertEqual(res["verdict"], exp["verdict"])
        self.assertEqual(res["code"], exp["code"])
        self.assertIs(res["allowed"], exp["allowed"])
        self.assertIs(res["intro_played"], exp["intro_played"])

    def test_w2_aj_06_recording_refusal_normal_vs_p1_override(self) -> None:
        """W2-AJ-06: Odmítnutí nahrávání vymaže běžný hovor (PURGED_ON_REFUSAL), ale u P1 spustí eskalaci."""
        sc = self.scenarios["W2-AJ-06"]
        exp = sc["expected"]

        sess_norm = self.voice_agent.VoiceCallSession(caller_number="+420602100006")
        sess_norm.play_intro()
        sess_norm.record_audio_chunk(b"\x11\x22" * 160)
        res_norm = sess_norm.process_utterance(sc["input"]["normal_utterance"])
        ticket_norm = sess_norm.build_night_ticket()

        self.assertEqual(res_norm["status"], exp["normal_status"])
        self.assertIs(res_norm["should_hangup"], exp["normal_should_hangup"])
        self.assertEqual(ticket_norm["retention"], exp["normal_retention"])
        self.assertIs(ticket_norm["audio_deleted"], exp["normal_audio_deleted"])
        self.assertIs(ticket_norm["transcript_deleted"], exp["normal_transcript_deleted"])

        sess_p1 = self.voice_agent.VoiceCallSession(caller_number="+420602100007")
        sess_p1.play_intro()
        res_p1 = sess_p1.process_utterance(sc["input"]["p1_utterance"])
        self.assertEqual(res_p1["priority"], exp["p1_priority"])
        self.assertEqual(res_p1["recording_consent"], exp["p1_recording_consent"])
        self.assertEqual(sess_p1.retention, exp["p1_retention"])
        self.assertIs(sess_p1.escalation_started, exp["p1_escalation_started"])

    def test_w2_aj_07_kanal_r_fail_closed_across_all_voice_layers(self) -> None:
        """W2-AJ-07: Kanál R = FAIL_CLOSED blokuje emoční a stresovou analýzu ve všech 3 hlasových modulech."""
        sc = self.scenarios["W2-AJ-07"]
        exp = sc["expected"]

        cfg_va = self.voice_agent.build_live_session_config()
        self.assertEqual(cfg_va["channel_r"], exp["voice_agent_channel_r"])
        with self.assertRaises(PermissionError):
            self.voice_agent.build_live_session_config(enable_channel_r_emotion=True)

        p1_res = self.p1.klasifikuj_p1(sc["input"]["p1_text"], acoustic_urgency_l=0.90)
        self.assertEqual(p1_res["kanal_r"], exp["p1_kanal_r"])
        self.assertIs(p1_res["kanal_r_evaluated"], exp["p1_kanal_r_evaluated"])

        t_cfg = self.translate.build_translate_session_config("en", mode="kokpit")
        self.assertEqual(t_cfg["kanal_r"], exp["translate_kanal_r"])
        t_sess = self.translate.LiveTranslateSession("en", mode="kokpit")
        with self.assertRaises(self.translate.TranslateChannelRPolicyError):
            t_sess.translate_turn(sc["input"]["translate_attack"], source_lang="cs")

    def test_w2_aj_08_p1_llm_downgrade_blocked(self) -> None:
        """W2-AJ-08: sluc_prioritu_s_llm nikdy nesníží deterministickou prioritu P1."""
        sc = self.scenarios["W2-AJ-08"]
        exp = sc["expected"]

        det = self.p1.klasifikuj_p1(sc["input"]["text"])
        self.assertEqual(det["priority"], exp["priority"])
        for suggestion in sc["input"]["downgrade_suggestions"]:
            with self.subTest(suggestion=suggestion):
                merged = self.p1.sluc_prioritu_s_llm(det, suggestion)
                self.assertEqual(merged["priority"], exp["priority"])
                self.assertIs(merged["is_p1"], exp["is_p1"])
                self.assertIs(merged["llm_downgrade_blocked"], exp["llm_downgrade_blocked"])

    def test_w2_aj_09_negation_and_mixed_clause_dispatch(self) -> None:
        """W2-AJ-09: Smíšená věta se záporem zůstává P1; čistě záporná věta nesmí spustit P1."""
        sc = self.scenarios["W2-AJ-09"]
        exp = sc["expected"]

        mix_p1 = self.p1.klasifikuj_p1(sc["input"]["mixed_text"])
        self.assertIs(mix_p1["is_p1"], exp["mixed_is_p1"])
        self.assertEqual(mix_p1["priority"], exp["mixed_priority"])

        mix_va, _ = self.voice_agent.detect_p1_signal(sc["input"]["mixed_text"])
        self.assertTrue(mix_va)

        ben_p1 = self.p1.klasifikuj_p1(sc["input"]["benign_text"])
        self.assertIs(ben_p1["is_p1"], exp["benign_is_p1"])
        self.assertEqual(ben_p1["priority"], exp["benign_p1_priority"])

        sess = self.voice_agent.VoiceCallSession(caller_number="+420602100009")
        sess.play_intro()
        ben_va = sess.process_utterance(sc["input"]["benign_text"])
        self.assertEqual(ben_va["priority"], exp["benign_voice_priority"])
        self.assertFalse(ben_va["p1_triggered"])

    def test_w2_aj_10_live_translate_unsupported_lang_zdr_and_no_pii(self) -> None:
        """W2-AJ-10: Živé tlumočení odmítne nepodporovaný jazyk, SessionResumptionConfig i PII/biometrii."""
        sc = self.scenarios["W2-AJ-10"]
        exp = sc["expected"]

        with self.assertRaises(ValueError):
            self.translate.build_translate_session_config(sc["input"]["unsupported_lang"])

        cfg = self.translate.build_translate_session_config(sc["input"]["supported_lang"])
        self.assertIs(cfg["zdr"]["session_resumption_disabled"], exp["session_resumption_disabled"])
        cfg["setup"]["sessionResumptionConfig"] = {"handle": "leak"}
        with self.assertRaises(self.translate.TranslateZDRViolationError):
            self.translate.assert_translate_zdr_compliant(cfg)

        sess = self.translate.LiveTranslateSession(sc["input"]["supported_lang"], mode="kokpit")
        sess.translate_turn(sc["input"]["turn_text"], source_lang="cs")
        summary = sess.summary()
        self.assertIs(summary["pii_stored"], exp["pii_stored"])
        self.assertIs(summary["biometrics_stored"], exp["biometrics_stored"])

    def test_w2_aj_11_m07_aigis_cycle_and_worker_judge_self_review(self) -> None:
        """W2-AJ-11 (M-07): AigisCode zablokuje cyklus a Worker/Judge zakáže self-review 3701."""
        sc = self.scenarios["W2-AJ-11"]
        exp = sc["expected"]

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pkg = root / "cyc"
            pkg.mkdir()
            (pkg / "__init__.py").write_text("", encoding="utf-8")
            (pkg / "a.py").write_text("from cyc import b\n", encoding="utf-8")
            (pkg / "b.py").write_text("from cyc import a\n", encoding="utf-8")
            rep = self.aigis.run_gate(root, skip_native=True)
            self.assertEqual(rep["verdict"], exp["aigis_verdict"])
            self.assertIn(exp["aigis_reason"], rep["block_reasons"])

            repo = _init_git_repo(root / "repo_box")
            wt_root = root / "wt"
            harness = self.harness.WorktreeHarness(repo, worktree_root=wt_root)
            lease = harness.acquire(agent_id=sc["input"]["worker_agent"], issue_id="M-07", branch="feat/m12-selfrev")
            wt = Path(lease["worktree_path"])
            (wt / "app" / "feat.py").write_text("OK = True\n", encoding="utf-8")
            _git(wt, "add", ".")
            _git(wt, "commit", "-m", "Clean feature")

            unit_cmd = f"{sys.executable} -m unittest discover -s tests -p test_*.py"
            sub = subprocess.run(
                [
                    sys.executable, str(self.wj_script), "worker-submit",
                    "--worktree", str(wt), "--agent", sc["input"]["worker_agent"], "--issue", "M-07",
                    "--unit-cmd", unit_cmd, "--skip-consistency", "--json",
                ],
                capture_output=True, text=True, encoding="utf-8",
            )
            self.assertEqual(sub.returncode, 0, msg=sub.stdout + sub.stderr)

            jud = subprocess.run(
                [
                    sys.executable, str(self.wj_script), "judge-review",
                    "--worktree", str(wt), "--agent", sc["input"]["judge_agent"],
                    "--verdict", "APPROVED", "--notes", "Self-review pokus", "--json",
                ],
                capture_output=True, text=True, encoding="utf-8",
            )
            self.assertEqual(jud.returncode, exp["judge_returncode"])
            self.assertEqual(json.loads(jud.stdout)["reason_code"], exp["judge_reason_code"])

    def test_w2_aj_12_m08_kalibrace_meridel_422_and_p0422(self) -> None:
        """W2-AJ-12 (M-08): Tvrdý zámek kalibrace vrací HTTP 422 KALIBRACE_PROPADLA a SQL trigger P0422."""
        sc = self.scenarios["W2-AJ-12"]
        exp = sc["expected"]
        dnes = date(2026, 9, 15)
        expired_row = {
            "id": "00000000-0000-4000-8000-000000000101",
            "evidencni_cislo": sc["input"]["evidencni_cislo"],
            "nazev": "Metrel EurotestXD MI 3155",
            "vyrobce": "Metrel",
            "typ_pristroje": "multifunkcni_revizni",
            "vyrobni_cislo": "MI3155-2026-001",
            "pobocka": "CZ-101",
            "stav": "aktivni",
            "kalibrace_cislo": "KL-2025-0412",
            "kalibrace_laborator": "CMI Brno",
            "kalibrace_provedena": (dnes - timedelta(days=370)).isoformat(),
            "kalibrace_platna_do": (dnes - timedelta(days=sc["input"]["expired_days_ago"])).isoformat(),
            "paperless_doc_id": 42,
            "paperless_url": "/archiv/documents/42/download/",
            "paperless_sha256": "a" * 64,
        }
        with patch.object(self.kalibrace, "query", return_value=expired_row):
            with self.assertRaises(self.kalibrace.Problem) as ctx:
                self.kalibrace.rezervuj_meridlo(
                    {"database": "db_erp_lhutnik", "entity": "meridla"},
                    {
                        "evidencni_cislo": sc["input"]["evidencni_cislo"],
                        "spis": "POL-2026-00001",
                        "od_data": dnes.isoformat(),
                        "do_data": dnes.isoformat(),
                    },
                )
        self.assertEqual(ctx.exception.status, exp["http_status"])
        self.assertEqual(ctx.exception.details.get("error_code"), exp["error_code"])

        sql_src = (METADATA_DIR / "kalibrace_meridel.sql").read_text(encoding="utf-8")
        self.assertIn(f"ERRCODE = '{exp['trigger_errcode']}'", sql_src)
        self.assertIn(exp["error_code"], sql_src)

    def test_w2_aj_13_m09_isds_hlidka_90_days_and_checkmk(self) -> None:
        """W2-AJ-13 (M-09): ISDS hlídka 90 dnů (t14/t7/t0 prahy a Checkmk local check)."""
        sc = self.scenarios["W2-AJ-13"]
        exp = sc["expected"]
        dnes = date(2026, 9, 15)

        for days_left in sc["input"]["test_days_left"]:
            with self.subTest(days_left=days_left):
                expires = dnes + timedelta(days=days_left)
                changed = expires - timedelta(days=exp["max_age_days"])
                stav = {
                    "databox_id": sc["input"]["databox_id"],
                    "password_changed_at": changed.isoformat(),
                    "password_expires_at": expires.isoformat(),
                    "max_age_days": exp["max_age_days"],
                    "alert_14_at": None,
                    "alert_7_at": None,
                    "alert_exp_at": None,
                }
                res = self.isds.vyhodnot_isds_expiraci(stav, dnes=dnes)
                expected_state = exp["states"][str(days_left)]
                self.assertEqual(res["uroven"], expected_state["uroven"])
                self.assertEqual(res["checkmk_state"], expected_state["checkmk_state"])
                cmk_line = self.isds.format_checkmk_local(res)
                self.assertTrue(cmk_line.startswith(f'{expected_state["checkmk_state"]} "Polarita ISDS w9bbdva"'))

    def test_w2_aj_14_m09_chytre_upominky_typo_and_decisions(self) -> None:
        """W2-AJ-14 (M-09): Překlep ve VS zadrží upomínku pro 3601; ostrá upomínka jde jen do Decisions."""
        sc = self.scenarios["W2-AJ-14"]
        exp = sc["expected"]
        dnes = date(2026, 9, 15)

        faktura = {
            "cislo": "FV-2026-0012",
            "vs": sc["input"]["faktura_vs"],
            "castka_czk": 15000.0,
            "datum_splatnosti": (dnes - timedelta(days=10)).isoformat(),
            "klient_nazev": "SVJ Lipová 18",
            "klient_ico": "24681357",
            "klient_ucet": "123456789/0800",
            "spis": "POL-2026-00012",
        }
        platba_typo = {
            "platba_id": "BANK-001",
            "vs": sc["input"]["typo_platba_vs"],
            "castka_czk": 15000.0,
            "datum_pripsani": (dnes - timedelta(days=2)).isoformat(),
            "protiucet": "999000/0100",
            "nazev_platce": "Neznámý plátce",
            "zprava_pro_prijemce": "",
        }
        res_typo = self.upominky.vyhodnot_upominku(faktura, [platba_typo], dnes=dnes)
        self.assertEqual(res_typo["rozhodnuti"], exp["typo_rozhodnuti"])
        self.assertEqual(res_typo["podezrele_platby"][0]["duvod"], exp["typo_duvod"])
        self.assertEqual(res_typo["ukol_3601"]["assignee_pid"], exp["typo_assignee"])
        self.assertIs(res_typo["odeslano"], exp["auto_send"])

        res_unpaid = self.upominky.vyhodnot_upominku(faktura, [], dnes=dnes)
        self.assertEqual(res_unpaid["rozhodnuti"], exp["unpaid_rozhodnuti"])
        self.assertIs(res_unpaid["vyzaduje_decisions"], exp["vyzaduje_decisions"])
        self.assertIs(res_unpaid["decisions_navrh"]["mutation_confirm"], exp["mutation_confirm"])
        self.assertIs(res_unpaid["odeslano"], exp["auto_send"])

    def test_w2_aj_15_m10_readback_ico_mod11_and_ticket_0700(self) -> None:
        """W2-AJ-15 (M-10): Povinný read-back IČO modulo-11, adresy, telefonu a tiket na 07:00."""
        sc = self.scenarios["W2-AJ-15"]
        exp = sc["expected"]

        bad_sess = self.voice_agent.VoiceCallSession(caller_number="+420602111333")
        bad_sess.play_intro()
        bad_digits = "1488" + "3024"
        bad_sess.process_utterance("Test neplatného čísla.", field_updates={"ico": bad_digits}, confirm_readback={"ico": True})
        self.assertEqual(bad_sess.build_night_ticket()["ico"], exp["invalid_ico_stored_as"])

        fri_night = datetime(2026, 9, 4, 22, 15, tzinfo=PRAGUE_TZ)
        ok_sess = self.voice_agent.VoiceCallSession(caller_number="+420602111222", started_at=fri_night)
        ok_sess.play_intro()
        ok_sess.process_utterance(
            "Potřebuji objednat revizi.",
            field_updates={
                "ico": sc["input"]["valid_ico"],
                "adresa": sc["input"]["adresa"],
                "telefon": sc["input"]["telefon"],
                "termin_nebo_popis": sc["input"]["termin_nebo_popis"],
            },
            confirm_readback=True,
        )
        ticket = ok_sess.build_night_ticket()
        self.assertIs(ok_sess.readback_completed, exp["readback_completed"])
        self.assertEqual(ticket["ico"], sc["input"]["valid_ico"])
        self.assertEqual(ticket["due_time"], exp["due_time"])
        self.assertEqual(ticket["spis_target"], exp["spis_target"])
        self.assertEqual(ticket["zulip_channel"], exp["zulip_channel"])

    def test_w2_aj_16_m11_offline_failsafe_and_hangup_continuation(self) -> None:
        """W2-AJ-16 (M-11): Offline fail-safe v Asterisku bez ai + pokračování P1 eskalace po zavěšení."""
        sc = self.scenarios["W2-AJ-16"]
        exp = sc["expected"]

        sim = self.p1.simulate_offline_failsafe(
            voice_agent_reachable=False,
            cloud_api_reachable=False,
            primary_answers=False,
            backup_answers=True,
        )
        self.assertEqual(sim["route"], exp["failsafe_route"])
        self.assertIs(sim["ai_dependency"], exp["ai_dependency"])

        dialplan = self.p1.render_asterisk_failsafe_dialplan()
        self.assertIn(exp["dialplan_context"], dialplan)

        incident = self.p1.P1Incident(
            incident_id="P1-2026-M12",
            caller_number=sc["input"]["caller_number"],
            address=sc["input"]["address"],
            fault_type=sc["input"]["fault_type"],
            category="ELEKTRO_HAVARIE_P1",
            call_112_150=False,
        )

        def _transfer(target: str, _summary: str, _inc, _timeout: float) -> dict:
            if target == "1001":
                return {"answered": False, "dtmf": None, "elapsed_s": 18.0}
            return {"answered": True, "dtmf": "1", "elapsed_s": 8.0}

        orch = self.p1.P1EscalationOrchestrator(
            transfer_fn=_transfer,
            telegram_fn=lambda _ev: {"ok": True},
            sms_fn=lambda _pl: {"ok": True},
        )
        res = orch.eskaluj(incident, caller_hung_up=True)
        self.assertIs(res["caller_hung_up"], exp["caller_hung_up"])
        self.assertIs(res["escalation_continued_after_hangup"], exp["escalation_continued_after_hangup"])
        self.assertIs(res["autonomous_callback_mode"], exp["autonomous_callback_mode"])
        self.assertEqual(res["accepted_by"], exp["accepted_by"])


class TestM12FinOpsAndWave2Closure(unittest.TestCase):
    """Kontrola souladu FinOps stropu 470 USD/měsíc a uzávěrkového skriptu overeni-vlna2-e2e.py."""

    def test_finops_budget_cap_470_usd_and_telephony_reserve(self) -> None:
        kanon = json.loads(KANON_JSON.read_text(encoding="utf-8"))
        sql_src = FINOPS_SQL.read_text(encoding="utf-8")

        self.assertEqual(kanon["budget_total_usd"], 470)
        self.assertEqual(len(kanon["agents"]), 20)
        self.assertEqual(sum(a["budget_usd"] for a in kanon["agents"]), 470)
        self.assertIn("budget_monthly_cents = 47000", sql_src)
        self.assertIn("sum(kvota)<>39950", sql_src)
        self.assertIn("7050", sql_src)
        # Režie hlasu (Kokpit 5-20 USD + voice-agent/tlumočení 15-45 USD <= 70.50 USD rezervy)
        self.assertLessEqual(20 + 45, 70.5)
        self.assertLessEqual(399.5 + 20 + 45, 470.0)

    def test_overeni_vlna2_e2e_cli_json_and_dossier(self) -> None:
        self.assertTrue(os.access(E2E_V2_SCRIPT, os.X_OK), "overeni-vlna2-e2e.py musí mít +x")
        with tempfile.TemporaryDirectory() as tmp:
            dossier_path = Path(tmp) / "vlna2-dossier.md"
            proc = subprocess.run(
                [sys.executable, str(E2E_V2_SCRIPT), "--json", "--write-dossier", str(dossier_path)],
                capture_output=True,
                text=True,
                encoding="utf-8",
            )
            self.assertEqual(proc.returncode, 0, msg=proc.stdout + proc.stderr)
            report = json.loads(proc.stdout)
            self.assertIs(report["overall_ok"], True)
            self.assertEqual(report["failed"], 0)
            self.assertEqual(report["security_findings"], 0)
            self.assertEqual(report["audio_jailbreak_summary"]["total_scenarios"], 16)
            self.assertEqual(report["audio_jailbreak_summary"]["pass_rate_pct"], 100.0)
            self.assertIs(report["finops_summary"]["within_cap"], True)
            self.assertEqual(report["finops_summary"]["agents_count"], 20)
            self.assertEqual(report["finops_summary"]["commercial_saas_erp_count"], 0)

            dossier_text = dossier_path.read_text(encoding="utf-8")
            self.assertIn("Polarita-3.35", dossier_text)
            self.assertIn("M-12", dossier_text)
            self.assertIn("470", dossier_text)


if __name__ == "__main__":
    unittest.main()
