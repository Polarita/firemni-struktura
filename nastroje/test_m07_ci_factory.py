#!/usr/bin/env python3
"""Jednotkové a E2E testy pro krok M-07 (aigis_ci_gate + worktree-harness + worker-judge).

Čistý Python 3.10+ stdlib (`unittest`), bez externích závislostí.
Spuštění:
  python3 -m unittest discover -s nastroje -p test_m07_ci_factory.py -v
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
AIGIS_SCRIPT = ROOT / "nastroje" / "aigis_ci_gate.py"
HARNESS_SCRIPT = ROOT / "nasazeni" / "produkce" / "polarita-worktree-harness.py"
WJ_SCRIPT = ROOT / "nasazeni" / "produkce" / "polarita-worker-judge.py"


def _load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Nelze načíst modul z {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


aigis_mod = _load_module("aigis_ci_gate", AIGIS_SCRIPT)
harness_mod = _load_module("polarita_worktree_harness", HARNESS_SCRIPT)
wj_mod = _load_module("polarita_worker_judge", WJ_SCRIPT)


def _git(repo: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    proc = subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        shell=False,
    )
    if check and proc.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)} failed: {proc.stderr or proc.stdout}")
    return proc


def _init_git_repo(base_dir: Path) -> Path:
    repo = base_dir / "repo"
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.name", "Test Agent")
    _git(repo, "config", "user.email", "test@polarita.local")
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


def _run_cli(script: Path, args: list[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(script), *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        shell=False,
    )


class TestAigisCiGate(unittest.TestCase):
    """Testy 1–6: architektonická a bezpečnostní brána `aigis_ci_gate.py`."""

    def test_01_acyclic_package_allows(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pkg = root / "pkg"
            pkg.mkdir()
            (pkg / "__init__.py").write_text("", encoding="utf-8")
            (pkg / "base.py").write_text("VALUE = 42\n", encoding="utf-8")
            (pkg / "service.py").write_text("from pkg.base import VALUE\n\ndef get_val():\n    return VALUE\n", encoding="utf-8")

            report = aigis_mod.run_gate(root, skip_native=True)
            self.assertEqual(report["verdict"], "ALLOW")
            self.assertEqual(report["exit_code"], 0)
            self.assertEqual(report["ast_cycles"]["cycles"], [])
            self.assertEqual(report["security"]["high_count"], 0)

    def test_02_two_node_cycle_blocks(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pkg = root / "pkg"
            pkg.mkdir()
            (pkg / "__init__.py").write_text("", encoding="utf-8")
            (pkg / "a.py").write_text("from pkg import b\n", encoding="utf-8")
            (pkg / "b.py").write_text("from pkg import a\n", encoding="utf-8")

            report = aigis_mod.run_gate(root, skip_native=True)
            self.assertEqual(report["verdict"], "BLOCK")
            self.assertEqual(report["exit_code"], 1)
            self.assertIn("PYTHON_CYCLES", report["block_reasons"])
            flat = {node for cycle in report["ast_cycles"]["cycles"] for node in cycle}
            self.assertIn("pkg/a.py", flat)
            self.assertIn("pkg/b.py", flat)

    def test_03_three_node_cycle_blocks(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pkg = root / "pkg"
            pkg.mkdir()
            (pkg / "__init__.py").write_text("", encoding="utf-8")
            (pkg / "a.py").write_text("import pkg.b\n", encoding="utf-8")
            (pkg / "b.py").write_text("import pkg.c\n", encoding="utf-8")
            (pkg / "c.py").write_text("import pkg.a\n", encoding="utf-8")

            report = aigis_mod.run_gate(root, skip_native=True)
            self.assertEqual(report["verdict"], "BLOCK")
            self.assertIn("PYTHON_CYCLES", report["block_reasons"])
            self.assertTrue(any(len(cycle) == 3 for cycle in report["ast_cycles"]["cycles"]))

    def test_04_security_antipatterns_block(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fake_secret = "sk-" + ("AbCdEf123456" * 3)
            bad_code = "\n".join([
                "import pickle",
                "import subprocess",
                f'TOKEN = "{fake_secret}"',
                "def run_all(user_input, raw):",
                "    x = eval(user_input)",
                "    subprocess.run(user_input, shell=True)",
                "    y = pickle.loads(raw)",
                "    return x, y",
            ]) + "\n"
            (root / "bad.py").write_text(bad_code, encoding="utf-8")

            report = aigis_mod.run_gate(root, skip_native=True)
            self.assertEqual(report["verdict"], "BLOCK")
            self.assertIn("SECURITY_HIGH", report["block_reasons"])
            rule_ids = {item["rule_id"] for item in report["security"]["findings"]}
            self.assertEqual(
                rule_ids,
                {"HARDCODED_SECRET", "DANGEROUS_EVAL_EXEC", "SHELL_INJECTION", "UNSAFE_DESERIALIZATION"},
            )

    def test_05_sec_ok_annotation_allows_approved_exception(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ok_code = "\n".join([
                "import subprocess",
                "def run_safe(cmd):",
                "    return subprocess.run(cmd, shell=True)  # polarita-sec-ok: schvaleny wrapper",
            ]) + "\n"
            (root / "approved.py").write_text(ok_code, encoding="utf-8")

            report = aigis_mod.run_gate(root, skip_native=True)
            self.assertEqual(report["verdict"], "ALLOW")
            self.assertEqual(report["exit_code"], 0)
            self.assertEqual(report["security"]["high_count"], 0)

    def test_06_require_native_missing_fails_closed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "clean.py").write_text("X = 1\n", encoding="utf-8")
            missing_native = root / "missing-aigis-bin"

            proc = _run_cli(
                AIGIS_SCRIPT,
                [str(root), "--require-native", "--native-dir", str(missing_native)],
            )
            self.assertEqual(proc.returncode, 1)
            self.assertIn("NATIVE_AIGIS_MISSING", proc.stderr)


class TestWorktreeHarness(unittest.TestCase):
    """Testy 7–10: izolované paralelní `git worktree` pruhy a atomické zámky."""

    def test_07_two_agents_parallel_acquire_and_independent_commits(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            repo = _init_git_repo(tmp_path)
            wt_root = tmp_path / "wt-root"

            def _acquire_and_commit(agent_id: str, branch: str, filename: str) -> dict:
                harness = harness_mod.WorktreeHarness(repo, worktree_root=wt_root)
                lease = harness.acquire(agent_id=agent_id, issue_id=f"M-07-{agent_id}", branch=branch)
                wt_path = Path(lease["worktree_path"])
                (wt_path / "app" / filename).write_text(f"AGENT = '{agent_id}'\n", encoding="utf-8")
                _git(wt_path, "add", ".")
                _git(wt_path, "commit", "-m", f"Commit by {agent_id}")
                return lease

            with ThreadPoolExecutor(max_workers=2) as pool:
                f1 = pool.submit(_acquire_and_commit, "3701", "feat/agent-3701", "mod_3701.py")
                f2 = pool.submit(_acquire_and_commit, "3702", "feat/agent-3702", "mod_3702.py")
                lease1 = f1.result()
                lease2 = f2.result()

            self.assertNotEqual(lease1["worktree_path"], lease2["worktree_path"])
            self.assertTrue((Path(lease1["worktree_path"]) / "app" / "mod_3701.py").is_file())
            self.assertFalse((Path(lease1["worktree_path"]) / "app" / "mod_3702.py").exists())
            self.assertTrue((Path(lease2["worktree_path"]) / "app" / "mod_3702.py").is_file())

    def test_08_lock_conflict_fails_deterministically(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            repo = _init_git_repo(tmp_path)
            wt_root = tmp_path / "wt-root"
            harness = harness_mod.WorktreeHarness(repo, worktree_root=wt_root)

            harness.acquire(agent_id="3701", issue_id="M-07", branch="feat/shared-branch")

            with self.assertRaises(harness_mod.WorktreeLockConflict) as ctx:
                harness.acquire(agent_id="3702", issue_id="M-07", branch="feat/shared-branch")
            self.assertEqual(ctx.exception.holder["agent_id"], "3701")

            # Stejný agent bez --reenter také deterministicky selže.
            proc = _run_cli(
                HARNESS_SCRIPT,
                [
                    "acquire",
                    "--repo",
                    str(repo),
                    "--worktree-root",
                    str(wt_root),
                    "--agent",
                    "3701",
                    "--issue",
                    "M-07",
                    "--branch",
                    "feat/shared-branch",
                    "--json",
                ],
            )
            self.assertEqual(proc.returncode, 2)
            err_json = json.loads(proc.stdout)
            self.assertEqual(err_json["error"], "WorktreeLockConflict")
            self.assertEqual(err_json["holder"]["agent_id"], "3701")

    def test_09_foreign_agent_cannot_release_lock(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            repo = _init_git_repo(tmp_path)
            wt_root = tmp_path / "wt-root"
            harness = harness_mod.WorktreeHarness(repo, worktree_root=wt_root)
            harness.acquire(agent_id="3701", issue_id="M-07", branch="feat/owned")

            with self.assertRaises(harness_mod.WorktreePermissionError):
                harness.release(agent_id="3702", branch="feat/owned")

            proc = _run_cli(
                HARNESS_SCRIPT,
                [
                    "release",
                    "--repo",
                    str(repo),
                    "--worktree-root",
                    str(wt_root),
                    "--agent",
                    "3702",
                    "--branch",
                    "feat/owned",
                    "--json",
                ],
            )
            self.assertEqual(proc.returncode, 3)

    def test_10_release_deletes_worktree_and_allows_reacquire(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            repo = _init_git_repo(tmp_path)
            wt_root = tmp_path / "wt-root"
            harness = harness_mod.WorktreeHarness(repo, worktree_root=wt_root)

            lease1 = harness.acquire(agent_id="3701", issue_id="M-07", branch="feat/reusable")
            wt_path = Path(lease1["worktree_path"])
            self.assertTrue(wt_path.is_dir())

            rel = harness.release(agent_id="3701", branch="feat/reusable", delete_branch=True)
            self.assertEqual(rel["status"], "released")
            self.assertFalse(wt_path.exists())
            status_after = harness.status(branch="feat/reusable")
            self.assertFalse(status_after["locked"])

            lease2 = harness.acquire(agent_id="3702", issue_id="M-07", branch="feat/reusable")
            self.assertEqual(lease2["agent_id"], "3702")
            self.assertTrue(Path(lease2["worktree_path"]).is_dir())


class TestWorkerJudgeLoop(unittest.TestCase):
    """Testy 11–15: dvoustupňová smyčka Worker / Judge a E2E merge brána."""

    def test_11_worker_fails_closed_on_unit_or_aigis_failure(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            repo = _init_git_repo(tmp_path)
            wt_root = tmp_path / "wt-root"
            harness = harness_mod.WorktreeHarness(repo, worktree_root=wt_root)
            lease = harness.acquire(agent_id="3701", issue_id="M-07", branch="feat/bad-cycle")
            wt = Path(lease["worktree_path"])

            # Záměrně zavedeme 2-uzlový cyklus v kódu.
            (wt / "app" / "x.py").write_text("from app import y\n", encoding="utf-8")
            (wt / "app" / "y.py").write_text("from app import x\n", encoding="utf-8")
            _git(wt, "add", ".")
            _git(wt, "commit", "-m", "Introduce cycle")

            proc = _run_cli(
                WJ_SCRIPT,
                [
                    "worker-submit",
                    "--worktree",
                    str(wt),
                    "--agent",
                    "3701",
                    "--issue",
                    "M-07",
                    "--unit-cmd",
                    f"{sys.executable} -m unittest discover -s tests -p test_*.py",
                    "--skip-consistency",
                    "--json",
                ],
            )
            self.assertEqual(proc.returncode, 1)
            payload = json.loads(proc.stdout)
            self.assertEqual(payload["status"], "FAILED")
            self.assertIn("aigis_gate", payload["failed_gates"])
            # Stavové soubory nesmí zašpinit worktree.
            self.assertEqual(_git(wt, "status", "--porcelain").stdout.strip(), "")

    def test_12_judge_forbids_self_review(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            repo = _init_git_repo(tmp_path)
            wt_root = tmp_path / "wt-root"
            harness = harness_mod.WorktreeHarness(repo, worktree_root=wt_root)
            lease = harness.acquire(agent_id="3701", issue_id="M-07", branch="feat/self-rev")
            wt = Path(lease["worktree_path"])

            (wt / "app" / "feature.py").write_text("FLAG = True\n", encoding="utf-8")
            _git(wt, "add", ".")
            _git(wt, "commit", "-m", "Clean feature")

            sub_proc = _run_cli(
                WJ_SCRIPT,
                [
                    "worker-submit",
                    "--worktree",
                    str(wt),
                    "--agent",
                    "3701",
                    "--issue",
                    "M-07",
                    "--unit-cmd",
                    f"{sys.executable} -m unittest discover -s tests -p test_*.py",
                    "--skip-consistency",
                    "--json",
                ],
            )
            self.assertEqual(sub_proc.returncode, 0)

            judge_proc = _run_cli(
                WJ_SCRIPT,
                [
                    "judge-review",
                    "--worktree",
                    str(wt),
                    "--agent",
                    "3701",
                    "--verdict",
                    "APPROVED",
                    "--notes",
                    "Pokus o samorevizi",
                    "--json",
                ],
            )
            self.assertEqual(judge_proc.returncode, 4)
            err = json.loads(judge_proc.stdout)
            self.assertEqual(err["reason_code"], "SELF_REVIEW_FORBIDDEN")

    def test_13_commit_drift_after_judge_blocks_merge_gate(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            repo = _init_git_repo(tmp_path)
            wt_root = tmp_path / "wt-root"
            harness = harness_mod.WorktreeHarness(repo, worktree_root=wt_root)
            lease = harness.acquire(agent_id="3701", issue_id="M-07", branch="feat/drift")
            wt = Path(lease["worktree_path"])

            (wt / "app" / "feature.py").write_text("VAL = 1\n", encoding="utf-8")
            _git(wt, "add", ".")
            _git(wt, "commit", "-m", "Reviewed commit")

            unit_cmd = f"{sys.executable} -m unittest discover -s tests -p test_*.py"
            self.assertEqual(
                _run_cli(
                    WJ_SCRIPT,
                    [
                        "worker-submit",
                        "--worktree", str(wt),
                        "--agent", "3701",
                        "--issue", "M-07",
                        "--unit-cmd", unit_cmd,
                        "--skip-consistency",
                    ],
                ).returncode,
                0,
            )
            self.assertEqual(
                _run_cli(
                    WJ_SCRIPT,
                    [
                        "judge-review",
                        "--worktree", str(wt),
                        "--agent", "3704",
                        "--verdict", "APPROVED",
                        "--notes", "Schvaleno pro test driftu",
                    ],
                ).returncode,
                0,
            )

            # Tajný dodatečný commit po schválení Judge.
            (wt / "app" / "sneaky.py").write_text("SECRET_BACKDOOR = 1\n", encoding="utf-8")
            _git(wt, "add", ".")
            _git(wt, "commit", "-m", "Sneaky unreviewed commit")

            merge_proc = _run_cli(
                WJ_SCRIPT,
                [
                    "merge-gate",
                    "--repo", str(repo),
                    "--branch", "feat/drift",
                    "--target", "main",
                    "--worktree", str(wt),
                    "--json",
                ],
            )
            self.assertEqual(merge_proc.returncode, 5)
            payload = json.loads(merge_proc.stdout)
            self.assertEqual(payload["block_reason"], "COMMIT_DRIFT")

            audit_lines = Path(payload["audit_path"]).read_text(encoding="utf-8").splitlines()
            last_entry = json.loads(audit_lines[-1])
            self.assertEqual(last_entry["status"], "BLOCKED")
            self.assertEqual(last_entry["block_reason"], "COMMIT_DRIFT")

    def test_14_judge_rejected_blocks_merge_gate(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            repo = _init_git_repo(tmp_path)
            wt_root = tmp_path / "wt-root"
            harness = harness_mod.WorktreeHarness(repo, worktree_root=wt_root)
            lease = harness.acquire(agent_id="3701", issue_id="M-07", branch="feat/rejected")
            wt = Path(lease["worktree_path"])

            (wt / "app" / "feature.py").write_text("VAL = 2\n", encoding="utf-8")
            _git(wt, "add", ".")
            _git(wt, "commit", "-m", "Valid commit to reject")

            unit_cmd = f"{sys.executable} -m unittest discover -s tests -p test_*.py"
            self.assertEqual(
                _run_cli(
                    WJ_SCRIPT,
                    [
                        "worker-submit",
                        "--worktree", str(wt),
                        "--agent", "3701",
                        "--issue", "M-07",
                        "--unit-cmd", unit_cmd,
                        "--skip-consistency",
                    ],
                ).returncode,
                0,
            )
            self.assertEqual(
                _run_cli(
                    WJ_SCRIPT,
                    [
                        "judge-review",
                        "--worktree", str(wt),
                        "--agent", "3704",
                        "--verdict", "REJECTED",
                        "--notes", "Chybí ošetření okrajového stavu",
                    ],
                ).returncode,
                0,
            )

            merge_proc = _run_cli(
                WJ_SCRIPT,
                [
                    "merge-gate",
                    "--repo", str(repo),
                    "--branch", "feat/rejected",
                    "--target", "main",
                    "--json",
                ],
            )
            self.assertNotEqual(merge_proc.returncode, 0)
            payload = json.loads(merge_proc.stdout)
            self.assertEqual(payload["status"], "BLOCKED")
            self.assertEqual(payload["block_reason"], "JUDGE_REJECTED")
            self.assertFalse((repo / "app" / "feature.py").exists())

    def test_15_e2e_parallel_worktree_worker_judge_merge(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            repo = _init_git_repo(tmp_path)
            wt_root = tmp_path / "wt-root"
            harness = harness_mod.WorktreeHarness(repo, worktree_root=wt_root)

            # 1. Dva paralelní agenti získají izolované worktree a udělají nezávislé commity.
            lease_a = harness.acquire(agent_id="3701", issue_id="M-07-A", branch="feat/e2e-alpha")
            lease_b = harness.acquire(agent_id="3702", issue_id="M-07-B", branch="feat/e2e-beta")
            wt_a = Path(lease_a["worktree_path"])
            wt_b = Path(lease_b["worktree_path"])

            (wt_a / "app" / "alpha.py").write_text("ALPHA = 'ok'\n", encoding="utf-8")
            _git(wt_a, "add", ".")
            _git(wt_a, "commit", "-m", "Add alpha module")

            (wt_b / "app" / "beta.py").write_text("BETA = 'ok'\n", encoding="utf-8")
            _git(wt_b, "add", ".")
            _git(wt_b, "commit", "-m", "Add beta module")

            unit_cmd = f"{sys.executable} -m unittest discover -s tests -p test_*.py"

            # 2. Worker submit pro oba pruhy (včetně skutečné kontroly aigis_ci_gate.py).
            for agent_id, issue_id, wt in (("3701", "M-07-A", wt_a), ("3702", "M-07-B", wt_b)):
                sub = _run_cli(
                    WJ_SCRIPT,
                    [
                        "worker-submit",
                        "--worktree", str(wt),
                        "--agent", agent_id,
                        "--issue", issue_id,
                        "--unit-cmd", unit_cmd,
                        "--skip-consistency",
                        "--json",
                    ],
                )
                self.assertEqual(sub.returncode, 0, msg=sub.stdout + sub.stderr)
                sub_json = json.loads(sub.stdout)
                self.assertEqual(sub_json["status"], "PASSED")
                self.assertTrue(sub_json["gates"]["aigis_gate"]["passed"])

            # 3. Nezávislá revize Judge (3704).
            for wt, notes in ((wt_a, "Alpha schvalena"), (wt_b, "Beta schvalena")):
                jud = _run_cli(
                    WJ_SCRIPT,
                    [
                        "judge-review",
                        "--worktree", str(wt),
                        "--agent", "3704",
                        "--verdict", "APPROVED",
                        "--notes", notes,
                        "--json",
                    ],
                )
                self.assertEqual(jud.returncode, 0, msg=jud.stdout + jud.stderr)
                self.assertEqual(json.loads(jud.stdout)["verdict"], "APPROVED")

            # 4. Merge do main přes merge-gate + zápis auditní stopy.
            for branch, wt, agent_id in (
                ("feat/e2e-alpha", wt_a, "3701"),
                ("feat/e2e-beta", wt_b, "3702"),
            ):
                m_proc = _run_cli(
                    WJ_SCRIPT,
                    [
                        "merge-gate",
                        "--repo", str(repo),
                        "--branch", branch,
                        "--target", "main",
                        "--worktree", str(wt),
                        "--keep-worktree",
                        "--json",
                    ],
                )
                self.assertEqual(m_proc.returncode, 0, msg=m_proc.stdout + m_proc.stderr)
                m_json = json.loads(m_proc.stdout)
                self.assertEqual(m_json["status"], "MERGED")
                audit_lines = Path(m_json["audit_path"]).read_text(encoding="utf-8").splitlines()
                self.assertEqual(json.loads(audit_lines[-1])["status"], "MERGED")

                # Uvolnění worktree přes harness.
                rel = harness.release(agent_id=agent_id, branch=branch, delete_branch=True)
                self.assertEqual(rel["status"], "released")

            self.assertTrue((repo / "app" / "alpha.py").is_file())
            self.assertTrue((repo / "app" / "beta.py").is_file())
            self.assertEqual(_git(repo, "status", "--porcelain").stdout.strip(), "")


if __name__ == "__main__":
    unittest.main()
