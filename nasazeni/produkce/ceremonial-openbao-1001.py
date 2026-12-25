#!/usr/bin/env python3
"""Osobní předávací ceremoniál obnovovacích klíčů OpenBao pro jednatele (STAT-1001).

Bezpečnostní pravidla:
- Běží výhradně na uzlu `ejpovice` pod `root` (interaktivní režim vyžaduje lokální `/dev/tty`).
- Při `--dry-run` provede pouze nedestruktivní kontrolu bez rotace a bez mazání.
- Dočasné obnovovací podíly i nově vygenerované klíče existují výhradně v RAM;
  nikdy se nezapisují na disk, do chatu ani do logů.
- Služební klíče v `/etc/polarita-test-obnova/` a `obnova-podily.cms` na `polarita-hq`
  jsou skartovány teprve po úspěšném ověření 3 z 5 nových klíčů v OpenBao (`verify`)
  a explicitním potvrzení jednatele na lokálním TTY.
"""

from __future__ import annotations

import argparse
import base64
from dataclasses import dataclass
import fcntl
import json
import os
from pathlib import Path
import shutil
import ssl
import subprocess
import sys
import urllib.error
import urllib.request
from typing import Any, Callable, TextIO

DEFAULT_RECOVERY_DIR = Path("/etc/polarita-test-obnova")
REMOTE_CMS_PATH = "/srv/polarita/data/bootstrap-test/openbao-test/obnova-podily.cms"
REMOTE_HELPER_PATH = "/usr/local/lib/polarita-openbao/ceremonial-openbao-1001.py"
MEMORY_URL = "http://10.239.32.30:8710/facts/upsert"
MEMORY_TOKEN_PATH = Path("/run/polarita-memory/api-token")
CONFIRM_PHRASE = "POTVRZUJI ULOZENI"
MIN_SHARES = 5
THRESHOLD = 3


class CeremonyError(RuntimeError):
    """Chyba předávacího ceremoniálu OpenBao."""


class CeremonyAborted(CeremonyError):
    """Ceremoniál byl bezpečně zrušen bez změny klíčů v OpenBao."""


@dataclass(frozen=True)
class CeremonyPaths:
    recovery_dir: Path = DEFAULT_RECOVERY_DIR
    hq_project: str = "polarita"
    hq_vm: str = "polarita-hq"
    remote_cms_path: str = REMOTE_CMS_PATH
    remote_helper_path: str = REMOTE_HELPER_PATH


def _validate_bootstrap_payload(raw_json: bytes) -> list[str]:
    try:
        payload = json.loads(raw_json.decode("utf-8"))
    except Exception as exc:
        raise CeremonyError(f"Neplatný JSON obsah bootstrap obálky: {type(exc).__name__}") from exc
    if not isinstance(payload, dict):
        raise CeremonyError("Neočekávaná struktura bootstrap obálky.")
    if payload.get("threshold") != THRESHOLD:
        raise CeremonyError(f"Neočekávaný práh obnovy v obálce: {payload.get('threshold')!r}")
    shares = payload.get("shares")
    if not isinstance(shares, list):
        raise CeremonyError("V obálce chybí seznam podílů.")
    clean = [str(s).strip() for s in shares if isinstance(s, str) and s.strip()]
    if len(clean) != MIN_SHARES or len(set(clean)) != MIN_SHARES:
        raise CeremonyError("Bootstrap obálka neobsahuje 5 unikátních obnovovacích podílů.")
    return clean


def load_bootstrap_shares_from_ram(
    paths: CeremonyPaths = CeremonyPaths(),
    *,
    runner: Callable[..., subprocess.CompletedProcess[bytes]] = subprocess.run,
) -> list[str]:
    """Načte a dešifruje 5 původních testovacích podílů výhradně do RAM."""
    crt = paths.recovery_dir / "test.crt"
    key = paths.recovery_dir / "test.key"
    if not crt.is_file() or not key.is_file():
        raise CeremonyError(
            f"Chybí dočasné obnovovací soubory {crt} nebo {key}. "
            "Pokud už ceremoniál proběhl, obnova je nyní výhradně v rukou jednatele 1001."
        )
    fetch = runner(
        [
            "incus",
            "exec",
            "-T",
            "--project",
            paths.hq_project,
            paths.hq_vm,
            "--",
            "cat",
            paths.remote_cms_path,
        ],
        capture_output=True,
        check=False,
        timeout=60,
        stdin=subprocess.DEVNULL,
    )
    if fetch.returncode != 0 or not fetch.stdout:
        err = (fetch.stderr or b"").decode("utf-8", errors="replace").strip()
        raise CeremonyError(f"Nelze načíst šifrovanou obálku {paths.remote_cms_path} z {paths.hq_vm}: {err}")

    dec = runner(
        [
            "openssl",
            "cms",
            "-decrypt",
            "-binary",
            "-inform",
            "DER",
            "-recip",
            str(crt),
            "-inkey",
            str(key),
        ],
        input=fetch.stdout,
        capture_output=True,
        check=False,
        timeout=30,
    )
    if dec.returncode != 0 or not dec.stdout:
        err = (dec.stderr or b"").decode("utf-8", errors="replace").strip()
        raise CeremonyError(f"Dešifrování obálky obnova-podily.cms selhalo: {err}")

    return _validate_bootstrap_payload(dec.stdout)


def shred_local_recovery_dir(recovery_dir: Path = DEFAULT_RECOVERY_DIR) -> list[str]:
    """Bezpečně skartuje místní bootstrap podíly po úspěšném předání jednateli."""
    if not recovery_dir.exists():
        return []
    shredded: list[str] = []
    shred_bin = shutil.which("shred")
    for entry in sorted(recovery_dir.iterdir(), key=lambda p: p.name):
        if entry.is_symlink() or entry.is_file():
            if shred_bin and not entry.is_symlink():
                subprocess.run([shred_bin, "-u", "-n", "3", str(entry)], check=True, timeout=60)
            else:
                entry.unlink()
            shredded.append(entry.name)
    recovery_dir.rmdir()
    return shredded


class _TtyIO:
    """Obousměrná textová obálka nad neseekovatelným znakovým zařízením (`/dev/tty`)."""

    def __init__(self, tty_path: str = "/dev/tty") -> None:
        r_fd: int | None = None
        w_fd: int | None = None
        self._reader: TextIO | None = None
        self._writer: TextIO | None = None
        try:
            r_fd = os.open(tty_path, os.O_RDONLY | os.O_NOCTTY)
            w_fd = os.open(tty_path, os.O_WRONLY | os.O_NOCTTY)
            self._reader = os.fdopen(r_fd, "r", encoding="utf-8", buffering=1)
            r_fd = None
            self._writer = os.fdopen(w_fd, "w", encoding="utf-8", buffering=1)
            w_fd = None
        except Exception:
            if self._reader is not None:
                self._reader.close()
            elif r_fd is not None:
                os.close(r_fd)
            if self._writer is not None:
                self._writer.close()
            elif w_fd is not None:
                os.close(w_fd)
            raise

    def readline(self) -> str:
        assert self._reader is not None
        return self._reader.readline()

    def write(self, data: str) -> int:
        assert self._writer is not None
        return self._writer.write(data)

    def flush(self) -> None:
        assert self._writer is not None
        self._writer.flush()

    def close(self) -> None:
        try:
            if self._writer is not None:
                self._writer.close()
        finally:
            if self._reader is not None:
                self._reader.close()


def require_interactive_tty(tty_path: str = "/dev/tty") -> Any:
    """Fail-closed kontrola interaktivního lokálního terminálu (nikdy pipe/redirect/agent)."""
    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        raise CeremonyError(
            "Interaktivní ceremoniál vyžaduje přímý terminál (/dev/tty), nikdy přesměrování ani agenta. "
            "Pro automatickou kontrolu bez změn použijte --dry-run."
        )
    try:
        return _TtyIO(tty_path)
    except OSError as exc:
        raise CeremonyError(f"Nelze otevřít lokální {tty_path}: {exc}") from exc


def _prompt_tty(tty: Any, prompt: str) -> str:
    tty.write(prompt)
    tty.flush()
    line = tty.readline()
    if line == "":
        raise CeremonyAborted("Vstup TTY ukončen (EOF) — rotace zrušena beze změny.")
    return line.strip()


def prompt_owner_verification(tty: Any, new_keys: list[str]) -> bool:
    """Vypíše 5 nových klíčů výhradně na `/dev/tty` a vyžádá si kontrolní potvrzení jednatele."""
    if len(new_keys) != MIN_SHARES or len(set(new_keys)) != MIN_SHARES:
        raise CeremonyError("Neplatný počet vygenerovaných klíčů obnovy.")

    tty.write("\n")
    tty.write("=" * 72 + "\n")
    tty.write("  PREDAVACI CEREMONIAL OPENBAO — NOVYCH 5 OBNOVOVACICH KLICU (3 z 5)\n")
    tty.write("=" * 72 + "\n")
    tty.write("1. Tyto klice slouzi VYHRADNE pro nouzovou obnovu trezoru OpenBao\n")
    tty.write("   (kvórum = staci libovolne 3 klice z 5).\n")
    tty.write("2. Ulozte je do osobniho Vaultwardenu a/nebo vytisknete do fyzickeho sejfu.\n")
    tty.write("3. Po potvrzeni budou stare testovaci podily z disku natrvalo skartovany.\n\n")
    for idx, key in enumerate(new_keys, 1):
        tty.write(f"   Podil {idx}/5:  {key}\n")
    tty.write("\n")
    tty.write("Pro potvrzeni opiste posledni 4 znaky Podilu 1 a Podilu 5,\n")
    tty.write(f"a pote zadejte heslo: {CONFIRM_PHRASE}\n")
    tty.write("(Pro bezpecne preruseni bez zmeny klicu zadejte ZRUSIT nebo Ctrl+C.)\n\n")
    tty.flush()

    exp1 = new_keys[0][-4:]
    exp5 = new_keys[4][-4:]
    for attempt in range(1, 4):
        try:
            ans1 = _prompt_tty(tty, f"[{attempt}/3] Posledni 4 znaky Podilu 1: ")
            if ans1.upper() == "ZRUSIT":
                return False
            ans5 = _prompt_tty(tty, f"[{attempt}/3] Posledni 4 znaky Podilu 5: ")
            if ans5.upper() == "ZRUSIT":
                return False
            phrase = _prompt_tty(tty, f"[{attempt}/3] Zadejte presne '{CONFIRM_PHRASE}': ")
            if phrase.upper() == "ZRUSIT":
                return False
        except KeyboardInterrupt:
            tty.write("\nPreruseno klavesou Ctrl+C — klice nebyly zmeneny.\n")
            tty.flush()
            return False

        if ans1 == exp1 and ans5 == exp5 and phrase == CONFIRM_PHRASE:
            return True
        tty.write("Kontrolni udaje nesouhlasi — zkuste znovu nebo zadejte ZRUSIT.\n")
        tty.flush()

    tty.write("Prekrocen pocet pokusu — rotace zrusena beze zmeny.\n")
    tty.flush()
    return False


# ---------------------------------------------------------------------------
# Část pro VM `polarita-hq` (--hq-dry-run / --hq-rotate)
# ---------------------------------------------------------------------------


def _unwrap_data(res: Any) -> dict[str, Any]:
    if not isinstance(res, dict):
        return {}
    inner = res.get("data")
    return inner if isinstance(inner, dict) else res


def _quorum_root_token(p_mod: Any, manager_token: str, shares: list[str]) -> str:
    def api(method: str, path: str, body: dict[str, Any] | None = None) -> dict[str, Any]:
        out = p_mod.request(method, "sys/generate-root-token/" + path, body, manager_token)
        return _unwrap_data(out)

    attempt = api("POST", "attempt", {})
    if attempt.get("required") != THRESHOLD or len(set(shares)) != THRESHOLD:
        try:
            api("DELETE", "attempt", None)
        except Exception:
            pass
        raise CeremonyError("Počet obnovovacích podílů nesouhlasí s prahem OpenBao (3).")
    try:
        result: dict[str, Any] = {}
        for idx, share in enumerate(shares, 1):
            result = api("POST", "update", {"nonce": attempt["nonce"], "key": share})
            if bool(result.get("complete")) != (idx == THRESHOLD):
                raise CeremonyError("OpenBao odmítlo zadané podíly obnovy při získávání root tokenu.")
        encoded = str(result["encoded_token"])
        encrypted = base64.b64decode(encoded + "=" * (-len(encoded) % 4))
        otp = attempt["otp"].encode("ascii")
        return bytes(a ^ b for a, b in zip(encrypted, otp, strict=True)).decode("utf-8")
    except Exception:
        try:
            api("DELETE", "attempt", None)
        except Exception:
            pass
        raise


def _cancel_recovery_rotation(p_mod: Any, root_tok: str) -> None:
    for path in ("sys/rotate/recovery/verify", "sys/rotate/recovery/init"):
        try:
            p_mod.request("DELETE", path, None, root_tok)
        except urllib.error.HTTPError as err:
            if err.code not in (400, 404):
                pass
        except Exception:
            pass


def _update_memory_fact_after_ceremony() -> bool:
    """Poznamená úspěšné předání bez jakýchkoli tajných hodnot do `memory` (best-effort)."""
    if not MEMORY_TOKEN_PATH.is_file():
        return False
    token = MEMORY_TOKEN_PATH.read_text(encoding="utf-8").strip()
    if not token:
        return False
    payload = {
        "actor_id": "1001",
        "actor_office": "11",
        "trust_tier": "TRUST_OWNER_VOICE",
        "office_scope": "11",
        "subject": "openbao-predavaci-ceremonial",
        "predicate": "stav_a_ukol",
        "object_value": (
            "Předávací ceremoniál OpenBao úspěšně dokončen jednatelem 1001: "
            "obnovovací klíče Shamir 3 z 5 přerotovány na osobní klíče jednatele "
            "a dočasné bootstrap podíly byly skartovány."
        ),
        "provenance_source": "ceremonial-openbao-1001",
    }
    req = urllib.request.Request(
        MEMORY_URL,
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "X-Memory-Token": token,
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return 200 <= getattr(resp, "status", 0) < 300
    except Exception:
        return False


def hq_dry_run(p_mod: Any) -> dict[str, Any]:
    """Nedestruktivní kontrola připravenosti OpenBao v2.7.3 na `polarita-hq`."""
    if (p_mod.WORK / "uzamceno").exists() or not (p_mod.VAULT / "inicializovano").exists():
        raise CeremonyError("OpenBao trezor není odemčený a inicializovaný.")
    p_mod.HTTP = p_mod.build_opener(
        p_mod.ProxyHandler({}),
        p_mod.HTTPSHandler(context=ssl.create_default_context(cafile=str(p_mod.WORK / "ca.crt"))),
    )
    status = _unwrap_data(p_mod.request("GET", "sys/seal-status"))
    if not status.get("initialized") or status.get("sealed") is not False:
        raise CeremonyError(f"Neočekávaný stav OpenBao: initialized={status.get('initialized')}, sealed={status.get('sealed')}")
    if not status.get("recovery_seal") or status.get("t") != THRESHOLD or status.get("n") != MIN_SHARES:
        raise CeremonyError("OpenBao nepoužívá očekávané recovery schéma 3 z 5.")

    # Ověřit, že endpoint rotace existuje a nevyhazuje 404/405 (unauthenticated GET -> 403).
    rotate_endpoint_ok = False
    try:
        p_mod.request("GET", "sys/rotate/recovery/init")
        rotate_endpoint_ok = True
    except urllib.error.HTTPError as err:
        if err.code == 403:
            rotate_endpoint_ok = True
        else:
            raise CeremonyError(f"OpenBao endpoint sys/rotate/recovery/init vrátil neočekávaný HTTP {err.code}") from err

    manager = p_mod.login(p_mod.recover("bao-sprava"))
    try:
        attempt = _unwrap_data(p_mod.request("POST", "sys/generate-root-token/attempt", {}, manager))
        if attempt.get("required") != THRESHOLD:
            raise CeremonyError(f"Neočekávaný požadavek kvóra root tokenu: {attempt.get('required')}")
        p_mod.request("DELETE", "sys/generate-root-token/attempt", None, manager)
    finally:
        try:
            p_mod.request("POST", "auth/token/revoke-self", {}, manager)
        except Exception:
            pass

    return {
        "event": "dry_run_ok",
        "openbao_version": status.get("version"),
        "storage_type": status.get("storage_type"),
        "seal_type": status.get("type"),
        "recovery_seal_type": status.get("recovery_seal_type"),
        "threshold": status.get("t"),
        "shares": status.get("n"),
        "rotate_endpoint_ready": rotate_endpoint_ok,
        "cms_exists": Path(REMOTE_CMS_PATH).is_file(),
    }


def hq_rotate_session(
    p_mod: Any,
    in_stream: TextIO,
    out_stream: TextIO,
    *,
    cms_path: Path = Path(REMOTE_CMS_PATH),
    shred_fn: Callable[[Path], None] | None = None,
    memory_update_fn: Callable[[], bool] = _update_memory_fact_after_ceremony,
) -> int:
    """Stavová rotace obnovovacích klíčů OpenBao na `polarita-hq` (tajemství jen v RAM)."""
    if (p_mod.WORK / "uzamceno").exists() or not (p_mod.VAULT / "inicializovano").exists():
        raise CeremonyError("OpenBao trezor není odemčený a inicializovaný.")
    first_line = in_stream.readline()
    if not first_line:
        raise CeremonyError("Chybí vstupní JSON s podíly.")
    init_req = json.loads(first_line)
    old_shares = [str(s).strip() for s in (init_req.get("shares") or []) if isinstance(s, str) and s.strip()]
    if len(old_shares) != THRESHOLD or len(set(old_shares)) != THRESHOLD:
        raise CeremonyError("Vyžadovány přesně 3 unikátní původní podíly.")

    p_mod.HTTP = p_mod.build_opener(
        p_mod.ProxyHandler({}),
        p_mod.HTTPSHandler(context=ssl.create_default_context(cafile=str(p_mod.WORK / "ca.crt"))),
    )
    manager = p_mod.login(p_mod.recover("bao-sprava"))
    root_tok: str | None = None
    committed = False
    try:
        root_tok = _quorum_root_token(p_mod, manager, old_shares)
        _cancel_recovery_rotation(p_mod, root_tok)

        rot_init = _unwrap_data(
            p_mod.request(
                "POST",
                "sys/rotate/recovery/init",
                {
                    "secret_shares": MIN_SHARES,
                    "secret_threshold": THRESHOLD,
                    "require_verification": True,
                },
                root_tok,
            )
        )
        nonce = str(rot_init.get("nonce") or "").strip()
        if not nonce:
            raise CeremonyError("OpenBao nevrátilo nonce pro rotaci recovery klíčů.")

        upd: dict[str, Any] = {}
        for idx, share in enumerate(old_shares, 1):
            upd = _unwrap_data(
                p_mod.request(
                    "POST",
                    "sys/rotate/recovery/update",
                    {"nonce": nonce, "key": share},
                    root_tok,
                )
            )
            if bool(upd.get("complete")) != (idx == THRESHOLD):
                raise CeremonyError("Neočekávaný průběh aktualizace obnovovacích klíčů v OpenBao.")

        new_keys = [str(k).strip() for k in (upd.get("keys_base64") or upd.get("keys") or []) if str(k).strip()]
        if len(new_keys) != MIN_SHARES or len(set(new_keys)) != MIN_SHARES:
            raise CeremonyError("OpenBao nevrátilo 5 nových unikátních klíčů obnovy.")

        ver_required = bool(upd.get("verification_required"))
        ver_nonce = str(upd.get("verification_nonce") or "").strip()
        if ver_required and not ver_nonce:
            raise CeremonyError("OpenBao vyžaduje ověření nových klíčů, ale nevrátilo verification_nonce.")

        out_stream.write(
            json.dumps({"event": "new_shares", "keys": new_keys, "verification_required": ver_required}) + "\n"
        )
        out_stream.flush()

        cmd_line = in_stream.readline()
        cmd = json.loads(cmd_line) if cmd_line else {"action": "abort"}
        if cmd.get("action") != "commit":
            _cancel_recovery_rotation(p_mod, root_tok)
            out_stream.write(json.dumps({"event": "aborted"}) + "\n")
            out_stream.flush()
            return 1

        if ver_required:
            ver_res: dict[str, Any] = {}
            for idx, new_key in enumerate(new_keys[:THRESHOLD], 1):
                ver_res = _unwrap_data(
                    p_mod.request(
                        "POST",
                        "sys/rotate/recovery/verify",
                        {"nonce": ver_nonce, "key": new_key},
                        root_tok,
                    )
                )
                if bool(ver_res.get("complete")) != (idx == THRESHOLD):
                    raise CeremonyError("Ověření nových recovery klíčů v OpenBao selhalo.")

        committed = True
        if cms_path.exists():
            if shred_fn is not None:
                shred_fn(cms_path)
            else:
                shred_bin = shutil.which("shred")
                if shred_bin:
                    subprocess.run([shred_bin, "-u", "-n", "3", str(cms_path)], check=True, timeout=60)
                else:
                    cms_path.unlink()

        mem_ok = memory_update_fn()
        out_stream.write(json.dumps({"event": "committed", "memory_updated": mem_ok}) + "\n")
        out_stream.flush()
        return 0
    finally:
        if root_tok:
            if not committed:
                _cancel_recovery_rotation(p_mod, root_tok)
            try:
                p_mod.request("POST", "auth/token/revoke-self", {}, root_tok)
            except Exception:
                pass
            try:
                p_mod.expect_forbidden("GET", "auth/token/lookup-self", root_tok)
            except Exception:
                pass
        try:
            p_mod.request("POST", "auth/token/revoke-self", {}, manager)
        except Exception:
            pass


def run_dry_run_ejpovice(paths: CeremonyPaths = CeremonyPaths()) -> dict[str, Any]:
    """Bezpečná automatizovaná kontrola předávacího ceremoniálu bez rotace a mazání."""
    shares = load_bootstrap_shares_from_ram(paths)
    if len(shares) != MIN_SHARES:
        raise CeremonyError("Neplatný počet bootstrap podílů.")

    proc = subprocess.run(
        [
            "incus",
            "exec",
            "-T",
            "--project",
            paths.hq_project,
            paths.hq_vm,
            "--",
            "python3",
            "-I",
            paths.remote_helper_path,
            "--hq-dry-run",
        ],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=90,
        check=False,
    )
    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout or f"rc={proc.returncode}").strip()
        raise CeremonyError(f"Kontrola OpenBao na {paths.hq_vm} selhala: {err}")

    hq_info = json.loads(proc.stdout.strip())
    hq_info["bootstrap_decrypt_ok"] = True
    hq_info["bootstrap_share_count"] = len(shares)
    return hq_info


def run_live_ceremony_ejpovice(paths: CeremonyPaths = CeremonyPaths()) -> int:
    """Interaktivní ceremoniál jednatele na `ejpovice` (klíče výhradně na `/dev/tty`)."""
    tty = require_interactive_tty()
    try:
        shares = load_bootstrap_shares_from_ram(paths)
        proc = subprocess.Popen(
            [
                "incus",
                "exec",
                "-T",
                "--project",
                paths.hq_project,
                paths.hq_vm,
                "--",
                "python3",
                "-I",
                paths.remote_helper_path,
                "--hq-rotate",
            ],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            bufsize=1,
        )
        assert proc.stdin is not None and proc.stdout is not None and proc.stderr is not None
        confirmed = False
        try:
            proc.stdin.write(json.dumps({"shares": shares[:THRESHOLD]}) + "\n")
            proc.stdin.flush()

            msg_line = proc.stdout.readline()
            if not msg_line:
                err_txt = proc.stderr.read().strip()
                raise CeremonyError(f"Pomocný proces na {paths.hq_vm} nevrátil nové klíče: {err_txt}")
            msg = json.loads(msg_line)
            if msg.get("event") != "new_shares":
                raise CeremonyError(f"Neočekávaná odpověď z {paths.hq_vm}: {msg.get('event')!r}")
            new_keys = list(msg.get("keys") or [])

            confirmed = prompt_owner_verification(tty, new_keys)
            proc.stdin.write(json.dumps({"action": "commit" if confirmed else "abort"}) + "\n")
            proc.stdin.flush()

            res_line = proc.stdout.readline()
            res = json.loads(res_line) if res_line else {}
            rc = proc.wait(timeout=60)
            if not confirmed:
                tty.write("\nCeremonial byl prerusen. Puvodni klice OpenBao i zaloha na disku zustaly nedotceny.\n")
                tty.flush()
                return 1
            if rc != 0 or res.get("event") != "committed":
                err_txt = proc.stderr.read().strip()
                raise CeremonyError(f"Dokonceni rotace na {paths.hq_vm} selhalo (rc={rc}): {err_txt}")

            shredded = shred_local_recovery_dir(paths.recovery_dir)
            tty.write("\n")
            tty.write("[OK] Nove obnovovaci klice OpenBao (3 z 5) jsou aktivni a overene.\n")
            tty.write(f"[OK] Docasne soubory na ejpovice skartovany ({len(shredded)} polozek).\n")
            tty.write("[OK] Docasna obalka obnova-podily.cms na polarita-hq skartovana.\n")
            tty.write(f"[OK] Aktualizace firemni pameti memory: {'ano' if res.get('memory_updated') else 'preskoceno'}.\n")
            tty.flush()
            return 0
        except BaseException:
            if proc.poll() is None:
                try:
                    proc.stdin.write(json.dumps({"action": "abort"}) + "\n")
                    proc.stdin.flush()
                    proc.wait(timeout=15)
                except Exception:
                    proc.kill()
            raise
    finally:
        tty.close()


def _import_hq_pristupy() -> Any:
    bin_dir = "/srv/polarita/infra/openbao-test/bin"
    if bin_dir not in sys.path:
        sys.path.insert(0, bin_dir)
    import pristupy  # type: ignore

    return pristupy


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Předávací ceremoniál obnovovacích klíčů OpenBao pro jednatele 1001.")
    parser.add_argument("--dry-run", action="store_true", help="Pouze ověření připravenosti bez rotace a bez mazání.")
    parser.add_argument("--hq-dry-run", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--hq-rotate", action="store_true", help=argparse.SUPPRESS)
    return parser


def main(argv: list[str] | None = None) -> int:
    os.umask(0o077)
    args = build_parser().parse_args(argv)
    if os.getuid() != 0:
        print("Vyžadován root (spusťte přes sudo).", file=sys.stderr)
        return 1

    host = os.uname().nodename.split(".", 1)[0]

    if args.hq_dry_run or args.hq_rotate:
        if host != "polarita-hq":
            print("Vzdálený režim --hq-* patří výhradně do VM polarita-hq.", file=sys.stderr)
            return 1
        p_mod = _import_hq_pristupy()
        with (p_mod.WORK / ".pristupy-lock").open("a", encoding="utf-8") as lock_fh:
            fcntl.flock(lock_fh, fcntl.LOCK_EX)
            if args.hq_dry_run:
                print(json.dumps(hq_dry_run(p_mod), ensure_ascii=False))
                return 0
            return hq_rotate_session(p_mod, sys.stdin, sys.stdout)

    if host != "ejpovice":
        print("Ceremoniál jednatele musí běžet z uzlu ejpovice.", file=sys.stderr)
        return 1

    if args.dry_run:
        info = run_dry_run_ejpovice()
        print("DRY_RUN_OK", json.dumps(info, ensure_ascii=False))
        return 0

    return run_live_ceremony_ejpovice()


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except CeremonyAborted as exc:
        print(f"ZRUŠENO: {exc}", file=sys.stderr)
        raise SystemExit(1)
    except CeremonyError as exc:
        print(f"CHYBA: {exc}", file=sys.stderr)
        raise SystemExit(1)
