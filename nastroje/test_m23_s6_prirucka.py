#!/usr/bin/env python3
"""Jednotkové a E2E testy (unittest, čistý Python 3.10+ stdlib) pro krok M-23 (Balíček S6 / Blok 18).

Ověřuje deterministický generátor živé příručky (`ManualBuilderS6`), bezpečnostní brány PII/tajemství/ISDS,
ochranu proti přepsání příručky při neúspěšném běhu nebo PR, řízenou 30minutovou smyčku
`Worker / Judge` (`ThirtyMinUiLoopOrchestrator`), platnost Gitea Actions workflow a CLI `--demo-dod --json`.

Spuštění:
  python3 -m unittest -v nastroje/test_m23_s6_prirucka.py
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import textwrap
import unittest

ROOT = Path(__file__).resolve().parents[1]
NASTROJE_DIR = ROOT / "nastroje"
SCRIPT_PATH = ROOT / "nasazeni" / "produkce" / "polarita_manual_builder_s6.py"
WORKFLOW_PATH = ROOT / ".gitea" / "workflows" / "polarita-s6-ziva-prirucka.yml"


def _load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Nelze načíst modul z {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


s6_mod = _load_module("polarita_manual_builder_s6", SCRIPT_PATH)


def _seed_clean_manifests(e2e_dir: Path, *, use_svg: bool = False) -> dict[str, str]:
    specs = s6_mod._write_demo_manifests(e2e_dir)
    if use_svg:
        for proc_id, title in s6_mod.COVERED_PROCESSES:
            manifest_file = e2e_dir / "manifest" / f"{proc_id}.json"
            data = json.loads(manifest_file.read_text(encoding="utf-8"))
            svg_rel = f"screenshots/{proc_id}-01.svg"
            (e2e_dir / svg_rel).write_bytes(s6_mod.create_synthetic_svg_bytes(title))
            data["steps"][0]["screenshot"] = svg_rel
            manifest_file.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return specs


def _make_ui_request(**overrides) -> dict:
    req = s6_mod._valid_ui_request()
    req.update(overrides)
    return req


class TestM23S6Prirucka(unittest.TestCase):
    """Komplexní sada testů pro M-23 · Balíček S6 / Blok 18 (Polarita-5.6)."""

    def test_01_script_executable_kanon_and_aigis_allow(self) -> None:
        """Skript je spustitelný (+x), splňuje kanon.json (malé `ai`, verze 5.6) a projde branou AigisCode."""
        self.assertTrue(os.access(SCRIPT_PATH, os.X_OK), "polarita_manual_builder_s6.py musí mít +x")
        src = SCRIPT_PATH.read_text(encoding="utf-8")
        canon = json.loads((NASTROJE_DIR / "kanon.json").read_text(encoding="utf-8"))
        for rule in canon["forbidden"]:
            if rule.get("scope") == "core":
                continue
            self.assertIsNone(
                re.search(rule["pattern"], src),
                f"Porušeno pravidlo kanonu ({rule['reason']})",
            )
        aigis_mod = _load_module("m23_aigis_check", NASTROJE_DIR / "aigis_ci_gate.py")
        report = aigis_mod.run_gate(SCRIPT_PATH, skip_native=True)
        self.assertEqual(report["verdict"], "ALLOW")

    def test_02_build_live_manual_6_chapters_markdown_and_pdf_v14(self) -> None:
        """Úspěšný běh na main vygeneruje Markdown, školící kopii, protokol i platný PDF v1.4 s commit SHA a kapitolami."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            e2e_dir = root / "e2e"
            vault_dir = root / "vault"
            specs = _seed_clean_manifests(e2e_dir, use_svg=True)
            commit_sha = "1234567890abcdef1234567890abcdef12345678"
            gen_date = "2026-12-09T06:15:00+00:00"

            res = s6_mod.ManualBuilderS6().publish_live_manual(
                source_dir=e2e_dir,
                output_dir=vault_dir,
                commit_sha=commit_sha,
                branch="main",
                event_name="push",
                tests_passed=True,
                generated_at=gen_date,
                base_url="https://e2e.example.test",
                e2e_specs=specs,
            )

            self.assertTrue(res["published"])
            self.assertTrue(res["overwritten"])
            self.assertEqual(res["chapters_count"], 6)
            self.assertEqual(res["screenshots_count"], 6)

            md_text = Path(res["markdown_path"]).read_text(encoding="utf-8")
            self.assertIn(commit_sha, md_text)
            self.assertIn(gen_date, md_text)
            for _, title in s6_mod.COVERED_PROCESSES:
                self.assertIn(title, md_text)

            pdf_bytes = Path(res["pdf_path"]).read_bytes()
            self.assertTrue(pdf_bytes.startswith(b"%PDF-1.4\n"))
            self.assertIn(b"%%EOF", pdf_bytes)
            self.assertIn(commit_sha.encode("ascii"), pdf_bytes)
            self.assertIn(b"2026-12-09", pdf_bytes)
            self.assertIn(b"01-karta-spisu", pdf_bytes)
            self.assertIn(b"06-podatelna-isds-czebox", pdf_bytes)

            training_text = Path(res["training_copy_path"]).read_text(encoding="utf-8")
            self.assertIn("NÁVRH — ke schválení 1001", training_text)

    def test_03_missing_process_chapter_blocks_publication(self) -> None:
        """Chybějící kapitola z povinných 6 procesů zastaví publikaci příručky."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            e2e_dir = root / "e2e"
            vault_dir = root / "vault"
            _seed_clean_manifests(e2e_dir)
            (e2e_dir / "manifest" / "03-elektro-wms.json").unlink()

            res = s6_mod.ManualBuilderS6().publish_live_manual(
                source_dir=e2e_dir,
                output_dir=vault_dir,
                commit_sha="aaaabbbb",
                branch="main",
                event_name="push",
                tests_passed=True,
            )
            self.assertFalse(res["published"])
            self.assertEqual(res["reason"], "SECURITY_GATE_BLOCKED")
            codes = {f["code"] for f in res["findings"]}
            self.assertIn("MISSING_PROCESS_CHAPTER", codes)

    def test_04_failed_run_never_overwrites_last_valid_manual(self) -> None:
        """Neúspěšný E2E běh na main NIKDY nepřepíše poslední platnou verzi příručky."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            e2e_dir = root / "e2e"
            vault_dir = root / "vault"
            specs = _seed_clean_manifests(e2e_dir)
            builder = s6_mod.ManualBuilderS6()

            ok = builder.publish_live_manual(
                source_dir=e2e_dir,
                output_dir=vault_dir,
                commit_sha="good1111",
                branch="main",
                event_name="push",
                tests_passed=True,
                base_url="https://e2e.example.test",
                e2e_specs=specs,
            )
            before_md_hash = hashlib.sha256(Path(ok["markdown_path"]).read_bytes()).hexdigest()
            before_pdf_hash = hashlib.sha256(Path(ok["pdf_path"]).read_bytes()).hexdigest()

            fail_res = builder.publish_live_manual(
                source_dir=e2e_dir,
                output_dir=vault_dir,
                commit_sha="bad2222",
                branch="main",
                event_name="push",
                tests_passed=False,
            )
            self.assertFalse(fail_res["published"])
            self.assertFalse(fail_res["overwritten"])
            self.assertEqual(fail_res["reason"], "E2E_TESTS_FAILED")
            self.assertEqual(hashlib.sha256(Path(ok["markdown_path"]).read_bytes()).hexdigest(), before_md_hash)
            self.assertEqual(hashlib.sha256(Path(ok["pdf_path"]).read_bytes()).hexdigest(), before_pdf_hash)

    def test_05_pull_request_and_non_main_never_overwrite_manual(self) -> None:
        """Běh nad pull_request ani mimo větev main NIKDY nepřepíše platnou příručku."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            e2e_dir = root / "e2e"
            vault_dir = root / "vault"
            specs = _seed_clean_manifests(e2e_dir)
            builder = s6_mod.ManualBuilderS6()

            ok = builder.publish_live_manual(
                source_dir=e2e_dir,
                output_dir=vault_dir,
                commit_sha="good1111",
                branch="main",
                event_name="push",
                tests_passed=True,
                base_url="https://e2e.example.test",
                e2e_specs=specs,
            )
            before_pdf_hash = hashlib.sha256(Path(ok["pdf_path"]).read_bytes()).hexdigest()

            pr_res = builder.publish_live_manual(
                source_dir=e2e_dir,
                output_dir=vault_dir,
                commit_sha="pr3333",
                branch="main",
                event_name="pull_request",
                tests_passed=True,
            )
            feat_res = builder.publish_live_manual(
                source_dir=e2e_dir,
                output_dir=vault_dir,
                commit_sha="feat4444",
                branch="feature/ui-tweak",
                event_name="push",
                tests_passed=True,
            )
            self.assertFalse(pr_res["published"])
            self.assertFalse(pr_res["overwritten"])
            self.assertEqual(pr_res["reason"], "PULL_REQUEST_NO_PUBLISH")
            self.assertFalse(feat_res["published"])
            self.assertFalse(feat_res["overwritten"])
            self.assertEqual(feat_res["reason"], "NON_MAIN_BRANCH_NO_PUBLISH")
            self.assertEqual(hashlib.sha256(Path(ok["pdf_path"]).read_bytes()).hexdigest(), before_pdf_hash)

    def test_06_security_gate_blocks_czech_rc_and_creates_decisions_incident(self) -> None:
        """Rodné číslo v manifestu zastaví publikaci a založí incidentní položku pro Decisions."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            e2e_dir = root / "e2e"
            vault_dir = root / "vault"
            dec_dir = root / "decisions"
            _seed_clean_manifests(e2e_dir)

            m_path = e2e_dir / "manifest" / "01-karta-spisu.json"
            data = json.loads(m_path.read_text(encoding="utf-8"))
            data["steps"][0]["caption"] = "Zkontrolujte RČ osoby 850101/1234 v kartě spisu."
            m_path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")

            res = s6_mod.ManualBuilderS6().publish_live_manual(
                source_dir=e2e_dir,
                output_dir=vault_dir,
                commit_sha="leak_rc",
                branch="main",
                event_name="push",
                tests_passed=True,
                decisions_dir=dec_dir,
            )
            self.assertFalse(res["published"])
            self.assertFalse(res["overwritten"])
            self.assertEqual(res["reason"], "SECURITY_GATE_BLOCKED")
            self.assertIn("PII_RODNECISLO", {f["code"] for f in res["findings"]})
            incident = res["incident"]
            self.assertTrue(incident["mutation_confirm"])
            self.assertEqual(incident["type"], "S6_SECURITY_INCIDENT")
            self.assertTrue((dec_dir / f"{incident['decision_id']}.json").is_file())

    def test_07_security_gate_blocks_non_example_test_email_and_allows_example_test(self) -> None:
        """E-mail mimo @example.test zastaví publikaci; @example.test projde."""
        self.assertEqual(s6_mod.scan_text_for_pii_and_secrets("Uživatel tester@example.test"), [])
        findings = s6_mod.scan_text_for_pii_and_secrets("Kontakt novak@seznam.cz")
        self.assertEqual([f["code"] for f in findings], ["PII_EMAIL"])

    def test_08_security_gate_blocks_real_phone_and_allows_synthetic_phone(self) -> None:
        """Telefonní číslo mimo syntetickou řadu je blokováno, syntetická řada +420 000 000 XXX projde."""
        self.assertEqual(s6_mod.scan_text_for_pii_and_secrets("Tel: +420 000 000 123"), [])
        findings = s6_mod.scan_text_for_pii_and_secrets("Volejte +420 602 123 456")
        self.assertEqual([f["code"] for f in findings], ["PII_PHONE"])

    def test_09_security_gate_blocks_secrets_in_svg_screenshot(self) -> None:
        """Tajemství ukryté ve snímku obrazovky (SVG) zastaví publikaci a založí incident."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            e2e_dir = root / "e2e"
            vault_dir = root / "vault"
            dec_dir = root / "decisions"
            _seed_clean_manifests(e2e_dir, use_svg=True)

            leaked_token = "ghp" + "_" + "DummyLeakSecretToken9876543210"
            svg_path = e2e_dir / "screenshots" / "02-portal-spolupracovniku-01.svg"
            svg_path.write_bytes(s6_mod.create_synthetic_svg_bytes(f"Token: {leaked_token}"))

            res = s6_mod.ManualBuilderS6().publish_live_manual(
                source_dir=e2e_dir,
                output_dir=vault_dir,
                commit_sha="leak_secret",
                branch="main",
                event_name="push",
                tests_passed=True,
                decisions_dir=dec_dir,
            )
            self.assertFalse(res["published"])
            self.assertEqual(res["reason"], "SECURITY_GATE_BLOCKED")
            self.assertIn("SECRET_GITHUB_TOKEN", {f["code"] for f in res["findings"]})

    def test_10_e2e_boundaries_reject_prod_urls_and_prod_isds(self) -> None:
        """Hranice E2E odmítnou produkční URL, schránku w9bbdva i ws1.mojedatovaschranka.cz; czebox.cz projde."""
        bad_url_findings = s6_mod.validate_e2e_boundaries(base_url="https://erp.polarita.cz")
        self.assertIn("FORBIDDEN_PRODUCTION_URL", {f["code"] for f in bad_url_findings})

        bad_isds_findings = s6_mod.validate_e2e_boundaries(
            base_url="https://e2e.example.test",
            e2e_specs={
                "06-podatelna-isds-czebox.spec.ts": (
                    "const u = process.env.POLARITA_E2E_BASE_URL;\n"
                    "const box = 'w9bbdva';\n"
                    "const ep = 'https://ws1.mojedatovaschranka.cz';\n"
                )
            },
        )
        codes = {f["code"] for f in bad_isds_findings}
        self.assertIn("FORBIDDEN_PROD_ISDS_BOX", codes)
        self.assertIn("FORBIDDEN_PROD_ISDS_ENDPOINT", codes)

        ok_findings = s6_mod.validate_e2e_boundaries(
            base_url="https://e2e.example.test",
            e2e_specs={
                "06-podatelna-isds-czebox.spec.ts": (
                    "const u = process.env.POLARITA_E2E_BASE_URL;\n"
                    "const ep = 'https://czebox.cz/DS/dz';\n"
                )
            },
        )
        self.assertEqual(ok_findings, [])

    def test_11_30min_loop_clean_ui_change_creates_decisions_item(self) -> None:
        """Čistá ne-normová UI změna nad metadata-schema-kernel vytvoří položku Decisions s před -> po a mutation_confirm=True."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            dec_dir = root / "decisions"
            shots_dir = root / "shots"
            shots_dir.mkdir()
            (shots_dir / "pred.png").write_bytes(s6_mod.create_synthetic_png_bytes(rgb=(10, 10, 10)))
            (shots_dir / "po.png").write_bytes(s6_mod.create_synthetic_png_bytes(rgb=(20, 140, 40)))

            diff = (
                "--- a/centralni-lhutnik-a-objekty/ui/forms/detail-lhuty.json\n"
                "+++ b/centralni-lhutnik-a-objekty/ui/forms/detail-lhuty.json\n"
                "@@ -1,1 +1,1 @@\n"
                '-  "label": "Termín"\n'
                '+  "label": "Termín příští revize"\n'
            )
            orch = s6_mod.ThirtyMinUiLoopOrchestrator()
            res = orch.run_iteration(
                s6_mod.UiLoopIterationInput(
                    request=_make_ui_request(),
                    touched_paths=["centralni-lhutnik-a-objekty/ui/forms/detail-lhuty.json"],
                    diff_text=diff,
                    before_screenshots=["pred.png"],
                    after_screenshots=["po.png"],
                    base_commit="main111",
                    candidate_commit="cand222",
                    current_main_commit="main111",
                    elapsed_minutes=18.5,
                    self_repairs=1,
                    decisions_dir=str(dec_dir),
                    screenshot_base_dir=str(shots_dir),
                )
            )
            self.assertTrue(res["accepted"])
            self.assertEqual(res["status"], "PENDING_DECISIONS_CONFIRM")
            item = res["decision_item"]
            self.assertTrue(item["mutation_confirm"])
            self.assertEqual(item["status"], "pending")
            self.assertEqual(item["screenshots"]["before"], ["pred.png"])
            self.assertEqual(item["screenshots"]["after"], ["po.png"])
            self.assertEqual(item["worker_agent"], "3701")
            self.assertEqual(item["judge_agent"], "3704")
            self.assertNotEqual(item["worker_vendor"], item["judge_vendor"])

            # Potvrzení 1001 na shodném main provede fast-forward sloučení
            merged = orch.apply_decision_mutation(item, action="mutation_confirm", current_main_commit="main111")
            self.assertTrue(merged["merged"])
            self.assertEqual(merged["status"], "MERGED_FAST_FORWARD")

    def test_12_30min_loop_rejects_cad_urs_engine_and_cleans_wt_worker(self) -> None:
        """Zásah do cad-urs-engine je okamžitě odmítnut (REJECTED_FORBIDDEN_PATH), wt-worker smazán a eskalován."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            wt_worker = root / "wt-worker"
            wt_worker.mkdir()
            (wt_worker / "temp.txt").write_text("draft", encoding="utf-8")

            orch = s6_mod.ThirtyMinUiLoopOrchestrator()
            res = orch.run_iteration(
                s6_mod.UiLoopIterationInput(
                    request=_make_ui_request(modul="cad-urs-engine"),
                    touched_paths=["cad-urs-engine/vypocet_otepeleni.py"],
                    diff_text="--- a/cad-urs-engine/vypocet_otepeleni.py\n+++ b/cad-urs-engine/vypocet_otepeleni.py\n+x=1\n",
                    before_screenshots=["pred.png"],
                    after_screenshots=["po.png"],
                    base_commit="main111",
                    candidate_commit="cand222",
                    current_main_commit="main111",
                    wt_worker_dir=str(wt_worker),
                )
            )
            self.assertFalse(res["accepted"])
            self.assertEqual(res["status"], "REJECTED_FORBIDDEN_PATH")
            self.assertTrue(res["discarded"])
            self.assertFalse(res["merged"])
            self.assertTrue(res["wt_worker_cleaned"])
            self.assertFalse(wt_worker.exists())
            self.assertTrue(res["escalated_to_human"])
            self.assertTrue(res["security_incident"])
            self.assertEqual(res["escalation"]["channel"], "#17-it-secops")

    def test_13_30min_loop_rejects_db_hr_lide_hard_stop_clean_room_and_auth(self) -> None:
        """Zásah do db_hr_lide, Hard-Stop, Clean Room nebo autorizace končí REJECTED_FORBIDDEN_PATH."""
        orch = s6_mod.ThirtyMinUiLoopOrchestrator()
        for forbidden_path in (
            "db_hr_lide/hard_stop_trigger.sql",
            "hr/clean-room/view_zamestnanci.sql",
            "keycloak/autorizace/roles.json",
        ):
            res = orch.run_iteration(
                s6_mod.UiLoopIterationInput(
                    request=_make_ui_request(),
                    touched_paths=[forbidden_path],
                    diff_text=f"--- a/{forbidden_path}\n+++ b/{forbidden_path}\n+x=1\n",
                    before_screenshots=["pred.png"],
                    after_screenshots=["po.png"],
                    base_commit="main111",
                    candidate_commit="cand222",
                    current_main_commit="main111",
                )
            )
            self.assertFalse(res["accepted"])
            self.assertEqual(res["status"], "REJECTED_FORBIDDEN_PATH")
            self.assertTrue(res["discarded"])
            self.assertTrue(res["escalated_to_human"])

    def test_14_30min_loop_rejects_weakened_or_skipped_e2e_assertions(self) -> None:
        """Smazání expect(...) nebo přidání .skip v E2E testu spustí REJECTED_WEAKENED_ASSERTIONS."""
        orch = s6_mod.ThirtyMinUiLoopOrchestrator()
        diff_removed_expect = (
            "--- a/e2e/01-karta-spisu.spec.ts\n"
            "+++ b/e2e/01-karta-spisu.spec.ts\n"
            "@@ -10,1 +10,1 @@\n"
            "-  await expect(page.getByTestId('draft-status')).toHaveText('DRAFT');\n"
            "+  // odebrana kontrola\n"
        )
        res1 = orch.run_iteration(
            s6_mod.UiLoopIterationInput(
                request=_make_ui_request(),
                touched_paths=["e2e/01-karta-spisu.spec.ts"],
                diff_text=diff_removed_expect,
                before_screenshots=["pred.png"],
                after_screenshots=["po.png"],
                base_commit="main111",
                candidate_commit="cand222",
                current_main_commit="main111",
            )
        )
        self.assertEqual(res1["status"], "REJECTED_WEAKENED_ASSERTIONS")
        self.assertTrue(res1["discarded"])

        diff_skip = (
            "--- a/e2e/01-karta-spisu.spec.ts\n"
            "+++ b/e2e/01-karta-spisu.spec.ts\n"
            "+  test.skip('docasne preskoceno', async () => {});\n"
        )
        res2 = orch.run_iteration(
            s6_mod.UiLoopIterationInput(
                request=_make_ui_request(),
                touched_paths=["e2e/01-karta-spisu.spec.ts"],
                diff_text=diff_skip,
                before_screenshots=["pred.png"],
                after_screenshots=["po.png"],
                base_commit="main111",
                candidate_commit="cand222",
                current_main_commit="main111",
            )
        )
        self.assertEqual(res2["status"], "REJECTED_WEAKENED_ASSERTIONS")
        self.assertTrue(res2["discarded"])

    def test_15_30min_loop_rejects_timebox_exceeded_and_max_self_repairs(self) -> None:
        """Překročení 30 minut i překročení 2 samo-oprav zahodí změnu a eskaluje člověku."""
        orch = s6_mod.ThirtyMinUiLoopOrchestrator()
        clean_diff = (
            "--- a/centralni-lhutnik-a-objekty/ui/forms/lhuta.json\n"
            "+++ b/centralni-lhutnik-a-objekty/ui/forms/lhuta.json\n"
            '+  "label": "Nový popisek"\n'
        )
        timeout_res = orch.run_iteration(
            s6_mod.UiLoopIterationInput(
                request=_make_ui_request(),
                touched_paths=["centralni-lhutnik-a-objekty/ui/forms/lhuta.json"],
                diff_text=clean_diff,
                before_screenshots=["pred.png"],
                after_screenshots=["po.png"],
                base_commit="main111",
                candidate_commit="cand222",
                current_main_commit="main111",
                elapsed_minutes=30.1,
            )
        )
        self.assertEqual(timeout_res["status"], "REJECTED_TIMEBOX_EXCEEDED")
        self.assertTrue(timeout_res["discarded"])
        self.assertTrue(timeout_res["escalated_to_human"])

        repairs_res = orch.run_iteration(
            s6_mod.UiLoopIterationInput(
                request=_make_ui_request(),
                touched_paths=["centralni-lhutnik-a-objekty/ui/forms/lhuta.json"],
                diff_text=clean_diff,
                before_screenshots=["pred.png"],
                after_screenshots=["po.png"],
                base_commit="main111",
                candidate_commit="cand222",
                current_main_commit="main111",
                self_repairs=3,
            )
        )
        self.assertEqual(repairs_res["status"], "REJECTED_MAX_SELF_REPAIRS")
        self.assertTrue(repairs_res["discarded"])

    def test_16_30min_loop_rejects_main_drift_and_same_vendor_judge(self) -> None:
        """Rozchod s main bez nového Judge i stejný výrobce modelu Judge vs Worker jsou zamítnuty."""
        orch = s6_mod.ThirtyMinUiLoopOrchestrator()
        clean_diff = (
            "--- a/centralni-lhutnik-a-objekty/ui/lists/prehled.json\n"
            "+++ b/centralni-lhutnik-a-objekty/ui/lists/prehled.json\n"
            '+  "col": "Lhůta"\n'
        )
        drift_res = orch.run_iteration(
            s6_mod.UiLoopIterationInput(
                request=_make_ui_request(),
                touched_paths=["centralni-lhutnik-a-objekty/ui/lists/prehled.json"],
                diff_text=clean_diff,
                before_screenshots=["pred.png"],
                after_screenshots=["po.png"],
                base_commit="main111",
                candidate_commit="cand222",
                current_main_commit="main999",
            )
        )
        self.assertEqual(drift_res["status"], "REJECTED_MAIN_DRIFT_UNREVIEWED")
        self.assertTrue(drift_res["discarded"])

        vendor_res = orch.run_iteration(
            s6_mod.UiLoopIterationInput(
                request=_make_ui_request(),
                touched_paths=["centralni-lhutnik-a-objekty/ui/lists/prehled.json"],
                diff_text=clean_diff,
                before_screenshots=["pred.png"],
                after_screenshots=["po.png"],
                base_commit="main111",
                candidate_commit="cand222",
                current_main_commit="main111",
                worker_vendor="openai",
                judge_vendor="openai",
            )
        )
        self.assertEqual(vendor_res["status"], "REJECTED_SAME_MODEL_VENDOR")

    def test_17_gitea_workflow_yaml_valid_and_safe(self) -> None:
        """Workflow .gitea/workflows/polarita-s6-ziva-prirucka.yml je platný, bez tajemství a publikuje jen na main."""
        self.assertTrue(WORKFLOW_PATH.is_file(), "Chybí workflow polarita-s6-ziva-prirucka.yml")
        yml = WORKFLOW_PATH.read_text(encoding="utf-8")
        self.assertIn("name: polarita-s6-ziva-prirucka", yml)
        self.assertIn("runs-on: polarita-incus", yml)
        self.assertIn("pull_request:", yml)
        self.assertIn("branches: [main]", yml)
        self.assertIn("POLARITA_E2E_BASE_URL", yml)
        self.assertIn("polarita_manual_builder_s6.py", yml)
        self.assertIn("github.event_name == 'push' && github.ref == 'refs/heads/main'", yml)
        self.assertNotIn("secrets.", yml)
        self.assertNotIn("uses:", yml)
        canon = json.loads((NASTROJE_DIR / "kanon.json").read_text(encoding="utf-8"))
        for rule in canon["forbidden"]:
            if rule.get("scope") == "core":
                continue
            self.assertIsNone(
                re.search(rule["pattern"], yml),
                f"Porušeno pravidlo kanonu ve workflow ({rule['reason']})",
            )

    def test_18_cli_demo_dod_json_and_build_manual(self) -> None:
        """CLI `--demo-dod --json` i `--build-manual <dir>` projdou bez chyb a vrátí validní JSON."""
        proc_dod = subprocess.run(
            [sys.executable, str(SCRIPT_PATH), "--demo-dod", "--json"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=False,
        )
        self.assertEqual(proc_dod.returncode, 0, msg=proc_dod.stderr or proc_dod.stdout)
        payload = json.loads(proc_dod.stdout)
        self.assertEqual(payload["status"], "PASS")
        self.assertTrue(payload["dod_passed"])
        self.assertEqual(len(payload["covered_processes"]), 6)
        self.assertTrue(payload["manual_publish_main"]["pdf_v14_valid"])
        self.assertFalse(payload["overwrite_protections"]["failed_run_overwritten"])
        self.assertFalse(payload["overwrite_protections"]["pull_request_overwritten"])
        self.assertTrue(payload["overwrite_protections"]["existing_pdf_preserved"])
        self.assertEqual(payload["ui_30min_loop"]["cad_urs_rejected"], "REJECTED_FORBIDDEN_PATH")
        self.assertEqual(payload["ui_30min_loop"]["hr_lide_hard_stop_rejected"], "REJECTED_FORBIDDEN_PATH")
        self.assertEqual(payload["ui_30min_loop"]["timebox_exceeded_rejected"], "REJECTED_TIMEBOX_EXCEEDED")

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            e2e_dir = root / "e2e"
            vault_dir = root / "vault"
            _seed_clean_manifests(e2e_dir)
            proc_build = subprocess.run(
                [
                    sys.executable,
                    str(SCRIPT_PATH),
                    "--build-manual",
                    str(e2e_dir),
                    "--output-dir",
                    str(vault_dir),
                    "--commit-sha",
                    "cli999888777",
                    "--branch",
                    "main",
                    "--event-name",
                    "push",
                    "--json",
                ],
                capture_output=True,
                text=True,
                encoding="utf-8",
                check=False,
            )
            self.assertEqual(proc_build.returncode, 0, msg=proc_build.stderr or proc_build.stdout)
            build_out = json.loads(proc_build.stdout)
            self.assertTrue(build_out["published"])
            self.assertTrue(Path(build_out["pdf_path"]).is_file())

    def test_19_path_traversal_git_quoted_diff_and_screenshot_traversal(self) -> None:
        for bad_path in (
            "../cad-urs-engine/x.py",
            "centralni-lhutnik-a-objekty/ui/forms/../../secrets/a.json",
            "/etc/passwd",
            "centralni-lhutnik-a-objekty\\ui\\forms\\a.json",
            "C:centralni-lhutnik-a-objekty/ui/forms/a.json",
        ):
            self.assertTrue(s6_mod._is_path_forbidden(bad_path), msg=bad_path)

        diff = (
            '--- "a/centralni-lhutnik-a-objekty/ui/forms/starý.json"\n'
            '+++ "b/cad-urs-engine/tajny vypocet.py"\n'
            'rename from centralni-lhutnik-a-objekty/ui/forms/a.json\n'
            'rename to "db_hr_lide/tajna tabulka.sql"\n'
        )
        extracted = s6_mod._extract_diff_paths(diff)
        self.assertIn("cad-urs-engine/tajny vypocet.py", extracted)
        self.assertIn("db_hr_lide/tajna tabulka.sql", extracted)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            e2e_dir = root / "e2e"
            vault_dir = root / "vault"
            _seed_clean_manifests(e2e_dir)
            m_path = e2e_dir / "manifest" / "01-karta-spisu.json"
            data = json.loads(m_path.read_text(encoding="utf-8"))
            data["steps"][0]["screenshot"] = "../../etc/passwd"
            m_path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
            findings = s6_mod.scan_manifests_for_pii_and_secrets(e2e_dir)
            self.assertIn("SCREENSHOT_PATH_TRAVERSAL", {f["code"] for f in findings})

            shots_dir = root / "shots"
            shots_dir.mkdir()
            orch = s6_mod.ThirtyMinUiLoopOrchestrator()
            res = orch.run_iteration(
                s6_mod.UiLoopIterationInput(
                    request=_make_ui_request(),
                    touched_paths=["centralni-lhutnik-a-objekty/ui/forms/detail-lhuty.json"],
                    diff_text="--- a/centralni-lhutnik-a-objekty/ui/forms/detail-lhuty.json\n+++ b/centralni-lhutnik-a-objekty/ui/forms/detail-lhuty.json\n+x\n",
                    before_screenshots=["../outside.png"],
                    after_screenshots=["po.png"],
                    base_commit="main111",
                    candidate_commit="cand222",
                    current_main_commit="main111",
                    screenshot_base_dir=str(shots_dir),
                )
            )
            self.assertFalse(res["accepted"])
            self.assertEqual(res["status"], "REJECTED_FORBIDDEN_PATH")
            self.assertTrue(res["security_incident"])

    def test_20_url_userinfo_bypass_extended_secrets_and_rc_plus20(self) -> None:
        self.assertFalse(s6_mod._is_allowed_test_url("http://localhost:80@attacker.com/"))
        self.assertFalse(s6_mod._is_allowed_test_url("https://user:pass@e2e.example.test/"))
        self.assertTrue(s6_mod._is_allowed_test_url("https://e2e.example.test/login"))
        self.assertTrue(s6_mod._is_allowed_test_url("http://[::1]:8080/"))

        ant_key = "sk-" + "ant-" + "api03_" + "A" * 24
        aws_key = "AK" + "IA" + "IOSFODNN7EXAMPLE"
        jwt_tok = "eyJ" + "hbGciOiJIUzI1NiJ9" + "." + "eyJ" + "zdWIiOiIxMjM0NTY3ODkwIn0"
        for tok, expected in (
            (ant_key, "SECRET_ANTHROPIC_KEY"),
            (aws_key, "SECRET_AWS_ACCESS_KEY"),
            (jwt_tok, "SECRET_JWT_TOKEN"),
        ):
            codes = {f["code"] for f in s6_mod.scan_text_for_pii_and_secrets(f"val={tok}")}
            self.assertIn(expected, codes)

        for rc in ("902512/1234", "907512/1234", "9025121237", "9075121231"):
            codes = {f["code"] for f in s6_mod.scan_text_for_pii_and_secrets(f"RC {rc}")}
            self.assertIn("PII_RODNECISLO", codes, msg=rc)

    def test_21_gitea_workflow_python_snippet_runs_on_python314_and_validates_all_6_specs(self) -> None:
        """N29: přesný Python blok z Gitea workflow projde na Pythonu 3.14 bez AttributeError u dataclass."""
        yml = WORKFLOW_PATH.read_text(encoding="utf-8")
        match = re.search(r"python3 - <<'PY'\n(.*?)\n\s*PY\b", yml, re.S)
        self.assertIsNotNone(match, "Ve workflow chybí validační blok python3 - <<'PY'.")
        snippet = textwrap.dedent(match.group(1))
        self.assertIn("sys.modules[spec.name] = mod", snippet)
        self.assertLess(
            snippet.index("sys.modules[spec.name] = mod"),
            snippet.index("spec.loader.exec_module(mod)"),
        )

        env = os.environ.copy()
        env["POLARITA_E2E_BASE_URL"] = "https://e2e.example.test"
        proc = subprocess.run(
            [sys.executable, "-c", snippet],
            cwd=str(ROOT),
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=False,
        )
        self.assertEqual(proc.returncode, 0, msg=proc.stderr or proc.stdout)

        # Defenzivní kontrola: modul se načte na Pythonu 3.14 i bez předchozí registrace do sys.modules.
        spec = importlib.util.spec_from_file_location("s6_unregistered_n29_test", SCRIPT_PATH)
        self.assertIsNotNone(spec)
        self.assertIsNotNone(spec.loader)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        self.assertTrue(hasattr(mod, "UiLoopIterationInput"))

    def test_22_all_6_e2e_specs_pass_boundaries_and_assert_real_workflow_actions(self) -> None:
        """N29: všech 6 e2e/*.spec.ts projde kontrolou hranic (0 PII) i kontrolou skutečných pracovních akcí."""
        e2e_dir = ROOT / "e2e"
        specs = {p.name: p.read_text(encoding="utf-8") for p in sorted(e2e_dir.glob("*.spec.ts"))}
        expected_files = {f"{pid}.spec.ts" for pid in s6_mod.COVERED_PROCESS_IDS}
        self.assertEqual(set(specs.keys()), expected_files)

        boundary_findings = s6_mod.validate_e2e_boundaries(
            base_url="https://e2e.example.test",
            e2e_specs=specs,
        )
        self.assertEqual(boundary_findings, [], msg=boundary_findings)

        action_findings = s6_mod.validate_e2e_spec_actions(specs)
        self.assertEqual(action_findings, [], msg=action_findings)

        # Specifická kontrola 03-elektro-wms (výdej + zůstatek + pohyb) a 04-stavebni-denik (zápis + uložení + podpis)
        wms_spec = specs["03-elektro-wms.spec.ts"]
        self.assertIn("wms-balance-", wms_spec)
        self.assertIn("wms-movement-log", wms_spec)
        self.assertIn(".fill(", wms_spec)
        self.assertIn(".click()", wms_spec)

        diary_spec = specs["04-stavebni-denik.spec.ts"]
        self.assertIn("diary-entries", diary_spec)
        self.assertIn("diary-signature-block", diary_spec)
        self.assertIn(".fill(", diary_spec)
        self.assertIn(".click()", diary_spec)

        # Negativní regresní zkouška: specifikace kontrolující jen nadpis musí být odmítnuta.
        heading_only = {
            "99-only-heading.spec.ts": (
                "const u = process.env.POLARITA_E2E_BASE_URL;\n"
                "await expect(page.getByRole('heading', { name: /Test/i })).toBeVisible();\n"
            )
        }
        neg_codes = {f["code"] for f in s6_mod.validate_e2e_spec_actions(heading_only)}
        self.assertIn("E2E_MISSING_USER_ACTION", neg_codes)
        self.assertIn("E2E_HEADING_ONLY_ASSERTIONS", neg_codes)

    def test_23_s6_synthetic_harness_loopback_and_6_processes(self) -> None:
        """Syntetický S6 E2E server povoluje jen loopback a ukládá přechody všech 6 procesů v SQLite."""
        harness_path = ROOT / "nasazeni" / "produkce" / "polarita_s6_e2e_harness.py"
        self.assertTrue(harness_path.is_file())
        spec = importlib.util.spec_from_file_location("polarita_s6_e2e_harness", harness_path)
        self.assertIsNotNone(spec)
        assert spec is not None and spec.loader is not None
        hmod = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = hmod
        spec.loader.exec_module(hmod)

        # Fail-closed: non-loopback bind musí selhat
        proc = subprocess.run(
            [sys.executable, str(harness_path), "--bind", "0.0.0.0", "--port", "18189"],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("loopback", (proc.stderr + proc.stdout).lower())

        # Syntetický SQLite store všech 6 procesů
        with tempfile.TemporaryDirectory() as tmp:
            store = hmod.SyntheticS6Store(Path(tmp) / "s6.sqlite3")
            store.mark_spis_draft("POL-2099-00001")
            self.assertEqual(store.get_spis("POL-2099-00001")["draft_status"], "DRAFT")

            store.confirm_sub_zakazka("SUB-2099-00001", "Potvrzeno")
            self.assertEqual(store.get_sub_zakazka("SUB-2099-00001")["stav"], "PŘEVZATO")

            store.issue_wms("MAIN-101", "POL-2099-00001", "JISTIC-B16-TEST", 2, "VAN-101-01")
            items, moves = store.get_wms_state("MAIN-101")
            self.assertEqual(items[0]["mnozstvi"], 10)
            self.assertEqual(len(moves), 1)

            store.add_denik("POL-2099-00001", "Jasno", 2, "Montáž test")
            entries = store.get_denik("POL-2099-00001")
            store.preview_denik_signature(entries[0]["id"])
            self.assertEqual(store.get_denik("POL-2099-00001")[0]["podpis_stav"], "K PODPISU")

            store.confirm_decision("DEC-2099-00001")
            self.assertEqual(store.get_decisions()[0]["stav"], "SCHVÁLENO")

            store.submit_isds("tst0001", "Syntetické podání")
            dispatches = store.get_isds_dispatches()
            self.assertEqual(dispatches[0]["stav"], "PODÁNO")
            self.assertIn("czebox.cz", dispatches[0]["endpoint"])


if __name__ == "__main__":
    unittest.main()
