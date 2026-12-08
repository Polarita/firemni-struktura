#!/usr/bin/env python3
"""Správce izolovaných paralelních vývojových pruhů (`git worktree`) s atomickými zámky.

Krok M-07 Master plánu Polarita s.r.o. (vzor `master-harness`).
Čistý Python 3.10+ stdlib, bez externích závislostí.

Zajišťuje, aby více `ai` agentů pracujících současně nikdy nemohlo sdílet ani
přepsat stejnou pracovní větev. Každá stavová operace probíhá pod exkluzivním
`fcntl.flock(LOCK_EX)` nad globálním koordinátorem `_coordinator.lock` a vytváří
per-branch lease soubor atomicky pomocí `O_CREAT | O_EXCL | O_WRONLY`.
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
import shutil
import socket
import subprocess
import sys
import time
from typing import Any, Iterator

BRANCH_NAME_RE = re.compile(r"^[a-zA-Z0-9._/-]+$")
FORBIDDEN_BRANCHES = frozenset({"main", "master"})
DEFAULT_TTL_SECONDS = 14400


class WorktreeHarnessError(Exception):
    """Základní výjimka správce izolovaných worktree."""

    exit_code = 1

    def __init__(self, message: str, *, details: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.message = message
        self.details = details or {}


class WorktreeLockConflict(WorktreeHarnessError):
    """Větev je již zamčena aktivním lease (exit code 2)."""

    exit_code = 2

    def __init__(self, message: str, *, holder: dict[str, Any] | None = None) -> None:
        super().__init__(message, details={"holder": holder} if holder is not None else {})
        self.holder = holder or {}


class WorktreePermissionError(WorktreeHarnessError):
    """Jiný agent se pokusil uvolnit cizí zámek bez `--force` (exit code 3)."""

    exit_code = 3

    def __init__(self, message: str, *, holder: dict[str, Any] | None = None) -> None:
        super().__init__(message, details={"holder": holder} if holder is not None else {})
        self.holder = holder or {}


class WorktreeValidationError(WorktreeHarnessError):
    """Neplatný název větve nebo parametr operace."""

    exit_code = 1


def validate_branch_name(branch: str) -> str:
    """Ověří bezpečný název pracovní větve a odmítne `main`/`master` i `..`."""
    if not isinstance(branch, str) or not branch:
        raise WorktreeValidationError("Název větve nesmí být prázdný.")
    if branch in FORBIDDEN_BRANCHES:
        raise WorktreeValidationError(f"Větev '{branch}' je chráněná a nelze ji zamknout jako pracovní větev.")
    if ".." in branch or "//" in branch:
        raise WorktreeValidationError(f"Název větve '{branch}' obsahuje nepovolenou sekvenci ('..' nebo '//').")
    if branch.startswith("/") or branch.endswith("/") or branch.startswith(".") or branch.startswith("-"):
        raise WorktreeValidationError(f"Název větve '{branch}' má neplatný okrajový znak.")
    if branch.endswith(".lock") or branch.endswith("."):
        raise WorktreeValidationError(f"Název větve '{branch}' nesmí končit '.lock' ani '.'.")
    if not BRANCH_NAME_RE.fullmatch(branch):
        raise WorktreeValidationError(
            f"Název větve '{branch}' neodpovídá bezpečnému vzoru ^[a-zA-Z0-9._/-]+$."
        )
    return branch


def safe_branch_name(branch: str) -> str:
    """Deterministic, filesystem-safe, collision-free slug pro větev."""
    validate_branch_name(branch)
    slug = re.sub(r"[^a-zA-Z0-9._-]+", "__", branch).strip("._-") or "branch"
    digest = hashlib.sha256(branch.encode("utf-8")).hexdigest()[:8]
    return f"{slug}--{digest}"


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
        raise WorktreeHarnessError(f"Příkaz git {' '.join(args)} selhal: {err}")
    return proc


def resolve_git_dirs(repo_path: str | Path) -> tuple[Path, Path]:
    """Vrátí `(repo_root, git_common_dir)` pro zadaný git repozitář nebo worktree."""
    candidate = Path(repo_path).resolve()
    if not candidate.exists():
        raise WorktreeValidationError(f"Cesta repozitáře neexistuje: {candidate}")
    top_proc = _run_git(candidate, ["rev-parse", "--show-toplevel"])
    common_proc = _run_git(candidate, ["rev-parse", "--git-common-dir"])
    repo_root = Path(top_proc.stdout.strip()).resolve()
    raw_common = Path(common_proc.stdout.strip())
    git_common_dir = raw_common.resolve() if raw_common.is_absolute() else (candidate / raw_common).resolve()
    return repo_root, git_common_dir


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def _parse_iso_epoch(value: Any) -> float | None:
    if isinstance(value, (int, float)):
        return float(value)
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp()


def _lease_staleness(lease: dict[str, Any], *, now: float | None = None) -> tuple[bool, list[str]]:
    current_time = time.time() if now is None else now
    reasons: list[str] = []
    acquired_epoch = _parse_iso_epoch(lease.get("acquired_at_epoch"))
    if acquired_epoch is None:
        acquired_epoch = _parse_iso_epoch(lease.get("acquired_at"))
    ttl_raw = lease.get("ttl_seconds", DEFAULT_TTL_SECONDS)
    try:
        ttl = int(ttl_raw)
    except (TypeError, ValueError):
        ttl = DEFAULT_TTL_SECONDS

    if acquired_epoch is None or ttl <= 0 or current_time > (acquired_epoch + ttl):
        reasons.append("expired_ttl")

    wt_path_raw = lease.get("worktree_path")
    if not isinstance(wt_path_raw, str) or not Path(wt_path_raw).exists():
        reasons.append("missing_worktree")

    lease_host = lease.get("hostname")
    lease_pid = lease.get("pid")
    if lease_host == socket.gethostname() and isinstance(lease_pid, int):
        if not _pid_alive(lease_pid):
            reasons.append("dead_pid")

    return (len(reasons) > 0), reasons


def _parse_git_worktree_porcelain(repo_root: Path) -> list[dict[str, Any]]:
    proc = _run_git(repo_root, ["worktree", "list", "--porcelain"])
    entries: list[dict[str, Any]] = []
    current: dict[str, Any] = {}
    for line in proc.stdout.splitlines():
        if not line.strip():
            if current:
                entries.append(current)
                current = {}
            continue
        key, _, value = line.partition(" ")
        if key == "worktree":
            current["worktree"] = str(Path(value).resolve())
        elif key == "HEAD":
            current["head"] = value.strip()
        elif key == "branch":
            ref = value.strip()
            current["branch_ref"] = ref
            if ref.startswith("refs/heads/"):
                current["branch"] = ref[len("refs/heads/"):]
        elif key in ("bare", "detached", "locked", "prunable"):
            current[key] = True if not value else value.strip()
    if current:
        entries.append(current)
    return entries


class WorktreeHarness:
    """Správce izolovaných paralelních vývojových pruhů (`git worktree`)."""

    def __init__(
        self,
        repo_path: str | Path = ".",
        worktree_root: str | Path | None = None,
    ) -> None:
        self.repo_root, self.git_common_dir = resolve_git_dirs(repo_path)
        env_root = os.environ.get("POLARITA_WORKTREE_ROOT")
        if worktree_root is not None:
            self.worktree_root = Path(worktree_root).resolve()
        elif env_root:
            self.worktree_root = Path(env_root).resolve()
        else:
            self.worktree_root = (self.git_common_dir / "polarita-worktrees").resolve()
        self.locks_dir = self.worktree_root / ".locks"
        self.coordinator_lock_path = self.locks_dir / "_coordinator.lock"

    def _ensure_dirs(self) -> None:
        self.worktree_root.mkdir(parents=True, exist_ok=True)
        self.locks_dir.mkdir(parents=True, exist_ok=True)

    @contextmanager
    def _coordinator_lock(self) -> Iterator[None]:
        self._ensure_dirs()
        fd = os.open(self.coordinator_lock_path, os.O_CREAT | os.O_RDWR, 0o644)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)

    def _lease_paths(self, branch: str) -> tuple[str, Path, Path]:
        safe = safe_branch_name(branch)
        return (
            safe,
            self.locks_dir / f"{safe}.lock",
            self.locks_dir / f"{safe}.lease.json",
        )

    def _read_lease(self, lease_path: Path) -> dict[str, Any]:
        try:
            raw = lease_path.read_text(encoding="utf-8")
            data = json.loads(raw)
        except (OSError, json.JSONDecodeError) as exc:
            raise WorktreeHarnessError(f"Poškozený lease soubor {lease_path}: {exc}") from exc
        if not isinstance(data, dict):
            raise WorktreeHarnessError(f"Neplatný formát lease v {lease_path}.")
        return data

    def acquire(
        self,
        *,
        agent_id: str,
        issue_id: str,
        branch: str,
        base_ref: str = "main",
        ttl_seconds: int = DEFAULT_TTL_SECONDS,
        reenter: bool = False,
        pid: int | None = None,
    ) -> dict[str, Any]:
        """Atomicky zamkne větev a vytvoří izolovaný `git worktree`."""
        validate_branch_name(branch)
        agent_clean = agent_id.strip()
        issue_clean = issue_id.strip()
        if not agent_clean:
            raise WorktreeValidationError("Parametr --agent nesmí být prázdný.")
        if not issue_clean:
            raise WorktreeValidationError("Parametr --issue nesmí být prázdný.")
        if ttl_seconds <= 0:
            raise WorktreeValidationError("Parametr --ttl musí být kladné celé číslo.")

        with self._coordinator_lock():
            safe, lock_path, lease_path = self._lease_paths(branch)
            worktree_path = (self.worktree_root / safe).resolve()

            if lease_path.exists():
                existing = self._read_lease(lease_path)
                if reenter and existing.get("agent_id") == agent_clean:
                    existing_wt = Path(existing.get("worktree_path", ""))
                    if existing_wt.exists():
                        return {**existing, "reentered": True}
                raise WorktreeLockConflict(
                    f"Větev '{branch}' je již zamčena agentem '{existing.get('agent_id')}' "
                    f"(issue={existing.get('issue_id')}, pid={existing.get('pid')}, "
                    f"worktree={existing.get('worktree_path')}).",
                    holder=existing,
                )

            git_worktrees = _parse_git_worktree_porcelain(self.repo_root)
            for entry in git_worktrees:
                if entry.get("branch") == branch:
                    raise WorktreeLockConflict(
                        f"Větev '{branch}' je již checkoutnutá v git worktree '{entry.get('worktree')}'.",
                        holder={"branch": branch, "worktree_path": entry.get("worktree")},
                    )

            if worktree_path.exists():
                raise WorktreeLockConflict(
                    f"Cílový adresář worktree už existuje bez platného lease: {worktree_path}",
                    holder={"branch": branch, "worktree_path": str(worktree_path)},
                )

            now_epoch = time.time()
            lease_data: dict[str, Any] = {
                "branch": branch,
                "safe_branch": safe,
                "agent_id": agent_clean,
                "issue_id": issue_clean,
                "worktree_path": str(worktree_path),
                "base_ref": base_ref,
                "pid": int(pid if pid is not None else os.getpid()),
                "hostname": socket.gethostname(),
                "acquired_at": datetime.fromtimestamp(now_epoch, tz=timezone.utc).isoformat(),
                "acquired_at_epoch": now_epoch,
                "ttl_seconds": int(ttl_seconds),
            }

            lock_fd = os.open(lock_path, os.O_CREAT | os.O_WRONLY, 0o644)
            os.close(lock_fd)

            try:
                lease_fd = os.open(lease_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
            except FileExistsError as exc:
                existing = self._read_lease(lease_path)
                raise WorktreeLockConflict(
                    f"Souběžný konflikt zámku pro větev '{branch}' (držitel: {existing.get('agent_id')}).",
                    holder=existing,
                ) from exc

            try:
                payload = json.dumps(lease_data, ensure_ascii=False, indent=2) + "\n"
                with os.fdopen(lease_fd, "w", encoding="utf-8") as handle:
                    handle.write(payload)
                    handle.flush()
                    os.fsync(handle.fileno())
            except Exception:
                lease_path.unlink(missing_ok=True)
                lock_path.unlink(missing_ok=True)
                raise

            try:
                branch_exists = (
                    _run_git(
                        self.repo_root,
                        ["show-ref", "--verify", "--quiet", f"refs/heads/{branch}"],
                        check=False,
                    ).returncode
                    == 0
                )
                if branch_exists:
                    _run_git(self.repo_root, ["worktree", "add", str(worktree_path), branch])
                else:
                    _run_git(self.repo_root, ["worktree", "add", "-b", branch, str(worktree_path), base_ref])
            except Exception:
                lease_path.unlink(missing_ok=True)
                lock_path.unlink(missing_ok=True)
                if worktree_path.exists():
                    shutil.rmtree(worktree_path, ignore_errors=True)
                _run_git(self.repo_root, ["worktree", "prune"], check=False)
                raise

            return {**lease_data, "reentered": False}

    def release(
        self,
        *,
        agent_id: str,
        branch: str,
        delete_branch: bool = False,
        force: bool = False,
    ) -> dict[str, Any]:
        """Ověří vlastníka zámku, odstraní izolovaný worktree a uvolní lease."""
        validate_branch_name(branch)
        agent_clean = agent_id.strip()
        if not agent_clean and not force:
            raise WorktreeValidationError("Parametr --agent nesmí být prázdný.")

        with self._coordinator_lock():
            safe, lock_path, lease_path = self._lease_paths(branch)
            worktree_path = (self.worktree_root / safe).resolve()
            lease: dict[str, Any] | None = None

            if lease_path.exists():
                lease = self._read_lease(lease_path)
                owner = str(lease.get("agent_id", ""))
                if owner != agent_clean and not force:
                    raise WorktreePermissionError(
                        f"Zámek větve '{branch}' drží agent '{owner}'; agent '{agent_clean}' "
                        "jej nemůže uvolnit bez --force.",
                        holder=lease,
                    )
                if lease.get("worktree_path"):
                    worktree_path = Path(str(lease["worktree_path"])).resolve()
            elif not force:
                raise WorktreeHarnessError(f"Pro větev '{branch}' neexistuje aktivní zámek.")

            removed_worktree = False
            git_worktrees = _parse_git_worktree_porcelain(self.repo_root)
            registered = any(entry.get("worktree") == str(worktree_path) for entry in git_worktrees)
            if registered or worktree_path.exists():
                if registered:
                    _run_git(self.repo_root, ["worktree", "remove", "--force", str(worktree_path)], check=False)
                if worktree_path.exists():
                    shutil.rmtree(worktree_path, ignore_errors=True)
                _run_git(self.repo_root, ["worktree", "prune"], check=False)
                removed_worktree = True

            deleted_branch = False
            if delete_branch:
                exists_proc = _run_git(
                    self.repo_root,
                    ["show-ref", "--verify", "--quiet", f"refs/heads/{branch}"],
                    check=False,
                )
                if exists_proc.returncode == 0:
                    _run_git(self.repo_root, ["branch", "-D", branch])
                    deleted_branch = True

            lease_path.unlink(missing_ok=True)
            lock_path.unlink(missing_ok=True)

            return {
                "status": "released",
                "branch": branch,
                "safe_branch": safe,
                "released_by": agent_clean,
                "forced": force,
                "had_lease": lease is not None,
                "removed_worktree": removed_worktree,
                "deleted_branch": deleted_branch,
                "worktree_path": str(worktree_path),
            }

    def list_leases(self) -> dict[str, Any]:
        """Vrátí seznam všech aktivních/evidovaných lease zámků a git worktree."""
        with self._coordinator_lock():
            leases: list[dict[str, Any]] = []
            now = time.time()
            for lease_file in sorted(self.locks_dir.glob("*.lease.json")):
                data = self._read_lease(lease_file)
                stale, reasons = _lease_staleness(data, now=now)
                data["stale"] = stale
                data["stale_reasons"] = reasons
                leases.append(data)
            git_worktrees = _parse_git_worktree_porcelain(self.repo_root)
            return {
                "repo_root": str(self.repo_root),
                "git_common_dir": str(self.git_common_dir),
                "worktree_root": str(self.worktree_root),
                "leases": leases,
                "git_worktrees": git_worktrees,
            }

    def status(self, *, branch: str) -> dict[str, Any]:
        """Vrátí podrobný stav zámku a worktree pro konkrétní větev."""
        validate_branch_name(branch)
        with self._coordinator_lock():
            safe, lock_path, lease_path = self._lease_paths(branch)
            git_worktrees = _parse_git_worktree_porcelain(self.repo_root)
            matched_wt = next((entry for entry in git_worktrees if entry.get("branch") == branch), None)

            if not lease_path.exists():
                return {
                    "branch": branch,
                    "safe_branch": safe,
                    "locked": False,
                    "lease": None,
                    "stale": False,
                    "stale_reasons": [],
                    "git_worktree": matched_wt,
                    "lock_file_exists": lock_path.exists(),
                }

            lease = self._read_lease(lease_path)
            stale, reasons = _lease_staleness(lease)
            return {
                "branch": branch,
                "safe_branch": safe,
                "locked": True,
                "lease": lease,
                "stale": stale,
                "stale_reasons": reasons,
                "git_worktree": matched_wt,
                "lock_file_exists": lock_path.exists(),
            }

    def prune(self, *, stale: bool = False) -> dict[str, Any]:
        """Vyčistí osiřelé git worktree záznamy a při `--stale` i expirované / mrtvé PID zámky."""
        with self._coordinator_lock():
            pruned_leases: list[dict[str, Any]] = []
            kept_leases: list[str] = []
            now = time.time()

            if stale:
                for lease_file in sorted(self.locks_dir.glob("*.lease.json")):
                    lease = self._read_lease(lease_file)
                    is_stale, reasons = _lease_staleness(lease, now=now)
                    branch = str(lease.get("branch", ""))
                    if not is_stale:
                        kept_leases.append(branch)
                        continue

                    wt_raw = lease.get("worktree_path")
                    if isinstance(wt_raw, str) and wt_raw:
                        wt_path = Path(wt_raw)
                        _run_git(self.repo_root, ["worktree", "remove", "--force", str(wt_path)], check=False)
                        if wt_path.exists():
                            shutil.rmtree(wt_path, ignore_errors=True)

                    safe = str(lease.get("safe_branch") or lease_file.name.removesuffix(".lease.json"))
                    (self.locks_dir / f"{safe}.lock").unlink(missing_ok=True)
                    lease_file.unlink(missing_ok=True)
                    pruned_leases.append({
                        "branch": branch,
                        "agent_id": lease.get("agent_id"),
                        "reasons": reasons,
                    })

            prune_proc = _run_git(self.repo_root, ["worktree", "prune"])
            return {
                "status": "pruned",
                "stale_mode": stale,
                "pruned_leases": pruned_leases,
                "kept_leases": kept_leases,
                "git_worktree_prune_rc": prune_proc.returncode,
            }


def _emit(payload: dict[str, Any], as_json: bool, *, stream: Any = None) -> None:
    target = sys.stdout if stream is None else stream
    if as_json:
        print(json.dumps(payload, ensure_ascii=False, indent=2), file=target)
    else:
        for key, value in payload.items():
            print(f"{key}: {value}", file=target)


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Správce izolovaných paralelních git worktree pruhů s atomickými zámky (M-07)."
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_acq = sub.add_parser("acquire", help="Zamkne větev a vytvoří izolovaný git worktree.")
    p_acq.add_argument("--repo", default=".", help="Cesta ke git repozitáři (výchozí .).")
    p_acq.add_argument("--agent", required=True, help="Identifikátor agenta (např. 3701).")
    p_acq.add_argument("--issue", required=True, help="Identifikátor úkolu / issue (např. M-07).")
    p_acq.add_argument("--branch", required=True, help="Název izolované pracovní větve.")
    p_acq.add_argument("--base", default="main", help="Výchozí reference pro novou větev (výchozí main).")
    p_acq.add_argument("--worktree-root", default=None, help="Kořenový adresář pro worktree a zámky.")
    p_acq.add_argument("--ttl", type=int, default=DEFAULT_TTL_SECONDS, help="Platnost zámku v sekundách.")
    p_acq.add_argument("--reenter", action="store_true", help="Povolí znovuvstup stejného agenta.")
    p_acq.add_argument("--pid", type=int, default=None, help="Volitelný PID držitele zámku.")
    p_acq.add_argument("--json", action="store_true", help="Výstup ve formátu JSON.")

    p_rel = sub.add_parser("release", help="Odstraní worktree a uvolní zámek větve.")
    p_rel.add_argument("--repo", default=".", help="Cesta ke git repozitáři (výchozí .).")
    p_rel.add_argument("--agent", required=True, help="Identifikátor agenta.")
    p_rel.add_argument("--branch", required=True, help="Název pracovní větve.")
    p_rel.add_argument("--delete-branch", action="store_true", help="Smaže i lokální git větev.")
    p_rel.add_argument("--force", action="store_true", help="Vynutí uvolnění i cizího zámku.")
    p_rel.add_argument("--worktree-root", default=None, help="Kořenový adresář pro worktree a zámky.")
    p_rel.add_argument("--json", action="store_true", help="Výstup ve formátu JSON.")

    p_list = sub.add_parser("list", help="Vypíše aktivní zámky a git worktree.")
    p_list.add_argument("--repo", default=".", help="Cesta ke git repozitáři (výchozí .).")
    p_list.add_argument("--worktree-root", default=None, help="Kořenový adresář pro worktree a zámky.")
    p_list.add_argument("--json", action="store_true", help="Výstup ve formátu JSON.")

    p_stat = sub.add_parser("status", help="Vrátí stav zámku a worktree pro větev.")
    p_stat.add_argument("--repo", default=".", help="Cesta ke git repozitáři (výchozí .).")
    p_stat.add_argument("--branch", required=True, help="Název pracovní větve.")
    p_stat.add_argument("--worktree-root", default=None, help="Kořenový adresář pro worktree a zámky.")
    p_stat.add_argument("--json", action="store_true", help="Výstup ve formátu JSON.")

    p_prune = sub.add_parser("prune", help="Vyčistí rozbité worktree a volitelně expirované zámky.")
    p_prune.add_argument("--repo", default=".", help="Cesta ke git repozitáři (výchozí .).")
    p_prune.add_argument("--stale", action="store_true", help="Smaže expirované nebo mrtvé PID zámky.")
    p_prune.add_argument("--worktree-root", default=None, help="Kořenový adresář pro worktree a zámky.")
    p_prune.add_argument("--json", action="store_true", help="Výstup ve formátu JSON.")

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    as_json = bool(getattr(args, "json", False))

    try:
        harness = WorktreeHarness(repo_path=args.repo, worktree_root=args.worktree_root)
        if args.command == "acquire":
            effective_pid = args.pid if args.pid is not None else os.getppid()
            result = harness.acquire(
                agent_id=args.agent,
                issue_id=args.issue,
                branch=args.branch,
                base_ref=args.base,
                ttl_seconds=args.ttl,
                reenter=args.reenter,
                pid=effective_pid,
            )
            _emit(result, as_json)
            return 0
        if args.command == "release":
            result = harness.release(
                agent_id=args.agent,
                branch=args.branch,
                delete_branch=args.delete_branch,
                force=args.force,
            )
            _emit(result, as_json)
            return 0
        if args.command == "list":
            result = harness.list_leases()
            _emit(result, as_json)
            return 0
        if args.command == "status":
            result = harness.status(branch=args.branch)
            _emit(result, as_json)
            return 0
        if args.command == "prune":
            result = harness.prune(stale=args.stale)
            _emit(result, as_json)
            return 0
        raise WorktreeValidationError(f"Neznámý příkaz: {args.command}")
    except WorktreeHarnessError as exc:
        err_payload: dict[str, Any] = {
            "error": type(exc).__name__,
            "message": exc.message,
            "exit_code": exc.exit_code,
        }
        err_payload.update(exc.details)
        if as_json:
            _emit(err_payload, True, stream=sys.stdout)
        else:
            print(f"ERROR [{type(exc).__name__}]: {exc.message}", file=sys.stderr)
        return exc.exit_code


if __name__ == "__main__":
    sys.exit(main())
