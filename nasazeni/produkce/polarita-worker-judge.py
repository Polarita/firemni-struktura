#!/usr/bin/env python3
"""Dvoustupňová smyčka Worker / Judge s deterministickými branami dokončení.

Krok M-07 Master plánu Polarita s.r.o. (vzor `codex-runner`).
Čistý Python 3.10+ stdlib, bez externích závislostí.

Stavové záznamy ukládá výhradně mimo pracovní strom do:
  `<git-common-dir>/polarita-wj/<safe_branch>/`
    - `worker-manifest.json`
    - `judge-verdict.json`
    - `merge-audit.jsonl`

Fáze:
  1. `worker-submit`: ověří `clean_tree`, `unit_tests`, `consistency`, `aigis_gate`
     a zapíše `worker-manifest.json` se SHA-256 otiskem.
  2. `judge-review`: nezávislá revize druhým agentem (zákaz samorevize,
     kontrola driftu commitu a integrity manifestu, volitelné znovuspouštění bran).
  3. `merge-gate`: exkluzivně zamčená fail-closed brána pro sloučení do cílové
     větve se zápisem do `merge-audit.jsonl`.
"""

from __future__ import annotations

import argparse
from contextlib import contextmanager
from datetime import datetime, timezone
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import shlex
import subprocess
import sys
import time
from typing import Any, Iterator

VALID_VERDICTS = frozenset({"APPROVED", "REJECTED"})


class WorkerJudgeError(Exception):
    """Základní výjimka smyčky Worker / Judge."""

    exit_code = 1
    reason_code = "FAIL_CLOSED"

    def __init__(
        self,
        message: str,
        *,
        reason_code: str | None = None,
        exit_code: int | None = None,
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.message = message
        if reason_code is not None:
            self.reason_code = reason_code
        if exit_code is not None:
            self.exit_code = exit_code
        self.details = details or {}


class SelfReviewForbiddenError(WorkerJudgeError):
    """Worker a Judge nesmí být stejný agent (exit code 4)."""

    exit_code = 4
    reason_code = "SELF_REVIEW_FORBIDDEN"


class CommitDriftError(WorkerJudgeError):
    """Commit nebo strom větve se změnil oproti manifestu/verdiktu (exit code 5)."""

    exit_code = 5
    reason_code = "COMMIT_DRIFT"


class ManifestTamperedError(WorkerJudgeError):
    """SHA-256 integrita worker manifestu nesedí (exit code 6)."""

    exit_code = 6
    reason_code = "MANIFEST_TAMPERED"


def safe_branch_name(branch: str) -> str:
    """Deterministic, filesystem-safe slug pro název větve."""
    slug = re.sub(r"[^a-zA-Z0-9._-]+", "__", branch).strip("._-") or "branch"
    digest = hashlib.sha256(branch.encode("utf-8")).hexdigest()[:8]
    return f"{slug}--{digest}"


def compute_manifest_sha256(manifest: dict[str, Any]) -> str:
    """Spočítá kanonický SHA-256 otisk manifestu bez pole `manifest_sha256`."""
    clean = {k: v for k, v in manifest.items() if k != "manifest_sha256"}
    canonical = json.dumps(clean, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _utc_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    raw = json.dumps(payload, ensure_ascii=False, indent=2) + "\n"
    fd = os.open(tmp_path, os.O_CREAT | os.O_WRONLY | os.O_TRUNC, 0o644)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(raw)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, path)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise


def _append_jsonl(path: Path, entry: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    line = json.dumps(entry, ensure_ascii=False) + "\n"
    fd = os.open(path, os.O_CREAT | os.O_WRONLY | os.O_APPEND, 0o644)
    try:
        with os.fdopen(fd, "a", encoding="utf-8") as handle:
            handle.write(line)
            handle.flush()
            os.fsync(handle.fileno())
    except Exception:
        raise


def _run_git(repo_dir: Path, args: list[str], *, check: bool = True) -> subprocess.CompletedProcess[str]:
    proc = subprocess.run(
        ["git", "-C", str(repo_dir), *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        shell=False,
    )
    if check and proc.returncode != 0:
        err = proc.stderr.strip() or proc.stdout.strip() or f"git exited with {proc.returncode}"
        raise WorkerJudgeError(f"Příkaz git {' '.join(args)} selhal: {err}")
    return proc


def resolve_git_context(path: str | Path) -> tuple[Path, Path]:
    """Vrátí `(toplevel, git_common_dir)` pro pracovní strom nebo hlavní repozitář."""
    candidate = Path(path).resolve()
    if not candidate.exists():
        raise WorkerJudgeError(f"Cesta neexistuje: {candidate}")
    top = Path(_run_git(candidate, ["rev-parse", "--show-toplevel"]).stdout.strip()).resolve()
    raw_common = Path(_run_git(candidate, ["rev-parse", "--git-common-dir"]).stdout.strip())
    common = raw_common.resolve() if raw_common.is_absolute() else (candidate / raw_common).resolve()
    return top, common


def _tail_lines(text: str, max_chars: int = 1200) -> str:
    stripped = text.strip()
    if len(stripped) <= max_chars:
        return stripped
    return stripped[-max_chars:]


def _run_gate_command(argv: list[str], *, cwd: Path) -> dict[str, Any]:
    started = time.monotonic()
    env = dict(os.environ)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    try:
        proc = subprocess.run(
            argv,
            cwd=str(cwd),
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            shell=False,
        )
        duration_ms = int((time.monotonic() - started) * 1000)
        return {
            "passed": proc.returncode == 0,
            "skipped": False,
            "returncode": proc.returncode,
            "cmd": argv,
            "stdout_tail": _tail_lines(proc.stdout),
            "stderr_tail": _tail_lines(proc.stderr),
            "duration_ms": duration_ms,
        }
    except OSError as exc:
        duration_ms = int((time.monotonic() - started) * 1000)
        return {
            "passed": False,
            "skipped": False,
            "returncode": 127,
            "cmd": argv,
            "stdout_tail": "",
            "stderr_tail": str(exc),
            "duration_ms": duration_ms,
        }


def _check_clean_tree(worktree: Path) -> dict[str, Any]:
    started = time.monotonic()
    proc = _run_git(worktree, ["status", "--porcelain"], check=False)
    dirty_lines = [line for line in proc.stdout.splitlines() if line.strip()]
    passed = proc.returncode == 0 and len(dirty_lines) == 0
    return {
        "passed": passed,
        "skipped": False,
        "returncode": 0 if passed else (proc.returncode or 1),
        "cmd": ["git", "-C", str(worktree), "status", "--porcelain"],
        "stdout_tail": "\n".join(dirty_lines[:20]),
        "stderr_tail": _tail_lines(proc.stderr),
        "duration_ms": int((time.monotonic() - started) * 1000),
    }


def _default_aigis_argv(worktree: Path) -> list[str] | None:
    local_script = worktree / "nastroje" / "aigis_ci_gate.py"
    if local_script.is_file():
        return [sys.executable, str(local_script), str(worktree)]
    repo_script = Path(__file__).resolve().parents[2] / "nastroje" / "aigis_ci_gate.py"
    if repo_script.is_file():
        return [sys.executable, str(repo_script), str(worktree)]
    return None


def _run_all_gates(
    worktree: Path,
    *,
    unit_cmd: str | None = None,
    consistency_cmd: str | None = None,
    aigis_cmd: str | None = None,
    skip_consistency: bool = False,
    skip_aigis: bool = False,
) -> dict[str, dict[str, Any]]:
    gates: dict[str, dict[str, Any]] = {}
    gates["clean_tree"] = _check_clean_tree(worktree)

    if unit_cmd:
        gates["unit_tests"] = _run_gate_command(shlex.split(unit_cmd), cwd=worktree)
    elif (worktree / "nastroje").is_dir():
        gates["unit_tests"] = _run_gate_command(
            [sys.executable, "-m", "unittest", "discover", "-s", "nastroje", "-p", "test_*.py"],
            cwd=worktree,
        )
    else:
        gates["unit_tests"] = {
            "passed": True,
            "skipped": True,
            "reason": "no nastroje directory and no --unit-cmd",
            "returncode": 0,
            "cmd": None,
            "stdout_tail": "",
            "stderr_tail": "",
            "duration_ms": 0,
        }

    consistency_script = worktree / "nastroje" / "check_consistency.py"
    if skip_consistency:
        gates["consistency"] = {
            "passed": True,
            "skipped": True,
            "reason": "--skip-consistency",
            "returncode": 0,
            "cmd": None,
            "stdout_tail": "",
            "stderr_tail": "",
            "duration_ms": 0,
        }
    elif consistency_cmd:
        gates["consistency"] = _run_gate_command(shlex.split(consistency_cmd), cwd=worktree)
    elif consistency_script.is_file():
        gates["consistency"] = _run_gate_command([sys.executable, str(consistency_script)], cwd=worktree)
    else:
        gates["consistency"] = {
            "passed": True,
            "skipped": True,
            "reason": "nastroje/check_consistency.py not present",
            "returncode": 0,
            "cmd": None,
            "stdout_tail": "",
            "stderr_tail": "",
            "duration_ms": 0,
        }

    if skip_aigis:
        gates["aigis_gate"] = {
            "passed": True,
            "skipped": True,
            "reason": "--skip-aigis",
            "returncode": 0,
            "cmd": None,
            "stdout_tail": "",
            "stderr_tail": "",
            "duration_ms": 0,
        }
    elif aigis_cmd:
        gates["aigis_gate"] = _run_gate_command(shlex.split(aigis_cmd), cwd=worktree)
    else:
        default_aigis = _default_aigis_argv(worktree)
        if default_aigis is not None:
            gates["aigis_gate"] = _run_gate_command(default_aigis, cwd=worktree)
        else:
            gates["aigis_gate"] = {
                "passed": False,
                "skipped": False,
                "returncode": 127,
                "cmd": None,
                "stdout_tail": "",
                "stderr_tail": "nastroje/aigis_ci_gate.py not found (fail-closed)",
                "duration_ms": 0,
            }

    return gates


def _read_json_dict(path: Path) -> dict[str, Any] | None:
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    return data if isinstance(data, dict) else None


class WorkerJudgeLoop:
    """Řídí fáze `worker-submit`, `judge-review` a `merge-gate`."""

    def __init__(self, git_common_dir: Path) -> None:
        self.git_common_dir = git_common_dir.resolve()
        self.state_root = self.git_common_dir / "polarita-wj"
        self.merge_lock_path = self.state_root / "_merge.lock"

    def branch_dir(self, branch: str) -> Path:
        return self.state_root / safe_branch_name(branch)

    def manifest_path(self, branch: str) -> Path:
        return self.branch_dir(branch) / "worker-manifest.json"

    def verdict_path(self, branch: str) -> Path:
        return self.branch_dir(branch) / "judge-verdict.json"

    def audit_path(self, branch: str) -> Path:
        return self.branch_dir(branch) / "merge-audit.jsonl"

    @contextmanager
    def _merge_lock(self) -> Iterator[None]:
        self.state_root.mkdir(parents=True, exist_ok=True)
        fd = os.open(self.merge_lock_path, os.O_CREAT | os.O_RDWR, 0o644)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)

    def worker_submit(
        self,
        *,
        worktree: str | Path,
        agent_id: str,
        issue_id: str,
        unit_cmd: str | None = None,
        consistency_cmd: str | None = None,
        aigis_cmd: str | None = None,
        skip_consistency: bool = False,
        skip_aigis: bool = False,
    ) -> dict[str, Any]:
        """Spustí všechny deterministické brány Workeru a zapíše `worker-manifest.json`."""
        wt_root, common_dir = resolve_git_context(worktree)
        if common_dir != self.git_common_dir:
            self.git_common_dir = common_dir
            self.state_root = common_dir / "polarita-wj"
            self.merge_lock_path = self.state_root / "_merge.lock"

        agent_clean = agent_id.strip()
        issue_clean = issue_id.strip()
        if not agent_clean:
            raise WorkerJudgeError("Parametr --agent nesmí být prázdný.")
        if not issue_clean:
            raise WorkerJudgeError("Parametr --issue nesmí být prázdný.")

        branch = _run_git(wt_root, ["rev-parse", "--abbrev-ref", "HEAD"]).stdout.strip()
        if not branch or branch == "HEAD":
            raise WorkerJudgeError("Worktree nesmí být v detached HEAD stavu.", reason_code="DETACHED_HEAD")
        commit_sha = _run_git(wt_root, ["rev-parse", "HEAD"]).stdout.strip()
        tree_sha = _run_git(wt_root, ["rev-parse", "HEAD^{tree}"]).stdout.strip()

        gates = _run_all_gates(
            wt_root,
            unit_cmd=unit_cmd,
            consistency_cmd=consistency_cmd,
            aigis_cmd=aigis_cmd,
            skip_consistency=skip_consistency,
            skip_aigis=skip_aigis,
        )
        all_passed = all(bool(gate.get("passed")) for gate in gates.values())
        failed_gates = [name for name, gate in gates.items() if not gate.get("passed")]

        manifest: dict[str, Any] = {
            "manifest_format": 1,
            "branch": branch,
            "safe_branch": safe_branch_name(branch),
            "worktree_path": str(wt_root),
            "worker_agent_id": agent_clean,
            "issue_id": issue_clean,
            "commit_sha": commit_sha,
            "tree_sha": tree_sha,
            "status": "PASSED" if all_passed else "FAILED",
            "failed_gates": failed_gates,
            "gates": gates,
            "submitted_at": _utc_iso(),
        }
        manifest["manifest_sha256"] = compute_manifest_sha256(manifest)

        m_path = self.manifest_path(branch)
        _atomic_write_json(m_path, manifest)

        result = {**manifest, "manifest_path": str(m_path)}
        if not all_passed:
            raise WorkerJudgeError(
                f"Worker brány selhaly pro větev '{branch}': {', '.join(failed_gates)}",
                reason_code="FAIL_CLOSED",
                exit_code=1,
                details=result,
            )
        return result

    def judge_review(
        self,
        *,
        worktree: str | Path,
        agent_id: str,
        verdict: str,
        notes: str,
        reverify: bool = True,
        unit_cmd: str | None = None,
        consistency_cmd: str | None = None,
        aigis_cmd: str | None = None,
        skip_consistency: bool = False,
        skip_aigis: bool = False,
    ) -> dict[str, Any]:
        """Provede nezávislou revizi Judge a zapíše `judge-verdict.json`."""
        wt_root, _ = resolve_git_context(worktree)
        judge_clean = agent_id.strip()
        if not judge_clean:
            raise WorkerJudgeError("Parametr --agent (judge) nesmí být prázdný.")
        verdict_upper = verdict.strip().upper()
        if verdict_upper not in VALID_VERDICTS:
            raise WorkerJudgeError(f"Neplatný verdikt '{verdict}', povoleno: APPROVED | REJECTED.")

        branch = _run_git(wt_root, ["rev-parse", "--abbrev-ref", "HEAD"]).stdout.strip()
        if not branch or branch == "HEAD":
            raise WorkerJudgeError("Worktree nesmí být v detached HEAD stavu.", reason_code="DETACHED_HEAD")

        m_path = self.manifest_path(branch)
        manifest = _read_json_dict(m_path)
        if manifest is None or manifest.get("status") != "PASSED":
            raise WorkerJudgeError(
                f"Chybí platný worker-manifest.json se status == 'PASSED' pro větev '{branch}'.",
                reason_code="NO_PASSED_WORKER_MANIFEST",
                exit_code=1,
            )

        expected_sha = compute_manifest_sha256(manifest)
        if manifest.get("manifest_sha256") != expected_sha:
            raise ManifestTamperedError(
                f"Detekována změna integrity worker-manifest.json pro větev '{branch}'.",
                details={"expected": expected_sha, "actual": manifest.get("manifest_sha256")},
            )

        worker_id = str(manifest.get("worker_agent_id", "")).strip()
        if not worker_id or judge_clean == worker_id:
            raise SelfReviewForbiddenError(
                f"Samorevize je zakázána: Worker '{worker_id}' a Judge '{judge_clean}' jsou totožní.",
                details={"worker_agent_id": worker_id, "judge_agent_id": judge_clean},
            )

        current_commit = _run_git(wt_root, ["rev-parse", "HEAD"]).stdout.strip()
        current_tree = _run_git(wt_root, ["rev-parse", "HEAD^{tree}"]).stdout.strip()
        if current_commit != manifest.get("commit_sha") or current_tree != manifest.get("tree_sha"):
            raise CommitDriftError(
                f"Detekován drift commitu na větvi '{branch}' od podání Workeru.",
                details={
                    "manifest_commit_sha": manifest.get("commit_sha"),
                    "current_commit_sha": current_commit,
                    "manifest_tree_sha": manifest.get("tree_sha"),
                    "current_tree_sha": current_tree,
                },
            )

        reverify_gates: dict[str, Any] = {}
        if reverify:
            prev_gates = manifest.get("gates", {})
            eff_unit_cmd = unit_cmd
            if eff_unit_cmd is None and isinstance(prev_gates.get("unit_tests"), dict):
                prev_unit = prev_gates["unit_tests"]
                if not prev_unit.get("skipped") and isinstance(prev_unit.get("cmd"), list):
                    eff_unit_cmd = shlex.join(str(part) for part in prev_unit["cmd"])

            eff_skip_consistency = skip_consistency or (
                consistency_cmd is None
                and isinstance(prev_gates.get("consistency"), dict)
                and bool(prev_gates["consistency"].get("skipped"))
            )
            eff_consistency_cmd = consistency_cmd
            if (
                eff_consistency_cmd is None
                and not eff_skip_consistency
                and isinstance(prev_gates.get("consistency"), dict)
                and isinstance(prev_gates["consistency"].get("cmd"), list)
            ):
                eff_consistency_cmd = shlex.join(str(part) for part in prev_gates["consistency"]["cmd"])

            eff_skip_aigis = skip_aigis or (
                aigis_cmd is None
                and isinstance(prev_gates.get("aigis_gate"), dict)
                and bool(prev_gates["aigis_gate"].get("skipped"))
            )
            eff_aigis_cmd = aigis_cmd
            if (
                eff_aigis_cmd is None
                and not eff_skip_aigis
                and isinstance(prev_gates.get("aigis_gate"), dict)
                and isinstance(prev_gates["aigis_gate"].get("cmd"), list)
            ):
                eff_aigis_cmd = shlex.join(str(part) for part in prev_gates["aigis_gate"]["cmd"])

            reverify_gates = _run_all_gates(
                wt_root,
                unit_cmd=eff_unit_cmd,
                consistency_cmd=eff_consistency_cmd,
                aigis_cmd=eff_aigis_cmd,
                skip_consistency=eff_skip_consistency,
                skip_aigis=eff_skip_aigis,
            )
            failed = [name for name, gate in reverify_gates.items() if not gate.get("passed")]
            if failed:
                raise WorkerJudgeError(
                    f"Judge reverify selhalo na branách: {', '.join(failed)}",
                    reason_code="REVERIFY_FAILED",
                    exit_code=1,
                    details={"failed_gates": failed, "reverify_gates": reverify_gates},
                )

        verdict_doc: dict[str, Any] = {
            "manifest_format": 1,
            "branch": branch,
            "safe_branch": safe_branch_name(branch),
            "issue_id": manifest.get("issue_id"),
            "worker_agent_id": worker_id,
            "judge_agent_id": judge_clean,
            "verdict": verdict_upper,
            "notes": notes,
            "commit_sha": current_commit,
            "tree_sha": current_tree,
            "manifest_sha256": expected_sha,
            "reverified": bool(reverify),
            "reverify_gates": reverify_gates,
            "decided_at": _utc_iso(),
        }
        v_path = self.verdict_path(branch)
        _atomic_write_json(v_path, verdict_doc)
        return {**verdict_doc, "verdict_path": str(v_path)}

    def merge_gate(
        self,
        *,
        repo: str | Path,
        branch: str,
        target: str = "main",
        worktree: str | Path | None = None,
        keep_worktree: bool = False,
    ) -> dict[str, Any]:
        """Exkluzivní fail-closed merge brána se zápisem do `merge-audit.jsonl`."""
        repo_root, common_dir = resolve_git_context(repo)
        if common_dir != self.git_common_dir:
            self.git_common_dir = common_dir
            self.state_root = common_dir / "polarita-wj"
            self.merge_lock_path = self.state_root / "_merge.lock"

        a_path = self.audit_path(branch)
        m_path = self.manifest_path(branch)
        v_path = self.verdict_path(branch)

        with self._merge_lock():
            manifest = _read_json_dict(m_path)
            verdict_doc = _read_json_dict(v_path)

            def _block(reason_code: str, message: str, *, exit_code: int = 1, extra: dict[str, Any] | None = None) -> None:
                entry = {
                    "timestamp": _utc_iso(),
                    "branch": branch,
                    "target": target,
                    "status": "BLOCKED",
                    "block_reason": reason_code,
                    "message": message,
                    "worker_agent_id": manifest.get("worker_agent_id") if manifest else None,
                    "judge_agent_id": verdict_doc.get("judge_agent_id") if verdict_doc else None,
                    "issue_id": manifest.get("issue_id") if manifest else None,
                    "commit_sha": manifest.get("commit_sha") if manifest else None,
                    "manifest_sha256": manifest.get("manifest_sha256") if manifest else None,
                    "merged_sha": None,
                }
                _append_jsonl(a_path, entry)
                details = {"status": "BLOCKED", "block_reason": reason_code, "audit_path": str(a_path)}
                if extra:
                    details.update(extra)
                raise WorkerJudgeError(message, reason_code=reason_code, exit_code=exit_code, details=details)

            if branch == target:
                _block("SAME_BRANCH_MERGE_FORBIDDEN", f"Nelze sloučit větev '{branch}' samu do sebe.")

            if manifest is None or manifest.get("status") != "PASSED":
                _block(
                    "NO_PASSED_WORKER_MANIFEST",
                    f"Chybí platný worker-manifest.json se status == 'PASSED' pro větev '{branch}'.",
                )

            recomputed_sha = compute_manifest_sha256(manifest)
            if manifest.get("manifest_sha256") != recomputed_sha:
                _block(
                    "MANIFEST_TAMPERED",
                    f"Worker manifest pro '{branch}' má neplatný SHA-256 otisk.",
                    exit_code=6,
                )

            if verdict_doc is None:
                _block("NO_JUDGE_VERDICT", f"Chybí judge-verdict.json pro větev '{branch}'.")

            verdict_value = str(verdict_doc.get("verdict", "")).upper()
            if verdict_value != "APPROVED":
                code = "JUDGE_REJECTED" if verdict_value == "REJECTED" else "JUDGE_NOT_APPROVED"
                _block(code, f"Judge neschválil větev '{branch}' (verdict={verdict_value}).")

            worker_id = str(manifest.get("worker_agent_id", "")).strip()
            judge_id = str(verdict_doc.get("judge_agent_id", "")).strip()
            if not worker_id or not judge_id or worker_id == judge_id:
                _block(
                    "SELF_REVIEW_FORBIDDEN",
                    f"Samorevize je zakázána (worker='{worker_id}', judge='{judge_id}').",
                    exit_code=4,
                )

            if verdict_doc.get("manifest_sha256") != manifest.get("manifest_sha256"):
                _block(
                    "MANIFEST_MISMATCH",
                    "Otisk manifestu v judge-verdict.json neodpovídá worker-manifest.json.",
                    exit_code=6,
                )

            branch_ref_proc = _run_git(repo_root, ["rev-parse", "--verify", f"refs/heads/{branch}"], check=False)
            if branch_ref_proc.returncode != 0:
                _block("BRANCH_NOT_FOUND", f"Lokální větev '{branch}' neexistuje.")
            actual_commit = branch_ref_proc.stdout.strip()
            actual_tree = _run_git(repo_root, ["rev-parse", f"refs/heads/{branch}^{{tree}}"]).stdout.strip()

            if (
                actual_commit != manifest.get("commit_sha")
                or actual_commit != verdict_doc.get("commit_sha")
                or actual_tree != manifest.get("tree_sha")
                or actual_tree != verdict_doc.get("tree_sha")
            ):
                _block(
                    "COMMIT_DRIFT",
                    f"Větev '{branch}' má po schválení jiný commit ({actual_commit}) než schválený ({verdict_doc.get('commit_sha')}).",
                    exit_code=5,
                    extra={
                        "actual_commit_sha": actual_commit,
                        "manifest_commit_sha": manifest.get("commit_sha"),
                        "verdict_commit_sha": verdict_doc.get("commit_sha"),
                    },
                )

            if worktree is not None:
                wt_path = Path(worktree).resolve()
                if wt_path.exists():
                    wt_clean = _check_clean_tree(wt_path)
                    if not wt_clean["passed"]:
                        _block("DIRTY_WORKTREE", f"Worktree '{wt_path}' obsahuje neuložené změny.")

            repo_clean = _check_clean_tree(repo_root)
            if not repo_clean["passed"]:
                _block("DIRTY_TARGET_REPO", f"Hlavní repozitář '{repo_root}' obsahuje neuložené změny.")

            current_repo_branch = _run_git(repo_root, ["rev-parse", "--abbrev-ref", "HEAD"]).stdout.strip()
            if current_repo_branch != target:
                co_proc = _run_git(repo_root, ["checkout", target], check=False)
                if co_proc.returncode != 0:
                    _block("TARGET_CHECKOUT_FAILED", f"Nelze přepnout na cílovou větev '{target}': {co_proc.stderr.strip()}")

            issue_id = str(manifest.get("issue_id", ""))
            merge_msg = f"Merge {branch} (Worker {worker_id} / Judge {judge_id}, {issue_id})"
            merge_proc = _run_git(repo_root, ["merge", "--no-ff", branch, "-m", merge_msg], check=False)
            if merge_proc.returncode != 0:
                _run_git(repo_root, ["merge", "--abort"], check=False)
                _block(
                    "MERGE_CONFLICT",
                    f"Sloučení '{branch}' -> '{target}' selhalo: {merge_proc.stderr.strip() or merge_proc.stdout.strip()}",
                )

            merged_sha = _run_git(repo_root, ["rev-parse", "HEAD"]).stdout.strip()

            removed_worktree = False
            if worktree is not None and not keep_worktree:
                wt_path = Path(worktree).resolve()
                if wt_path != repo_root and wt_path.exists():
                    rm_proc = _run_git(repo_root, ["worktree", "remove", "--force", str(wt_path)], check=False)
                    removed_worktree = rm_proc.returncode == 0

            audit_entry = {
                "timestamp": _utc_iso(),
                "branch": branch,
                "target": target,
                "status": "MERGED",
                "block_reason": None,
                "worker_agent_id": worker_id,
                "judge_agent_id": judge_id,
                "issue_id": issue_id,
                "commit_sha": actual_commit,
                "tree_sha": actual_tree,
                "manifest_sha256": manifest.get("manifest_sha256"),
                "merged_sha": merged_sha,
            }
            _append_jsonl(a_path, audit_entry)

            return {
                "status": "MERGED",
                "branch": branch,
                "target": target,
                "worker_agent_id": worker_id,
                "judge_agent_id": judge_id,
                "issue_id": issue_id,
                "commit_sha": actual_commit,
                "merged_sha": merged_sha,
                "manifest_sha256": manifest.get("manifest_sha256"),
                "removed_worktree": removed_worktree,
                "audit_path": str(a_path),
            }


def _emit(payload: dict[str, Any], as_json: bool) -> None:
    if as_json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        for key, value in payload.items():
            print(f"{key}: {value}")


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Dvoustupňová smyčka Worker / Judge s deterministickými branami (M-07)."
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_worker = sub.add_parser("worker-submit", help="Spustí deterministické brány Workeru a zapíše manifest.")
    p_worker.add_argument("--worktree", required=True, help="Cesta k izolovanému git worktree.")
    p_worker.add_argument("--agent", required=True, help="ID agenta Workeru (např. 3701).")
    p_worker.add_argument("--issue", required=True, help="ID úkolu / issue (např. M-07).")
    p_worker.add_argument("--unit-cmd", default=None, help="Vlastní příkaz jednotkových testů.")
    p_worker.add_argument("--consistency-cmd", default=None, help="Vlastní příkaz kontroly konzistence.")
    p_worker.add_argument("--aigis-cmd", default=None, help="Vlastní příkaz pro aigis gate.")
    p_worker.add_argument("--skip-consistency", action="store_true", help="Přeskočí check_consistency.py.")
    p_worker.add_argument("--skip-aigis", action="store_true", help="Přeskočí aigis_ci_gate.py.")
    p_worker.add_argument("--json", action="store_true", help="Výstup ve formátu JSON.")

    p_judge = sub.add_parser("judge-review", help="Nezávislá revize Judge a zápis verdiktu.")
    p_judge.add_argument("--worktree", required=True, help="Cesta k izolovanému git worktree.")
    p_judge.add_argument("--agent", required=True, help="ID agenta Judge (např. 3704).")
    p_judge.add_argument("--verdict", required=True, choices=["APPROVED", "REJECTED"], help="Verdikt Judge.")
    p_judge.add_argument("--notes", required=True, help="Poznámky k revizi.")
    p_judge.add_argument(
        "--reverify",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="Znovu ověří čistý strom a brány (výchozí zapnuto, --no-reverify vypne).",
    )
    p_judge.add_argument("--unit-cmd", default=None, help="Vlastní příkaz jednotkových testů pro reverify.")
    p_judge.add_argument("--consistency-cmd", default=None, help="Vlastní příkaz kontroly konzistence.")
    p_judge.add_argument("--aigis-cmd", default=None, help="Vlastní příkaz pro aigis gate.")
    p_judge.add_argument("--skip-consistency", action="store_true", help="Přeskočí check_consistency.py.")
    p_judge.add_argument("--skip-aigis", action="store_true", help="Přeskočí aigis_ci_gate.py.")
    p_judge.add_argument("--json", action="store_true", help="Výstup ve formátu JSON.")

    p_merge = sub.add_parser("merge-gate", help="Fail-closed merge brána po schválení Judge.")
    p_merge.add_argument("--repo", required=True, help="Cesta k hlavnímu git repozitáři.")
    p_merge.add_argument("--branch", required=True, help="Název větve ke sloučení.")
    p_merge.add_argument("--target", default="main", help="Cílová větev pro merge (výchozí main).")
    p_merge.add_argument("--worktree", default=None, help="Volitelná cesta k worktree.")
    p_merge.add_argument("--keep-worktree", action="store_true", help="Ponechá worktree po merge.")
    p_merge.add_argument("--json", action="store_true", help="Výstup ve formátu JSON.")

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    as_json = bool(getattr(args, "json", False))

    try:
        if args.command == "worker-submit":
            _, common_dir = resolve_git_context(args.worktree)
            loop = WorkerJudgeLoop(common_dir)
            result = loop.worker_submit(
                worktree=args.worktree,
                agent_id=args.agent,
                issue_id=args.issue,
                unit_cmd=args.unit_cmd,
                consistency_cmd=args.consistency_cmd,
                aigis_cmd=args.aigis_cmd,
                skip_consistency=args.skip_consistency,
                skip_aigis=args.skip_aigis,
            )
            _emit(result, as_json)
            return 0

        if args.command == "judge-review":
            _, common_dir = resolve_git_context(args.worktree)
            loop = WorkerJudgeLoop(common_dir)
            result = loop.judge_review(
                worktree=args.worktree,
                agent_id=args.agent,
                verdict=args.verdict,
                notes=args.notes,
                reverify=bool(args.reverify),
                unit_cmd=args.unit_cmd,
                consistency_cmd=args.consistency_cmd,
                aigis_cmd=args.aigis_cmd,
                skip_consistency=args.skip_consistency,
                skip_aigis=args.skip_aigis,
            )
            _emit(result, as_json)
            return 0

        if args.command == "merge-gate":
            _, common_dir = resolve_git_context(args.repo)
            loop = WorkerJudgeLoop(common_dir)
            result = loop.merge_gate(
                repo=args.repo,
                branch=args.branch,
                target=args.target,
                worktree=args.worktree,
                keep_worktree=args.keep_worktree,
            )
            _emit(result, as_json)
            return 0

        raise WorkerJudgeError(f"Neznámý příkaz: {args.command}")
    except WorkerJudgeError as exc:
        err_payload: dict[str, Any] = {
            "error": type(exc).__name__,
            "reason_code": exc.reason_code,
            "block_reason": exc.details.get("block_reason", exc.reason_code),
            "message": exc.message,
            "exit_code": exc.exit_code,
        }
        err_payload.update(exc.details)
        if as_json:
            _emit(err_payload, True)
        else:
            print(f"ERROR [{exc.reason_code}]: {exc.message}", file=sys.stderr)
        return exc.exit_code


if __name__ == "__main__":
    sys.exit(main())
