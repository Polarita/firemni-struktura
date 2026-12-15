"""Připraví offline ověřený běh PowerShellu (pwsh) pro čistě syntaktickou AST kontrolu .ps1 v CI runneru."""
import hashlib
import os
from pathlib import Path, PurePosixPath
import shutil
import socket
import subprocess
import tarfile
from tempfile import NamedTemporaryFile, TemporaryDirectory
from urllib.request import urlopen

RUNNER = "gitea-runner-test"
CACHE = Path("/srv/polarita/infra/gitea-runner-test/podklady/pwsh")
PWSH_VERSION = "7.7.1"
PWSH_ARCHIVE = f"powershell-{PWSH_VERSION}-linux-x64.tar.gz"
PWSH_URL = f"https://github.com/PowerShell/PowerShell/releases/download/v{PWSH_VERSION}/{PWSH_ARCHIVE}"
PWSH_ARCHIVE_SHA256 = "a65a8c81e51dbc4d4f492c737b0a0c635444107748bfb470b04819932dde79eb"
PWSH_BINARY_SHA256 = "474a7114fdefc87d51418e8893a98b20387b0e84d10333cff33604c6c658a5fa"
REMOTE_ROOT = "/opt/polarita-pwsh-ci"
MANIFEST_NAME = "SHA256SUMS"


def file_sha256(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def verify_archive(archive: Path, expected_sha256: str = PWSH_ARCHIVE_SHA256) -> str:
    if not archive.is_file():
        raise FileNotFoundError("Chybí archiv PowerShellu: " + str(archive))
    actual = file_sha256(archive)
    if actual != expected_sha256:
        raise ValueError(f"Nesouhlasí SHA-256 archivu PowerShellu: {actual} != {expected_sha256}")
    return actual


def _validate_member_path(name: str) -> PurePosixPath:
    rel = PurePosixPath(name)
    if rel.is_absolute() or ".." in rel.parts:
        raise ValueError("Nebezpečná cesta v archivu PowerShellu: " + name)
    return rel


def build_runtime_manifest(root_dir: Path) -> tuple[str, str]:
    """Vytvoří deterministický SHA256SUMS manifest všech běžných běhových souborů v root_dir."""
    root = root_dir.resolve()
    entries: list[tuple[str, str]] = []
    for dirpath, dirnames, filenames in os.walk(root, topdown=True, followlinks=False):
        dirnames.sort()
        base = Path(dirpath)
        for filename in sorted(filenames):
            p = base / filename
            rel = p.relative_to(root).as_posix()
            if rel == MANIFEST_NAME or p.is_symlink():
                continue
            if p.is_file():
                entries.append((rel, file_sha256(p)))
    entries.sort(key=lambda item: item[0])
    if not entries:
        raise ValueError("Rozbalený běh PowerShellu neobsahuje žádné soubory.")
    text = "".join(f"{digest}  {rel}\n" for rel, digest in entries)
    manifest_sha = hashlib.sha256(text.encode("utf-8")).hexdigest()
    return text, manifest_sha


def verify_runtime_tree(root_dir: Path, expected_manifest_sha256: str) -> None:
    """Ověří úplnost a kontrolní součty všech běhových souborů proti manifestu SHA256SUMS."""
    manifest_path = root_dir / MANIFEST_NAME
    if manifest_path.is_symlink() or not manifest_path.is_file():
        raise ValueError("Chybí manifest běhových souborů PowerShellu (SHA256SUMS).")
    manifest_raw = manifest_path.read_text(encoding="utf-8")
    if hashlib.sha256(manifest_raw.encode("utf-8")).hexdigest() != expected_manifest_sha256:
        raise ValueError("Nesouhlasí otisk manifestu běhových souborů PowerShellu.")
    expected_entries: dict[str, str] = {}
    for line in manifest_raw.splitlines():
        parts = line.split(maxsplit=1)
        if len(parts) != 2:
            raise ValueError("Neplatný řádek v manifestu běhových souborů PowerShellu.")
        expected_entries[parts[1].strip()] = parts[0].strip()
    actual_text, actual_sha = build_runtime_manifest(root_dir)
    if actual_sha != expected_manifest_sha256 or actual_text != manifest_raw:
        raise ValueError("Běhové soubory PowerShellu na disku neodpovídají ověřenému manifestu (chybějící nebo změněná knihovna).")
    for rel, digest in expected_entries.items():
        if file_sha256(root_dir / rel) != digest:
            raise ValueError("Nesouhlasí kontrolní součet běhového souboru: " + rel)


def safe_extract_pwsh(
    archive: Path,
    dest_dir: Path,
    *,
    expected_archive_sha256: str = PWSH_ARCHIVE_SHA256,
    expected_binary_sha256: str = PWSH_BINARY_SHA256,
) -> Path:
    """Ověří SHA-256 archivu, bezpečně jej rozbalí, ověří binárku pwsh a zapíše úplný SHA256SUMS manifest."""
    verify_archive(archive, expected_archive_sha256)
    dest_root = dest_dir.resolve()
    dest_root.mkdir(parents=True, exist_ok=True)
    with tarfile.open(archive, "r:gz") as tar:
        members = tar.getmembers()
        for member in members:
            rel = _validate_member_path(member.name)
            if not (member.isreg() or member.isdir()):
                raise ValueError("Nepodporovaný typ položky (včetně symlinku/hardlinku) v archivu PowerShellu: " + member.name)
            target = (dest_root / Path(*rel.parts)).resolve() if rel.parts else dest_root
            if target != dest_root and dest_root not in target.parents:
                raise ValueError("Rozbalení mimo cílovou složku: " + member.name)
        for member in members:
            rel = _validate_member_path(member.name)
            if not rel.parts or rel.parts == (".",):
                continue
            target = dest_root / Path(*rel.parts)
            if member.isdir():
                target.mkdir(parents=True, exist_ok=True)
                if target.is_symlink() or target.resolve() != target and dest_root not in target.resolve().parents:
                    raise ValueError("Složka mimo cílovou složku: " + member.name)
            elif member.isreg():
                target.parent.mkdir(parents=True, exist_ok=True)
                parent_resolved = target.parent.resolve()
                if parent_resolved != dest_root and dest_root not in parent_resolved.parents:
                    raise ValueError("Rodičovská složka mimo cílovou složku: " + member.name)
                if target.is_symlink():
                    raise ValueError("Cíl zápisu nesmí být symlink: " + member.name)
                src = tar.extractfile(member)
                if src is None:
                    raise ValueError("Nelze přečíst položku archivu: " + member.name)
                mode = 0o755 if (member.mode & 0o111) else 0o644
                flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0)
                fd = os.open(target, flags, mode)
                with src, os.fdopen(fd, "wb") as out:
                    shutil.copyfileobj(src, out)
                target.chmod(mode)
    pwsh_bin = dest_root / "pwsh"
    if not pwsh_bin.is_file() or pwsh_bin.is_symlink():
        raise ValueError("Archiv neobsahuje běžnou binárku pwsh.")
    pwsh_bin.chmod(0o755)
    actual_bin_sha = file_sha256(pwsh_bin)
    if actual_bin_sha != expected_binary_sha256:
        raise ValueError(f"Nesouhlasí SHA-256 binárky pwsh: {actual_bin_sha} != {expected_binary_sha256}")
    manifest_text, manifest_sha = build_runtime_manifest(dest_root)
    (dest_root / MANIFEST_NAME).write_text(manifest_text, encoding="utf-8", newline="\n")
    (dest_root / MANIFEST_NAME).chmod(0o644)
    verify_runtime_tree(dest_root, manifest_sha)
    return pwsh_bin


def verify_pwsh_parser(pwsh_bin: Path, checker_script: Path) -> None:
    """Spustí pozitivní, negativní i nespouštěcí kontrolu parseru před přepnutím na novou verzi."""
    if not pwsh_bin.is_file():
        raise FileNotFoundError("Chybí binárka pwsh: " + str(pwsh_bin))
    if not checker_script.is_file():
        raise FileNotFoundError("Chybí skript kontroly PowerShellu: " + str(checker_script))
    with TemporaryDirectory(prefix="polarita-pwsh-smoke-") as tmp:
        root = Path(tmp)
        canary = root / "nesmi-vzniknout.flag"
        good = root / "ok.ps1"
        bad = root / "bad.ps1"
        good.write_text(
            f"param([string]$K = 'Polarita')\nSet-Content -LiteralPath '{canary}' -Value 'NE'\nWrite-Output $K\n",
            encoding="utf-8",
        )
        bad.write_text("function Test-Chyba {\n    if ($true) {\n        Write-Output \"neuzavreno\n}\n", encoding="utf-8")
        env = {
            "PATH": "/usr/bin:/bin",
            "HOME": str(root),
            "LANG": "C.UTF-8",
            "DOTNET_SYSTEM_GLOBALIZATION_INVARIANT": "1",
            "POWERSHELL_TELEMETRY_OPTOUT": "1",
            "DOTNET_CLI_TELEMETRY_OPTOUT": "1",
            "DOTNET_EnableWriteXorExecute": "0",
        }
        ok_res = subprocess.run(
            [str(pwsh_bin), "-NoLogo", "-NoProfile", "-NonInteractive", "-File", str(checker_script), str(good)],
            env=env,
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
        if ok_res.returncode != 0:
            raise RuntimeError(f"Pozitivní zkouška parseru pwsh selhala (rc={ok_res.returncode}): {ok_res.stderr}")
        if canary.exists():
            raise RuntimeError("Parser pwsh nepřípustně spustil testovaný skript!")
        bad_res = subprocess.run(
            [str(pwsh_bin), "-NoLogo", "-NoProfile", "-NonInteractive", "-File", str(checker_script), str(bad)],
            env=env,
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
        if bad_res.returncode == 0:
            raise RuntimeError("Negativní zkouška parseru pwsh prošla místo odmítnutí chybného skriptu!")


def download_archive(cache_dir: Path = CACHE) -> Path:
    cache_dir.mkdir(parents=True, exist_ok=True)
    archive = cache_dir / PWSH_ARCHIVE
    if archive.is_file() and file_sha256(archive) == PWSH_ARCHIVE_SHA256:
        return archive
    with NamedTemporaryFile(dir=cache_dir, delete=False) as out:
        staged = Path(out.name)
        try:
            with urlopen(PWSH_URL, timeout=120) as response:
                shutil.copyfileobj(response, out)
            out.flush()
            verify_archive(staged, PWSH_ARCHIVE_SHA256)
            staged.chmod(0o644)
            staged.replace(archive)
        finally:
            staged.unlink(missing_ok=True)
    return archive


def main() -> None:
    if os.geteuid() or socket.gethostname().split(".")[0] != "polarita-hq":
        raise SystemExit("Příprava PowerShell CI patří do firemní VM polarita-hq.")
    archive = download_archive(CACHE)
    checker_local = Path(__file__).resolve().with_name("aigis") / "kontrola-ps1.ps1"
    if not checker_local.is_file():
        raise FileNotFoundError("Chybí lokální skript kontrola-ps1.ps1: " + str(checker_local))

    inc = ["incus", "exec", "-T", RUNNER, "--"]
    remote_version_dir = f"{REMOTE_ROOT}/{PWSH_VERSION}"
    remote_bin = f"{remote_version_dir}/pwsh"
    remote_manifest = f"{remote_version_dir}/{MANIFEST_NAME}"

    with TemporaryDirectory(dir=CACHE, prefix=".pwsh-stage-") as tmp:
        stage_dir = Path(tmp) / PWSH_VERSION
        safe_extract_pwsh(archive, stage_dir)
        manifest_sha = file_sha256(stage_dir / MANIFEST_NAME)
        expected_file_count = len((stage_dir / MANIFEST_NAME).read_text(encoding="utf-8").splitlines())

        remote_ok = subprocess.run(
            inc + [
                "sh", "-ec",
                'test -f "$1" && printf "%s  %s\\n" "$2" "$1" | sha256sum --check --status - && '
                'cd "$3" && sha256sum --check --status SHA256SUMS && '
                'actual=$(find . -type f ! -name SHA256SUMS | wc -l) && test "$actual" -eq "$4"',
                "--", remote_manifest, manifest_sha, remote_version_dir, str(expected_file_count),
            ],
            capture_output=True,
            text=True,
            check=False,
        )
        if remote_ok.returncode != 0:
            payload_tar = Path(tmp) / "pwsh-verified.tar"
            with tarfile.open(payload_tar, "w") as out_tar:
                out_tar.add(stage_dir, arcname=PWSH_VERSION)
            subprocess.run(inc + ["install", "-dm0755", REMOTE_ROOT], check=True)
            with payload_tar.open("rb") as stream:
                subprocess.run(
                    inc + [
                        "sh", "-ec",
                        'stage=$(mktemp -d "$1/.next-XXXXXXXX"); trap \'rm -rf -- "$stage"\' EXIT; '
                        'tar -xf - -C "$stage"; chmod 0755 "$stage/$2/pwsh"; '
                        '(cd "$stage/$2" && sha256sum --check --status SHA256SUMS); '
                        'rm -rf -- "$1/$2.old"; '
                        'if [ -d "$1/$2" ]; then mv -T "$1/$2" "$1/$2.old"; fi; '
                        'mv -T "$stage/$2" "$1/$2"; rm -rf -- "$1/$2.old"',
                        "--", REMOTE_ROOT, PWSH_VERSION,
                    ],
                    stdin=stream,
                    check=True,
                )

    # Před přepnutím symlinku ověř plný manifest i skutečné spuštění AST parseru (pozitivní + negativní) jako pol-ci.
    subprocess.run(
        inc + [
            "sh", "-ec",
            'printf "%s  %s\\n" "$1" "$2" | sha256sum --check --status -; '
            'cd "$3" && sha256sum --check --status SHA256SUMS',
            "--", PWSH_BINARY_SHA256, remote_bin, remote_version_dir,
        ],
        check=True,
    )
    checker_bytes = checker_local.read_bytes()
    subprocess.run(
        inc + [
            "runuser", "-u", "pol-ci", "--", "sh", "-ec",
            'd=$(mktemp -d); trap \'rm -rf -- "$d"\' EXIT; '
            'cat >"$d/kontrola-ps1.ps1"; '
            'printf "param([string]\\$A = \'ok\')\\nWrite-Output \\$A\\n" >"$d/ok.ps1"; '
            'printf "function Bad {\\n  Write-Output \\"neuzavreno\\n}\\n" >"$d/bad.ps1"; '
            'env -i PATH=/usr/bin:/bin HOME="$d" LANG=C.UTF-8 '
            'DOTNET_SYSTEM_GLOBALIZATION_INVARIANT=1 POWERSHELL_TELEMETRY_OPTOUT=1 '
            'DOTNET_CLI_TELEMETRY_OPTOUT=1 DOTNET_EnableWriteXorExecute=0 '
            '"$1" -NoLogo -NoProfile -NonInteractive -File "$d/kontrola-ps1.ps1" "$d/ok.ps1"; '
            'if env -i PATH=/usr/bin:/bin HOME="$d" LANG=C.UTF-8 '
            'DOTNET_SYSTEM_GLOBALIZATION_INVARIANT=1 POWERSHELL_TELEMETRY_OPTOUT=1 '
            'DOTNET_CLI_TELEMETRY_OPTOUT=1 DOTNET_EnableWriteXorExecute=0 '
            '"$1" -NoLogo -NoProfile -NonInteractive -File "$d/kontrola-ps1.ps1" "$d/bad.ps1" >/dev/null 2>&1; '
            'then exit 1; fi',
            "--", remote_bin,
        ],
        input=checker_bytes,
        check=True,
    )
    subprocess.run(
        inc + [
            "sh", "-ec",
            'ln -sfn "$1" "$2/.pwsh-next"; mv -Tf "$2/.pwsh-next" "$2/pwsh"; '
            'runuser -u pol-ci -- test -x "$2/pwsh"',
            "--", remote_bin, REMOTE_ROOT,
        ],
        check=True,
    )
    print(f"Runner má offline ověřený PowerShell {PWSH_VERSION} ({REMOTE_ROOT}/pwsh) s plným manifestem a testem parseru.")


if __name__ == "__main__":
    main()
