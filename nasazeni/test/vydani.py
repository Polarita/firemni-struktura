"""Ověří přílohy označeného vydání na GitHubu a uloží je do příslušné revize ve firemní VM."""
import argparse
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
import tarfile
import tempfile
from urllib.request import urlopen

REPO = "Polarita/firemni-struktura"
DOKUMENTY = {
    "00-KOMPLETNI-NAVRH-FIRMY-POLARITA-2026.pdf", "01-ORGANIZACNI-MAPA-A3-2026.pdf",
    "04-KOMPLETNI-SOFTWAROVA-ARCHITEKTURA-POLARITA-2026.pdf", "05-SOFTWAROVA-MAPA-A3-2026.pdf",
}
PROVENANCE_SCHEMA = "polarita-release-provenance-v1"
PROVENANCE_MARKER_START = "<!-- polarita-release-provenance-v1"
PROVENANCE_MARKER_END = "-->"
PROVENANCE_MIN_VERSION = (5, 5, 0)
TWO_PART_TAG_RE = re.compile(r"Polarita-(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)", re.ASCII)


def otisk(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def verze_tagu(tag):
    m = re.fullmatch(r"Polarita-(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)(?:\.(0|[1-9][0-9]*))?", str(tag or ""), re.ASCII)
    if not m:
        raise ValueError("Neplatný tvar tagu vydání.")
    return (int(m.group(1)), int(m.group(2)), int(m.group(3) or 0))


def vyzaduje_provenance(tag):
    """Od opravného vydání s minimální verzí PROVENANCE_MIN_VERSION vyžaduje vazbu na běh sestavení GitHub Actions."""
    return verze_tagu(tag) >= PROVENANCE_MIN_VERSION


def vytahni_provenance_z_popisu(body):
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
    if not isinstance(parsed, dict) or parsed.get("schema_version") != PROVENANCE_SCHEMA:
        return None
    return parsed


def over_zaznam_provenance(provenance, commit, tag, hashes):
    if not isinstance(provenance, dict):
        raise ValueError("Chybí ověřený záznam původu sestavení vydání.")
    if provenance.get("schema_version") != PROVENANCE_SCHEMA:
        raise ValueError("Neplatné schéma záznamu původu sestavení.")
    if provenance.get("repository") != REPO:
        raise ValueError("Záznam původu patří jinému repozitáři.")
    if provenance.get("tag") != tag or provenance.get("commit_sha") != commit:
        raise ValueError("Záznam původu sestavení neodpovídá tagu nebo zdrojové revizi.")
    run_id = str(provenance.get("build_run_id", ""))
    if not re.fullmatch(r"[1-9]\d*", run_id):
        raise ValueError("Neplatné ID běhu sestavení v záznamu původu.")
    attempt = provenance.get("build_run_attempt")
    if not isinstance(attempt, int) or isinstance(attempt, bool) or attempt < 1:
        raise ValueError("Neplatný pokus sestavení v záznamu původu.")
    if provenance.get("sha256sums_sha256") != hashes.get("SHA256SUMS"):
        raise ValueError("Otisk SHA256SUMS v záznamu původu neodpovídá staženému manifestu.")
    if provenance.get("asset_count") != len(hashes):
        raise ValueError("Počet příloh v záznamu původu neodpovídá staženému vydání.")
    return {
        "schema_version": PROVENANCE_SCHEMA,
        "repository": REPO,
        "tag": tag,
        "commit_sha": commit,
        "build_run_id": run_id,
        "build_run_attempt": attempt,
        "sha256sums_sha256": hashes["SHA256SUMS"],
        "asset_count": len(hashes),
    }


def _nacti_json_url(url, timeout=45):
    with urlopen(url, timeout=timeout) as res:
        return json.load(res)


def over_provenance_beh_github(commit, tag, hashes, release):
    """Nezávisle ověří záznam původu v popisu vydání proti běhu GitHub Actions a úloze sestaveni."""
    if (release.get("author") or {}).get("login") != "github-actions[bot]":
        raise ValueError("Vydání nezveřejnil účet github-actions[bot].")
    prov = vytahni_provenance_z_popisu(release.get("body"))
    verified = over_zaznam_provenance(prov, commit, tag, hashes)
    run_id = verified["build_run_id"]

    run = _nacti_json_url(f"https://api.github.com/repos/{REPO}/actions/runs/{run_id}")
    if (
        str(run.get("id")) != run_id
        or run.get("head_sha") != commit
        or run.get("head_branch") != tag
        or run.get("event") != "push"
        or run.get("status") != "completed"
        or run.get("conclusion") != "success"
        or not str(run.get("path") or "").endswith("/vydani.yml")
    ):
        raise ValueError("Běh GitHub Actions neodpovídá úspěšnému vydání pro danou revizi a tag.")

    # Ověří všechny stránky úloh běhu (filter=all pokrývá i opakované pokusy publikace).
    all_jobs = []
    page = 1
    while True:
        payload = _nacti_json_url(
            f"https://api.github.com/repos/{REPO}/actions/runs/{run_id}/jobs?filter=all&per_page=100&page={page}"
        )
        batch = payload.get("jobs") or []
        all_jobs.extend(batch)
        if len(batch) < 100:
            break
        page += 1
    has_verified_build = any(
        job.get("name") == "sestaveni"
        and job.get("run_attempt") == verified["build_run_attempt"]
        and job.get("status") == "completed"
        and job.get("conclusion") == "success"
        and any(
            step.get("name") == "Archivovat ověřené sestavení před publikací"
            and step.get("conclusion") == "success"
            for step in (job.get("steps") or [])
        )
        for job in all_jobs
    )
    if not has_verified_build:
        raise ValueError("Běh GitHub Actions nedoložil úspěšné a archivované sestavení pro uvedený pokus vydání.")
    publish_jobs = [job for job in all_jobs if job.get("name") == "zverejneni"]
    if not publish_jobs:
        raise ValueError("Běh GitHub Actions neobsahuje úlohu zverejneni.")
    latest_publish = max(publish_jobs, key=lambda j: (int(j.get("run_attempt") or 0), int(j.get("id") or 0)))
    if (
        latest_publish.get("status") != "completed"
        or latest_publish.get("conclusion") != "success"
        or int(latest_publish.get("run_attempt") or 0) < verified["build_run_attempt"]
    ):
        raise ValueError("Nejnovější úloha zverejneni v běhu GitHub Actions nebyla úspěšně dokončena.")
    return verified


def over_soubory(directory, hashes):
    if {p.name for p in directory.iterdir()} != set(hashes):
        raise ValueError("Seznam převzatých příloh se liší od vydání na GitHubu.")
    for name, digest in hashes.items():
        path = directory / name
        if path.is_symlink() or not path.is_file() or otisk(path) != digest:
            raise ValueError(f"Nesouhlasí obsah přílohy {name}.")
    lines = (directory / "SHA256SUMS").read_text().splitlines()
    manifest = dict(line.split(maxsplit=1)[::-1] for line in lines)
    expected = {name: digest for name, digest in hashes.items() if name != "SHA256SUMS"}
    if manifest != expected or len(lines) != len(expected):
        raise ValueError("Manifest vydavatele neodpovídá jednotlivým přílohám.")


def mistni_vydani(directory, commit, tag, hashes=None, provenance=None):
    target = directory / "tisk"
    receipt = directory / "tisk-github.json"
    with (directory / ".tisk.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if target.is_symlink() or receipt.is_symlink():
            raise ValueError("Neočekávaný odkaz v tiskovém vydání.")
        if receipt.exists():
            stored = json.loads(receipt.read_bytes())
            if stored["commit"] != commit or stored["repo"] != REPO or (tag is not None and stored["tag"] != tag):
                raise ValueError("Potvrzení GitHubu patří k jinému vydání.")
            over_otisky(stored["sha256"])
            if hashes is not None and hashes != stored["sha256"]:
                raise ValueError("Kontrolní součty již převzatého vydání se změnily.")
            effective_tag = tag if tag is not None else stored.get("tag")
            stored_prov = stored.get("provenance")
            if effective_tag is not None and vyzaduje_provenance(effective_tag):
                verified_stored = over_zaznam_provenance(stored_prov, commit, effective_tag, stored["sha256"])
                if provenance is not None:
                    verified_new = over_zaznam_provenance(provenance, commit, effective_tag, stored["sha256"])
                    if verified_new != verified_stored:
                        raise ValueError("Záznam původu již převzatého vydání se změnil.")
            elif stored_prov is not None and effective_tag is not None:
                over_zaznam_provenance(stored_prov, commit, effective_tag, stored["sha256"])
            hashes = stored["sha256"]
            over_soubory(target, hashes)
            return hashes
        if hashes is None:
            return None
        over_otisky(hashes)
        verified_prov = None
        if tag is not None and vyzaduje_provenance(tag):
            verified_prov = over_zaznam_provenance(provenance, commit, tag, hashes)
        elif provenance is not None and tag is not None:
            verified_prov = over_zaznam_provenance(provenance, commit, tag, hashes)
        with tempfile.TemporaryDirectory(dir=directory, prefix=".prijem-tisku-") as tmp:
            if not target.exists():
                incoming = Path(tmp) / "tisk"
                incoming.mkdir(mode=0o755)
                with tarfile.open(fileobj=sys.stdin.buffer, mode="r|") as tar:
                    for item in tar:
                        if not item.isreg() or item.name not in hashes:
                            raise ValueError("Neočekávaná položka přenosu.")
                        with (incoming / item.name).open("xb") as out:
                            shutil.copyfileobj(tar.extractfile(item), out)
                over_soubory(incoming, hashes)
                incoming.rename(target)
            over_soubory(target, hashes)
            if tag is None:
                return hashes
            payload = {"repo": REPO, "commit": commit, "tag": tag, "sha256": hashes}
            if verified_prov is not None:
                payload["provenance"] = verified_prov
            stage = Path(tmp) / receipt.name
            with stage.open("x") as out:
                json.dump(payload, out, sort_keys=True)
                out.flush()
                os.fsync(out.fileno())
            stage.chmod(0o600)
            stage.replace(receipt)
        return hashes


def over_otisky(hashes):
    if (not isinstance(hashes, dict) or not (DOKUMENTY | {"SHA256SUMS"}).issubset(hashes)
            or not all(re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]*", name)
                       and isinstance(digest, str) and re.fullmatch(r"[0-9a-f]{64}", digest)
                       for name, digest in hashes.items())):
        raise ValueError("Neplatný seznam kontrolních součtů vydání.")


def popis_revize(commit):
    if socket.gethostname().split(".")[0] != "ejpovice":
        raise ValueError("Vydání se nasazuje z Ejpovic.")
    root = Path(__file__).resolve().parents[2]
    git = ["git", "-C", str(root)]
    canon = json.loads(subprocess.check_output([*git, "show", commit + ":nastroje/kanon.json"]))
    tag = canon["release_tag"]
    if not TWO_PART_TAG_RE.fullmatch(tag) or subprocess.check_output(
            [*git, "rev-parse", "refs/tags/" + tag + "^{commit}"], text=True).strip() != commit:
        raise ValueError("Značka vydání a zdrojová revize se liší.")
    templates = subprocess.check_output([*git, "ls-tree", "--name-only", commit + ":balicky/S1-generator-cistopisu/data"], text=True)
    forms = {Path(name).with_suffix(".pdf").name for name in templates.splitlines() if name.endswith(".json")}
    if not forms:
        raise ValueError("Sada příloh neodpovídá dokumentům, čistopisům a konfigurátoru dané revize.")
    return tag, DOKUMENTY | forms | {"konfigurator.html", "manifesty-S1.zip", "SHA256SUMS"}


def stahni(commit, tag, names, directory, *, vrat_provenance=False):
    if _nacti_json_url(f"https://api.github.com/repos/{REPO}/commits/{tag}")["sha"] != commit:
        raise ValueError("GitHub vrací pro vydaný tag odlišnou zdrojovou revizi.")
    release = _nacti_json_url(f"https://api.github.com/repos/{REPO}/releases/tags/{tag}")
    if release["draft"] or release["prerelease"] or release["tag_name"] != tag:
        raise ValueError("Chybí zveřejněné vydání.")
    hashes = {}
    for asset in release["assets"]:
        name = asset["name"]
        if (not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]*", name) or name in hashes or
                not re.fullmatch(r"sha256:[0-9a-f]{64}", asset["digest"]) or
                asset["browser_download_url"] != f"https://github.com/{REPO}/releases/download/{tag}/{name}"):
            raise ValueError("Neplatná příloha vydání.")
        hashes[name] = asset["digest"][7:]
    if set(hashes) != names:
        raise ValueError("Seznam příloh neodpovídá zdrojové revizi.")
    provenance = None
    if vyzaduje_provenance(tag):
        provenance = over_provenance_beh_github(commit, tag, hashes, release)
    for asset in release["assets"]:
        path = directory / asset["name"]
        with urlopen(asset["browser_download_url"], timeout=120) as res, path.open("xb") as out:
            shutil.copyfileobj(res, out)
        if path.stat().st_size != asset["size"]:
            raise ValueError("Nesouhlasí velikost stažené přílohy.")
    over_soubory(directory, hashes)
    if vrat_provenance:
        return hashes, provenance
    return hashes


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("commit")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--prijmi", metavar="OTISKY")
    mode.add_argument("--over-ulozene", action="store_true")
    parser.add_argument("--tag")
    parser.add_argument("--provenance", metavar="JSON")
    args = parser.parse_args()
    if not re.fullmatch(r"[0-9a-f]{40}", args.commit):
        raise ValueError("Neplatná zdrojová revize.")
    if args.prijmi is not None or args.over_ulozene:
        if os.geteuid() or socket.gethostname().split(".")[0] != "polarita-hq":
            raise ValueError("Přílohy se ověřují uvnitř VM polarita-hq.")
        if ((args.over_ulozene and args.tag is None) or
                (args.tag is not None and not TWO_PART_TAG_RE.fullmatch(args.tag))):
            raise ValueError("Chybí přesný tag přijímaného vydání.")
        base = Path("/srv/polarita/infra/releases") / args.commit
        base.mkdir(parents=True, exist_ok=True)
        hashes = json.loads(args.prijmi) if args.prijmi is not None else None
        provenance = json.loads(args.provenance) if args.provenance is not None else None
        if args.prijmi is not None:
            over_otisky(hashes)
        result = mistni_vydani(base, args.commit, args.tag, hashes, provenance=provenance)
        print(json.dumps(result) if args.over_ulozene else f"VM převzala a ověřila {len(result)} příloh.")
        return

    tag, names = popis_revize(args.commit)
    incus = ["sudo", "-n", "incus"]
    command = [*incus, "exec", "-T", "--project", "polarita", "polarita-hq", "--",
               "python3", "-c", Path(__file__).read_text(), args.commit, "--tag", tag]
    hashes = json.loads(subprocess.check_output([*command, "--over-ulozene"]))
    root = Path(__file__).resolve().parents[2]
    with tempfile.TemporaryDirectory(prefix=".tisk-", dir=root) as tmp:
        directory = Path(tmp)
        if hashes is None:
            hashes, provenance = stahni(args.commit, tag, names, directory, vrat_provenance=True)
            with tempfile.TemporaryFile() as data:
                with tarfile.open(fileobj=data, mode="w") as tar:
                    for name in sorted(hashes):
                        tar.add(directory / name, arcname=name)
                data.seek(0)
                recv_cmd = [*command, "--prijmi", json.dumps(hashes)]
                if provenance is not None:
                    recv_cmd += ["--provenance", json.dumps(provenance, sort_keys=True)]
                subprocess.run(recv_cmd, stdin=data, check=True)
        else:
            if set(hashes) != names:
                raise ValueError("Potvrzení vydání neobsahuje přesnou sadu příloh této revize.")
            print(f"VM znovu ověřila {len(hashes)} příloh {tag} podle uloženého potvrzení GitHubu.")
        for name in sorted(DOKUMENTY):
            target = root / name
            if not target.is_symlink() and target.is_file() and otisk(target) == hashes[name]:
                continue
            stage = directory / name
            if not stage.exists():
                remote = f"polarita-hq/srv/polarita/infra/releases/{args.commit}/tisk/{name}"
                with stage.open("xb") as out:
                    subprocess.run([*incus, "file", "pull", "--project", "polarita", remote, "-"], stdout=out, check=True)
            if otisk(stage) != hashes[name]:
                raise ValueError(f"Nesouhlasí vydaný dokument {name}.")
            stage.chmod(0o644)
            stage.replace(target)


if __name__ == "__main__":
    main()
