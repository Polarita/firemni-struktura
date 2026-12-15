"""Sestaví a zveřejní ověřený archiv vydání z GitHub Actions s přísnou vazbou na SHA, tag, run a SHA256SUMS."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
from tempfile import TemporaryDirectory
import time

PROVENANCE_SCHEMA = "polarita-release-bundle-v1"
RELEASE_PROVENANCE_SCHEMA = "polarita-release-provenance-v1"
PROVENANCE_MARKER_START = "<!-- polarita-release-provenance-v1"
PROVENANCE_MARKER_END = "-->"
DOKUMENTY = frozenset({
    "00-KOMPLETNI-NAVRH-FIRMY-POLARITA-2026.pdf",
    "01-ORGANIZACNI-MAPA-A3-2026.pdf",
    "04-KOMPLETNI-SOFTWAROVA-ARCHITEKTURA-POLARITA-2026.pdf",
    "05-SOFTWAROVA-MAPA-A3-2026.pdf",
})
TAG_RE = re.compile(r"^Polarita-(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)$", re.ASCII)
REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$", re.ASCII)
SHA40_RE = re.compile(r"^[0-9a-f]{40}$", re.ASCII)
SHA64_RE = re.compile(r"^[0-9a-f]{64}$", re.ASCII)
DIGEST_RE = re.compile(r"^sha256:[0-9a-f]{64}$", re.ASCII)
RUN_ID_RE = re.compile(r"^[1-9][0-9]*$", re.ASCII)
ASSET_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*$", re.ASCII)


def gh(*args):
    return subprocess.check_output(["gh", *args], text=True, timeout=180)


def _file_sha256(path: Path) -> str:
    with path.open("rb") as handle:
        return hashlib.file_digest(handle, "sha256").hexdigest()


def ocekavane_nazvy_priloh(repo_root: Path) -> set[str]:
    """Stejný autoritativní zdroj sady příloh jako nasazeni/test/vydani.py:popis_revize."""
    data_dir = repo_root / "balicky/S1-generator-cistopisu/data"
    if not data_dir.is_dir():
        raise ValueError(f"Chybí zdrojový adresář dat čistopisů S1: {data_dir}.")
    forms = {
        p.with_suffix(".pdf").name
        for p in sorted(data_dir.iterdir(), key=lambda item: item.name)
        if p.is_file() and not p.is_symlink() and p.suffix == ".json"
    }
    if not forms:
        raise ValueError("Sada příloh neodpovídá dokumentům, čistopisům a konfigurátoru dané revize.")
    return set(DOKUMENTY) | forms | {"konfigurator.html", "manifesty-S1.zip", "SHA256SUMS"}


def _parse_sha256sums(path: Path) -> dict[str, str]:
    if path.is_symlink() or not path.is_file():
        raise ValueError("Chybí nebo je neplatný soubor SHA256SUMS.")
    entries: dict[str, str] = {}
    raw_lines = path.read_text(encoding="utf-8").splitlines()
    if not raw_lines:
        raise ValueError("Soubor SHA256SUMS je prázdný.")
    for line in raw_lines:
        parts = line.split(maxsplit=1)
        if len(parts) != 2:
            raise ValueError("Neplatný řádek v SHA256SUMS.")
        digest, name = parts[0], parts[1].strip()
        if not SHA64_RE.fullmatch(digest) or not ASSET_NAME_RE.fullmatch(name):
            raise ValueError(f"Neplatný záznam v SHA256SUMS: {name!r}.")
        if name == "SHA256SUMS" or name in entries:
            raise ValueError(f"Duplicitní nebo neplatná položka v SHA256SUMS: {name!r}.")
        entries[name] = digest
    return entries


def spocitej_prilohy(directory: Path, *, expected_names: set[str] | None = None) -> dict[str, str]:
    """Ověří všechny soubory v adresáři příloh (neprázdné, platné PDF hlavičky, přesná sada, shoda s SHA256SUMS)."""
    if directory.is_symlink() or not directory.is_dir():
        raise ValueError("Adresář příloh neexistuje nebo není běžnou složkou.")
    expected: dict[str, str] = {}
    for entry in sorted(directory.iterdir(), key=lambda p: p.name):
        if entry.is_symlink() or not entry.is_file() or not ASSET_NAME_RE.fullmatch(entry.name):
            raise ValueError("Neočekávaná položka ve výstupu sestavení.")
        size = entry.stat().st_size
        if size <= 0:
            raise ValueError(f"Prázdný soubor ve výstupu sestavení: {entry.name}.")
        if entry.suffix.lower() == ".pdf":
            with entry.open("rb") as handle:
                if handle.read(5) != b"%PDF-":
                    raise ValueError(f"Neplatná hlavička PDF souboru: {entry.name}.")
        expected[entry.name] = "sha256:" + _file_sha256(entry)
    if "SHA256SUMS" not in expected or len(expected) < 2:
        raise ValueError("Chybí sestavené soubory nebo jejich manifest.")
    if expected_names is not None and set(expected) != set(expected_names):
        missing = sorted(set(expected_names) - set(expected))
        extra = sorted(set(expected) - set(expected_names))
        raise ValueError(
            f"Sada příloh neodpovídá zdrojové revizi (chybí={missing}, navíc={extra})."
        )
    sums_entries = _parse_sha256sums(directory / "SHA256SUMS")
    actual_non_sums = {
        name: digest.removeprefix("sha256:")
        for name, digest in expected.items()
        if name != "SHA256SUMS"
    }
    if sums_entries != actual_non_sums:
        raise ValueError("SHA256SUMS neodpovídá skutečným souborům ve výstupu sestavení.")
    return expected


def sestav_provenance(
    directory: Path,
    *,
    repo: str,
    tag: str,
    commit_sha: str,
    run_id: str,
    run_attempt: str = "1",
    workflow: str = "Vydání Polarity",
    kanon_path: Path | None = None,
    repo_root: Path | None = None,
) -> dict:
    """Vytvoří kryptograficky svázaný záznam původu jednou sestaveného vydání před archivací."""
    if not REPO_RE.fullmatch(repo):
        raise ValueError(f"Neplatný název repozitáře: {repo!r}.")
    if not TAG_RE.fullmatch(tag):
        raise ValueError(f"Neplatný formát tagu vydání: {tag!r}.")
    if not SHA40_RE.fullmatch(commit_sha):
        raise ValueError(f"Neplatný 40znakový SHA revize: {commit_sha!r}.")
    if not RUN_ID_RE.fullmatch(str(run_id)) or not RUN_ID_RE.fullmatch(str(run_attempt)):
        raise ValueError("Neplatné ID nebo pokus běhu CI.")
    effective_root = repo_root
    if kanon_path is not None:
        canon = json.loads(kanon_path.read_text(encoding="utf-8"))
        if canon.get("release_tag") != tag:
            raise ValueError(f"Tag {tag!r} nesouhlasí s kanon.json ({canon.get('release_tag')!r}).")
        if effective_root is None and (kanon_path.resolve().parents[1] / "balicky/S1-generator-cistopisu/data").is_dir():
            effective_root = kanon_path.resolve().parents[1]
    expected_names = ocekavane_nazvy_priloh(effective_root) if effective_root is not None else None
    expected = spocitej_prilohy(directory, expected_names=expected_names)
    return {
        "schema_version": PROVENANCE_SCHEMA,
        "repository": repo,
        "tag": tag,
        "commit_sha": commit_sha,
        "workflow": workflow,
        "build_run_id": str(run_id),
        "build_run_attempt": int(run_attempt),
        "sha256sums_sha256": expected["SHA256SUMS"].removeprefix("sha256:"),
        "asset_count": len(expected),
        "assets": expected,
    }


def zapis_provenance(provenance_path: Path, provenance: dict) -> None:
    if provenance_path.is_symlink():
        raise ValueError("Cesta k provenance manifestu nesmí být symlink.")
    provenance_path.parent.mkdir(parents=True, exist_ok=True)
    provenance_path.write_text(
        json.dumps(provenance, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
        newline="\n",
    )


def formatuj_popis_vydani(provenance: dict) -> str:
    """Sestaví strojově ověřitelný popis vydání GitHubu bez přidávání 23. veřejné přílohy."""
    record = {
        "schema_version": RELEASE_PROVENANCE_SCHEMA,
        "repository": provenance["repository"],
        "tag": provenance["tag"],
        "commit_sha": provenance["commit_sha"],
        "build_run_id": str(provenance["build_run_id"]),
        "build_run_attempt": int(provenance["build_run_attempt"]),
        "sha256sums_sha256": provenance["sha256sums_sha256"],
        "asset_count": int(provenance["asset_count"]),
    }
    encoded = json.dumps(record, ensure_ascii=False, separators=(",", ":"), sort_keys=True)
    return (
        f"Ověřené vydání `{record['tag']}` ze zdrojové revize `{record['commit_sha']}`.\n\n"
        f"- Běh sestavení GitHub Actions: `{record['build_run_id']}` (pokus `{record['build_run_attempt']}`)\n"
        f"- Počet ověřených příloh: `{record['asset_count']}`\n"
        f"- SHA-256 manifestu `SHA256SUMS`: `{record['sha256sums_sha256']}`\n\n"
        f"{PROVENANCE_MARKER_START}\n"
        f"{encoded}\n"
        f"{PROVENANCE_MARKER_END}\n"
    )


def vytahni_provenance_z_popisu(body: str | None) -> dict | None:
    if not isinstance(body, str):
        return None
    pattern = re.compile(
        re.escape(PROVENANCE_MARKER_START) + r"\s*(\{.*?\})\s*" + re.escape(PROVENANCE_MARKER_END),
        re.DOTALL,
    )
    matches = pattern.findall(body)
    if len(matches) != 1:
        return None
    try:
        parsed = json.loads(matches[0])
    except json.JSONDecodeError:
        return None
    if not isinstance(parsed, dict) or parsed.get("schema_version") != RELEASE_PROVENANCE_SCHEMA:
        return None
    return parsed


def over_popis_vydani(body: str | None, provenance: dict) -> None:
    parsed = vytahni_provenance_z_popisu(body)
    expected = {
        "schema_version": RELEASE_PROVENANCE_SCHEMA,
        "repository": provenance["repository"],
        "tag": provenance["tag"],
        "commit_sha": provenance["commit_sha"],
        "build_run_id": str(provenance["build_run_id"]),
        "build_run_attempt": int(provenance["build_run_attempt"]),
        "sha256sums_sha256": provenance["sha256sums_sha256"],
        "asset_count": int(provenance["asset_count"]),
    }
    if parsed != expected:
        raise ValueError("Popis vydání na GitHubu neobsahuje odpovídající záznam původu sestavení.")


def over_archiv(
    directory: Path,
    provenance_path: Path,
    *,
    repo: str,
    tag: str,
    commit_sha: str,
    run_id: str,
    run_attempt: str | None = None,
    repo_root: Path | None = None,
) -> tuple[dict, dict[str, str]]:
    """Přísně ověří archivovaný balík proti provenance.json, SHA256SUMS, očekávané sadě a vazbě na SHA, tag a run."""
    if provenance_path.is_symlink() or not provenance_path.is_file():
        raise ValueError("Chybí nebo je neplatný soubor provenance.json.")
    try:
        provenance = json.loads(provenance_path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise ValueError("Poškozený JSON v provenance.json.") from exc
    if not isinstance(provenance, dict) or provenance.get("schema_version") != PROVENANCE_SCHEMA:
        raise ValueError("Neznámé nebo chybějící schéma provenance.json.")
    if provenance.get("repository") != repo:
        raise ValueError("Archiv sestavení patří jinému repozitáři.")
    if not TAG_RE.fullmatch(tag) or provenance.get("tag") != tag:
        raise ValueError("Archiv sestavení patří jinému tagu vydání.")
    if not SHA40_RE.fullmatch(commit_sha) or provenance.get("commit_sha") != commit_sha:
        raise ValueError("Archiv sestavení patří jiné revizi (commit SHA).")
    if not RUN_ID_RE.fullmatch(str(run_id)) or str(provenance.get("build_run_id")) != str(run_id):
        raise ValueError("Archiv sestavení nepochází z téhož ověřeného běhu CI (run_id).")
    build_attempt = provenance.get("build_run_attempt")
    if not isinstance(build_attempt, int) or isinstance(build_attempt, bool) or build_attempt < 1:
        raise ValueError("Neplatné číslo pokusu sestavení v provenance.json.")
    if run_attempt is not None:
        if not RUN_ID_RE.fullmatch(str(run_attempt)) or int(run_attempt) < build_attempt:
            raise ValueError("Aktuální pokus publikace nesouhlasí s pokusem sestavení v archivu.")
    recorded_assets = provenance.get("assets")
    if (
        not isinstance(recorded_assets, dict)
        or len(recorded_assets) < 2
        or provenance.get("asset_count") != len(recorded_assets)
        or not all(
            isinstance(name, str)
            and ASSET_NAME_RE.fullmatch(name)
            and isinstance(digest, str)
            and DIGEST_RE.fullmatch(digest)
            for name, digest in recorded_assets.items()
        )
    ):
        raise ValueError("Neplatný seznam příloh v provenance.json.")
    expected_names = ocekavane_nazvy_priloh(repo_root) if repo_root is not None else None
    actual_assets = spocitej_prilohy(directory, expected_names=expected_names)
    if actual_assets != recorded_assets:
        raise ValueError("Soubory v archivu neodpovídají záznamu provenance.json.")
    expected_sums_sha = provenance.get("sha256sums_sha256")
    if not isinstance(expected_sums_sha, str) or actual_assets["SHA256SUMS"] != f"sha256:{expected_sums_sha}":
        raise ValueError("Otisk SHA256SUMS neodpovídá záznamu provenance.json.")
    return provenance, actual_assets


def over_vzdaleny_tag(repo: str, tag: str, expected_commit_sha: str) -> None:
    """Ověří přes GitHub API, že publikovaný tag stále ukazuje na přesný commit ověřeného archivu."""
    if not SHA40_RE.fullmatch(expected_commit_sha):
        raise ValueError("Neplatný očekávaný commit SHA.")
    remote_sha = gh("api", f"repos/{repo}/commits/{tag}", "--jq", ".sha").strip()
    if not SHA40_RE.fullmatch(remote_sha) or remote_sha != expected_commit_sha:
        raise ValueError(
            f"Vzdálený tag {tag} na GitHubu ukazuje na {remote_sha!r} místo ověřeného {expected_commit_sha}."
        )


def najdi(repo, tag):
    # Seznam včetně konceptů vytvořených týmž účtem, i po výpadku odpovědi na zápis.
    pages = json.loads(gh("api", "--paginate", "--slurp", f"repos/{repo}/releases?per_page=100"))
    hits = [r for page in pages for r in page if r["tag_name"] == tag]
    if len(hits) > 1:
        raise ValueError("Jeden tag odpovídá více vydáním.")
    return hits[0] if hits else None


def prilohy(repo, vydani):
    pages = json.loads(gh("api", "--paginate", "--slurp",
                          f"repos/{repo}/releases/{vydani['id']}/assets?per_page=100"))
    return {a["name"]: a["digest"] if a["state"] == "uploaded" else None for page in pages for a in page}


def dokonci(
    repo,
    tag,
    directory,
    expected,
    *,
    expected_commit_sha: str | None = None,
    provenance: dict | None = None,
):
    if expected_commit_sha is not None:
        over_vzdaleny_tag(repo, tag, expected_commit_sha)
    notes_text = formatuj_popis_vydani(provenance) if provenance is not None else None
    r = najdi(repo, tag)
    with TemporaryDirectory(prefix="polarita-release-notes-") as tmp_dir:
        notes_file = Path(tmp_dir) / "notes.md"
        if notes_text is not None:
            notes_file.write_text(notes_text, encoding="utf-8", newline="\n")
        if r is None:
            create_args = ["release", "create", tag, "--draft", "--verify-tag", "--title", tag]
            if notes_text is not None:
                create_args += ["--notes-file", str(notes_file)]
            else:
                create_args.append("--generate-notes")
            create_args += ["--repo", repo]
            gh(*create_args)
            r = najdi(repo, tag)
        if not r:
            raise RuntimeError("GitHub zatím nevrátil vytvořený koncept.")
        actual = prilohy(repo, r)
        if not r["draft"]:
            if r.get("prerelease"):
                raise ValueError("Veřejné vydání nesmí být označeno jako prerelease.")
            if (r.get("author") or {}).get("login") != "github-actions[bot]":
                raise ValueError("Veřejné vydání vytvořil jiný vydavatel.")
            if actual != expected:
                raise ValueError("Veřejné přílohy neodpovídají sestavení.")
            if provenance is not None:
                over_popis_vydani(r.get("body"), provenance)
            return
        if set(actual) - set(expected):
            raise ValueError("Koncept obsahuje přílohu mimo sestavení.")
        if r["author"]["login"] != "github-actions[bot]":
            raise ValueError("Koncept vytvořil jiný vydavatel.")
        soubory = [str(directory / name) for name, h in expected.items() if actual.get(name) != h]
        if soubory:
            gh("release", "upload", tag, *soubory, "--clobber", "--repo", repo)
        if prilohy(repo, r) != expected:
            raise RuntimeError("GitHub dosud nepotvrdil všechny kontrolní součty konceptu.")
        edit_args = ["release", "edit", tag, "--draft=false"]
        if notes_text is not None:
            edit_args += ["--notes-file", str(notes_file)]
        edit_args += ["--repo", repo]
        gh(*edit_args)
        hotovo = najdi(repo, tag)
        if not hotovo or hotovo["draft"] or hotovo["id"] != r["id"] or prilohy(repo, hotovo) != expected:
            raise RuntimeError("GitHub dosud nepotvrdil zveřejnění všech příloh.")
        if provenance is not None:
            over_popis_vydani(hotovo.get("body"), provenance)


def _parse_cli(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--prepare", metavar="ASSETS_DIR", help="Ověří sestavené přílohy a zapíše provenance.json před archivací.")
    mode.add_argument("--publish", metavar="ASSETS_DIR", help="Ověří archivovaný balík a zveřejní vydání na GitHubu.")
    parser.add_argument("--provenance", required=True, help="Cesta k souboru provenance.json.")
    parser.add_argument("--kanon", help="Volitelná cesta k nastroje/kanon.json pro kontrolu release_tag.")
    parser.add_argument("--repo-root", help="Kořen repozitáře pro kontrolu úplného seznamu očekávaných příloh.")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> None:
    args = _parse_cli(argv)
    repo = os.environ["GITHUB_REPOSITORY"]
    tag = os.environ["GITHUB_REF_NAME"]
    commit_sha = os.environ["GITHUB_SHA"]
    run_id = os.environ["GITHUB_RUN_ID"]
    run_attempt = os.environ.get("GITHUB_RUN_ATTEMPT", "1")
    workflow = os.environ.get("GITHUB_WORKFLOW", "Vydání Polarity")
    provenance_path = Path(args.provenance)
    repo_root = Path(args.repo_root) if args.repo_root else None

    if args.prepare:
        assets_dir = Path(args.prepare)
        kanon_path = Path(args.kanon) if args.kanon else None
        provenance = sestav_provenance(
            assets_dir,
            repo=repo,
            tag=tag,
            commit_sha=commit_sha,
            run_id=run_id,
            run_attempt=run_attempt,
            workflow=workflow,
            kanon_path=kanon_path,
            repo_root=repo_root,
        )
        zapis_provenance(provenance_path, provenance)
        print(
            f"Připraven archiv {tag} ({commit_sha[:12]}, run {run_id}): {len(provenance['assets'])} příloh.",
            flush=True,
        )
        return

    assets_dir = Path(args.publish)
    provenance, expected = over_archiv(
        assets_dir,
        provenance_path,
        repo=repo,
        tag=tag,
        commit_sha=commit_sha,
        run_id=run_id,
        run_attempt=run_attempt,
        repo_root=repo_root,
    )
    for pokus in range(5):
        try:
            dokonci(
                repo,
                tag,
                assets_dir,
                expected,
                expected_commit_sha=provenance["commit_sha"],
                provenance=provenance,
            )
            print(
                f"GitHub potvrdil {len(expected)} příloh vydání {tag} z ověřeného archivu (SHA {commit_sha[:12]}, run {run_id}).",
                flush=True,
            )
            return
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired, RuntimeError) as exc:
            if pokus == 4:
                raise
            print(f"Publikace se zopakuje po kontrole stavu na GitHubu ({type(exc).__name__}).", flush=True)
            time.sleep(10 * (pokus + 1))


if __name__ == "__main__":
    main()
