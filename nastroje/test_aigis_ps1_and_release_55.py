"""Regresní testy pro vydání Polarita-5.5:
1. Nativní kontrola PowerShellu (.ps1) v Aigis obrazu (jazyky.py, kontrola-ps1.ps1, runner-pwsh.py, sestav.sh, zkouska.py).
2. Archivace jednou sestaveného vydání před publikací, přísná obnova vydání (obnova-vydani.yml s filter=all) a dvousložkové verzování (5.5, další 5.6; bez setinek).
"""
from __future__ import annotations

import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tarfile
from tempfile import TemporaryDirectory
import unittest

ROOT = Path(__file__).resolve().parents[1]
AIGIS_DIR = ROOT / "nasazeni/test/git/aigis"
GIT_DIR = ROOT / "nasazeni/test/git"
TAG_PREFIX = "Polarita-"
PWSH_CANDIDATES = (
    Path("/opt/polarita-pwsh-ci/pwsh"),
    Path("/var/tmp/polarita-pwsh-test/pwsh/pwsh"),
)
PWSH_ARCHIVE_LOCAL = Path("/var/tmp/polarita-pwsh-test/powershell-7.7.1-linux-x64.tar.gz")


def _load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _find_pwsh() -> Path | None:
    for candidate in PWSH_CANDIDATES:
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return candidate
    found = shutil.which("pwsh")
    return Path(found) if found else None


def _extract_obnova_script() -> str:
    text = (ROOT / ".github/workflows/obnova-vydani.yml").read_text(encoding="utf-8")
    marker = "        run: |\n"
    idx = text.index(marker) + len(marker)
    lines = []
    for raw in text[idx:].splitlines():
        if raw.startswith("          "):
            lines.append(raw[10:])
        elif not raw.strip():
            lines.append("")
        else:
            break
    return "\n".join(lines) + "\n"


class TestAigisPowerShell55(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.jazyky = _load_module("polarita_aigis_jazyky_55", AIGIS_DIR / "jazyky.py")
        cls.runner_pwsh = _load_module("polarita_runner_pwsh_55", GIT_DIR / "runner-pwsh.py")
        cls.pwsh_bin = _find_pwsh()

    def test_shell_scripts_syntax_and_sestav_recipe_coverage(self) -> None:
        for script in (AIGIS_DIR / "sestav.sh", GIT_DIR / "runner.sh"):
            res = subprocess.run(["/bin/bash", "-n", str(script)], capture_output=True, text=True, check=False)
            self.assertEqual(res.returncode, 0, msg=f"{script}: {res.stderr}")
        sestav = (AIGIS_DIR / "sestav.sh").read_text(encoding="utf-8")
        self.assertIn("kontrola-ps1.ps1", sestav)
        self.assertGreaterEqual(sestav.count("kontrola-ps1.ps1"), 5)
        runner = (GIT_DIR / "runner.sh").read_text(encoding="utf-8")
        self.assertIn('python3 "$src/runner-pwsh.py"', runner)
        self.assertLess(runner.index("runner-pwsh.py"), runner.index("zkouska-aigis.py --jazyky"))
        zkouska = (AIGIS_DIR / "zkouska.py").read_text(encoding="utf-8")
        self.assertIn("skript.ps1", zkouska)
        self.assertIn("ps1-nesmi-vzniknout.flag", zkouska)

    def test_jazyky_rejects_unknown_language_and_bad_ps1_encoding(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp) / "src"
            tools = Path(tmp) / "tools"
            root.mkdir()
            tools.mkdir()

            (root / "demo.rb").write_text("puts 1\n", encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "Chybí kontrola jazyka: rb"):
                self.jazyky.over(root, [{"file_path": "demo.rb", "extension": "rb"}], tools)

            (root / "mask.txt").write_text("Write-Output 1\n", encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "Nesouhlasí jazyk zdroje"):
                self.jazyky.over(root, [{"file_path": "mask.txt", "extension": "ps1"}], tools)

            (root / "badutf8.ps1").write_bytes(b"\xff\xfeWrite-Output 1\n")
            with self.assertRaisesRegex(ValueError, "neplatné UTF-8"):
                self.jazyky.over(root, [{"file_path": "badutf8.ps1", "extension": "ps1"}], tools)

            (root / "nul.ps1").write_bytes(b"Write-Output \x00 1\n")
            with self.assertRaisesRegex(ValueError, "nulový bajt"):
                self.jazyky.over(root, [{"file_path": "nul.ps1", "extension": "ps1"}], tools)

            with self.assertRaisesRegex(ValueError, "Neplatná cesta"):
                self.jazyky.over(root, [{"file_path": "../escape.ps1", "extension": "ps1"}], tools)

    def test_pwsh_real_positive_negative_and_non_execution(self) -> None:
        if self.pwsh_bin is None:
            self.skipTest("pwsh není v tomto prostředí nainstalován")
        with TemporaryDirectory() as tmp:
            tools = Path(tmp) / "tools"
            tools.mkdir()

            # 1. Pozitivní zkouška obou skutečných .ps1 souborů z repozitáře
            self.jazyky.over(
                ROOT,
                [
                    {"file_path": "nasazeni/produkce/offsite-restic-windows.ps1", "extension": "ps1"},
                    {"file_path": "nasazeni/test/git/aigis/kontrola-ps1.ps1", "extension": "ps1"},
                ],
                tools,
                pwsh_bin=str(self.pwsh_bin),
            )

            # 2. Důkaz nespouštění + název s mezerami + pre-switch verify_pwsh_parser
            src = Path(tmp) / "src"
            src.mkdir()
            canary = Path(tmp) / "nesmi-vzniknout.flag"
            (src / "bezpecny skript.ps1").write_text(
                f"param([string]$P = 'ok')\nSet-Content -LiteralPath '{canary}' -Value 'RUN'\nWrite-Output $P\n",
                encoding="utf-8",
            )
            self.jazyky.over(src, [{"file_path": "bezpecny skript.ps1", "extension": "ps1"}], tools, pwsh_bin=str(self.pwsh_bin))
            self.assertFalse(canary.exists(), "Parser PowerShellu nesmí skript spouštět!")
            self.runner_pwsh.verify_pwsh_parser(self.pwsh_bin, AIGIS_DIR / "kontrola-ps1.ps1")

            # 3. Negativní zkoušky včetně smíšené dávky v obou pořadích
            bad_cases = [
                ("unclosed.ps1", 'function Test-Bad {\n    if ($true) {\n        Write-Output "chyba\n}\n'),
                ("badparam.ps1", "param([string]$x = )\n"),
                ("badpipe.ps1", "Get-Item | | Select-Object\n"),
            ]
            for name, content in bad_cases:
                (src / name).write_text(content, encoding="utf-8")
                with self.assertRaises(subprocess.CalledProcessError, msg=name):
                    self.jazyky.over(src, [{"file_path": name, "extension": "ps1"}], tools, pwsh_bin=str(self.pwsh_bin))
            for batch in (
                [{"file_path": "bezpecny skript.ps1", "extension": "ps1"}, {"file_path": "unclosed.ps1", "extension": "ps1"}],
                [{"file_path": "unclosed.ps1", "extension": "ps1"}, {"file_path": "bezpecny skript.ps1", "extension": "ps1"}],
            ):
                with self.assertRaises(subprocess.CalledProcessError):
                    self.jazyky.over(src, batch, tools, pwsh_bin=str(self.pwsh_bin))

    def test_runner_pwsh_safe_extract_runtime_manifest_and_tamper_detection(self) -> None:
        with TemporaryDirectory() as tmp:
            root = Path(tmp)

            good_tar = root / "good.tar.gz"
            fake_bin = b"#!/bin/sh\necho pwsh\n"
            fake_dll = b"FAKE_CLR_RUNTIME_LIBRARY_BYTES"
            fake_bin_sha = hashlib.sha256(fake_bin).hexdigest()
            with tarfile.open(good_tar, "w:gz") as tf:
                for rel_name, content, mode in (("pwsh", fake_bin, 0o755), ("System.Private.CoreLib.dll", fake_dll, 0o644)):
                    info = tarfile.TarInfo(rel_name)
                    info.size = len(content)
                    info.mode = mode
                    tf.addfile(info, io.BytesIO(content))
            good_tar_sha = hashlib.sha256(good_tar.read_bytes()).hexdigest()

            out_dir = root / "ok"
            out_bin = self.runner_pwsh.safe_extract_pwsh(
                good_tar,
                out_dir,
                expected_archive_sha256=good_tar_sha,
                expected_binary_sha256=fake_bin_sha,
            )
            self.assertEqual(out_bin.name, "pwsh")
            manifest_path = out_dir / "SHA256SUMS"
            self.assertTrue(manifest_path.is_file())
            manifest_sha = hashlib.sha256(manifest_path.read_bytes()).hexdigest()
            self.runner_pwsh.verify_runtime_tree(out_dir, manifest_sha)

            # Změna knihovny při zachování totožného pwsh -> musí selhat kontrola manifestu!
            (out_dir / "System.Private.CoreLib.dll").write_bytes(b"TAMPERED_DLL")
            with self.assertRaisesRegex(ValueError, "odpovídají ověřenému manifestu"):
                self.runner_pwsh.verify_runtime_tree(out_dir, manifest_sha)

            # Chybějící knihovna při zachování totožného pwsh -> musí selhat!
            (out_dir / "System.Private.CoreLib.dll").unlink()
            with self.assertRaisesRegex(ValueError, "odpovídají ověřenému manifestu"):
                self.runner_pwsh.verify_runtime_tree(out_dir, manifest_sha)

            # Špatný SHA archivu i binárky + path traversal + symlink escape -> odmítnuto
            with self.assertRaisesRegex(ValueError, "SHA-256 archivu"):
                self.runner_pwsh.safe_extract_pwsh(
                    good_tar, root / "bad1", expected_archive_sha256="0" * 64, expected_binary_sha256=fake_bin_sha
                )
            with self.assertRaisesRegex(ValueError, "SHA-256 binárky"):
                self.runner_pwsh.safe_extract_pwsh(
                    good_tar, root / "bad2", expected_archive_sha256=good_tar_sha, expected_binary_sha256="f" * 64
                )

            trav_tar = root / "trav.tar.gz"
            with tarfile.open(trav_tar, "w:gz") as tf:
                info = tarfile.TarInfo("../evil")
                info.size = 1
                tf.addfile(info, io.BytesIO(b"x"))
            trav_sha = hashlib.sha256(trav_tar.read_bytes()).hexdigest()
            with self.assertRaisesRegex(ValueError, "Nebezpečná cesta"):
                self.runner_pwsh.safe_extract_pwsh(
                    trav_tar, root / "bad3", expected_archive_sha256=trav_sha, expected_binary_sha256=fake_bin_sha
                )

            sym_tar = root / "sym.tar.gz"
            with tarfile.open(sym_tar, "w:gz") as tf:
                info = tarfile.TarInfo("escape")
                info.type = tarfile.SYMTYPE
                info.linkname = "../../etc/passwd"
                tf.addfile(info)
            sym_sha = hashlib.sha256(sym_tar.read_bytes()).hexdigest()
            with self.assertRaisesRegex(ValueError, "symlink"):
                self.runner_pwsh.safe_extract_pwsh(
                    sym_tar, root / "bad4", expected_archive_sha256=sym_sha, expected_binary_sha256=fake_bin_sha
                )

            # Řetězený relativní symlink Tar-Slip (x/y/z -> ../.., x/y/z/esc -> .., zápis mimo dest_dir) -> odmítnuto!
            chain_tar = root / "chain.tar.gz"
            with tarfile.open(chain_tar, "w:gz") as tf:
                s1 = tarfile.TarInfo("x/y/z")
                s1.type = tarfile.SYMTYPE
                s1.linkname = "../.."
                tf.addfile(s1)
                s2 = tarfile.TarInfo("x/y/z/esc")
                s2.type = tarfile.SYMTYPE
                s2.linkname = ".."
                tf.addfile(s2)
                f_out = tarfile.TarInfo("x/y/z/esc/escaped_outside.txt")
                f_out.size = 4
                tf.addfile(f_out, io.BytesIO(b"PWN!"))
            chain_sha = hashlib.sha256(chain_tar.read_bytes()).hexdigest()
            chain_sandbox = root / "chain_sandbox"
            chain_dest = chain_sandbox / "dest"
            with self.assertRaisesRegex(ValueError, "symlink"):
                self.runner_pwsh.safe_extract_pwsh(
                    chain_tar, chain_dest, expected_archive_sha256=chain_sha, expected_binary_sha256=fake_bin_sha
                )
            self.assertFalse((chain_sandbox / "escaped_outside.txt").exists())

            if PWSH_ARCHIVE_LOCAL.is_file():
                self.assertEqual(
                    self.runner_pwsh.verify_archive(PWSH_ARCHIVE_LOCAL),
                    self.runner_pwsh.PWSH_ARCHIVE_SHA256,
                )


class TestReleaseArchiveWorkflowAndTwoPartVersion55(unittest.TestCase):
    def test_vydani_workflow_two_jobs_and_archive_before_publish(self) -> None:
        vydani_yml = (ROOT / ".github/workflows/vydani.yml").read_text(encoding="utf-8")
        self.assertIn("sestaveni:", vydani_yml)
        self.assertIn("zverejneni:", vydani_yml)
        self.assertIn("needs: sestaveni", vydani_yml)
        self.assertIn("actions/upload-artifact@v4", vydani_yml)
        self.assertIn("actions/download-artifact@v4", vydani_yml)
        self.assertIn("name: release-bundle-${{ github.ref_name }}-${{ github.sha }}", vydani_yml)
        self.assertIn("--prepare release-bundle/assets --provenance release-bundle/provenance.json --kanon nastroje/kanon.json --repo-root .", vydani_yml)
        self.assertIn("--publish release-bundle/assets --provenance release-bundle/provenance.json --repo-root .", vydani_yml)
        self.assertLess(vydani_yml.index("upload-artifact@v4"), vydani_yml.index("zverejneni:"))

    def test_obnova_vydani_script_live_including_second_attempt_filter_all(self) -> None:
        script_text = _extract_obnova_script()
        self.assertIn("jobs?filter=all&per_page=100", script_text)
        commit = "81b8d0a7e8afafac76f6d1020547a6cf19f283db"
        tag = TAG_PREFIX + "5.5"
        run_id = 49515999001

        def run_obnova(*, tag_arg: str, published: bool, job_pages: list[dict], artifact_ok: bool):
            with TemporaryDirectory() as tmp:
                troot = Path(tmp)
                script_path = troot / "obnova.sh"
                script_path.write_text("#!/usr/bin/env bash\n" + script_text, encoding="utf-8")
                fbin = troot / "bin"
                fbin.mkdir()
                reruns = troot / "reruns.log"
                releases_json = json.dumps(
                    [[{"tag_name": tag_arg, "draft": not published}]] if published else [[]]
                )
                runs_json = json.dumps({
                    "workflow_runs": [{
                        "id": run_id,
                        "head_branch": tag_arg,
                        "head_sha": commit,
                        "status": "completed",
                        "conclusion": "failure",
                        "run_started_at": "2026-12-15T11:30:00Z",
                    }]
                })
                artifacts_json = json.dumps([{
                    "artifacts": [{
                        "name": f"release-bundle-{tag_arg}-{commit}",
                        "expired": not artifact_ok,
                    }]
                }])
                (troot / "releases.json").write_text(releases_json, encoding="utf-8")
                (troot / "runs.json").write_text(runs_json, encoding="utf-8")
                (troot / "jobs.json").write_text(json.dumps(job_pages), encoding="utf-8")
                (troot / "artifacts.json").write_text(artifacts_json, encoding="utf-8")

                fake_gh = fbin / "gh"
                fake_gh.write_text(
                    "#!/usr/bin/env bash\n"
                    "set -euo pipefail\n"
                    'if [[ "$1" == "run" && "$2" == "rerun" ]]; then\n'
                    f'  printf "%s\\n" "$*" >> "{reruns}"\n'
                    "  exit 0\n"
                    "fi\n"
                    'case "$*" in\n'
                    '  *"/commits/"*) echo "' + commit + '" ;;\n'
                    '  *"/releases?per_page=100"*) cat "' + str(troot / "releases.json") + '" ;;\n'
                    '  *"/actions/workflows/vydani.yml/runs"*) cat "' + str(troot / "runs.json") + '" ;;\n'
                    '  *"/actions/runs/' + str(run_id) + '/jobs?filter=all&per_page=100"*) cat "' + str(troot / "jobs.json") + '" ;;\n'
                    '  *"/actions/runs/' + str(run_id) + '/artifacts?per_page=100"*) cat "' + str(troot / "artifacts.json") + '" ;;\n'
                    '  *) echo "UNEXPECTED_GH: $*" >&2; exit 9 ;;\n'
                    "esac\n",
                    encoding="utf-8",
                )
                fake_gh.chmod(0o755)
                env = {
                    "PATH": f"{fbin}:/usr/bin:/bin",
                    "HOME": str(troot),
                    "LANG": "C.UTF-8",
                    "GH_TOKEN": "test-token",
                    "GITHUB_REPOSITORY": "Polarita/firemni-struktura",
                    "ZVOLENY_TAG": tag_arg,
                }
                res = subprocess.run(["/bin/bash", str(script_path)], env=env, capture_output=True, text=True, check=False)
                rerun_lines = reruns.read_text(encoding="utf-8").splitlines() if reruns.is_file() else []
                return res, rerun_lines

        build_job_ok = {
            "id": 1001,
            "name": "sestaveni",
            "run_attempt": 1,
            "status": "completed",
            "conclusion": "success",
            "steps": [{"name": "Archivovat ověřené sestavení před publikací", "conclusion": "success"}],
        }
        pub_fail_1 = {"id": 1002, "name": "zverejneni", "run_attempt": 1, "status": "completed", "conclusion": "failure", "steps": []}
        pub_fail_2 = {"id": 2002, "name": "zverejneni", "run_attempt": 2, "status": "completed", "conclusion": "failure", "steps": []}
        pub_ok_2 = {"id": 2003, "name": "zverejneni", "run_attempt": 2, "status": "completed", "conclusion": "success", "steps": []}

        # 1. První selhání zverejneni -> rerun --failed
        res, reruns = run_obnova(tag_arg=tag, published=False, job_pages=[{"jobs": [build_job_ok, pub_fail_1]}], artifact_ok=True)
        self.assertEqual(res.returncode, 0, msg=res.stderr)
        self.assertEqual(reruns, [f"run rerun {run_id} --failed --repo Polarita/firemni-struktura"])

        # 2. DRUHÉ selhání zverejneni (sestaveni bylo jen v pokusu 1, na stránce 1, zverejneni pokus 2 na stránce 2) -> PASS!
        res, reruns = run_obnova(
            tag_arg=tag,
            published=False,
            job_pages=[{"jobs": [build_job_ok, pub_fail_1]}, {"jobs": [pub_fail_2]}],
            artifact_ok=True,
        )
        self.assertEqual(res.returncode, 0, msg=res.stderr)
        self.assertEqual(reruns, [f"run rerun {run_id} --failed --repo Polarita/firemni-struktura"])

        # 3. Starší selhání pokusu 1, ale nejnovější pokus 2 zverejneni USPĚL -> nesmí zaměnit za neúspěch, 0 rerunů!
        res, reruns = run_obnova(
            tag_arg=tag,
            published=False,
            job_pages=[{"jobs": [build_job_ok, pub_fail_1, pub_ok_2]}],
            artifact_ok=True,
        )
        self.assertNotEqual(res.returncode, 0)
        self.assertEqual(reruns, [])

        # 4. Již zveřejněné vydání -> odmítnuto, 0 rerunů
        res, reruns = run_obnova(tag_arg=tag, published=True, job_pages=[{"jobs": [build_job_ok, pub_fail_1]}], artifact_ok=True)
        self.assertNotEqual(res.returncode, 0)
        self.assertEqual(reruns, [])

        # 5. Expirovaný archiv -> odmítnuto, 0 rerunů
        res, reruns = run_obnova(tag_arg=tag, published=False, job_pages=[{"jobs": [build_job_ok, pub_fail_1]}], artifact_ok=False)
        self.assertNotEqual(res.returncode, 0)
        self.assertEqual(reruns, [])

        # 6. Neplatný tag s úvodní nulou, třemi složkami (setinkou) nebo ne-ASCII číslicí -> odmítnuto
        for bad_suffix in ("05.5", "5.5.1", "5.4.1", "5.1\u0665"):
            res, reruns = run_obnova(tag_arg=TAG_PREFIX + bad_suffix, published=False, job_pages=[{"jobs": [build_job_ok, pub_fail_1]}], artifact_ok=True)
            self.assertNotEqual(res.returncode, 0, msg=bad_suffix)
            self.assertEqual(reruns, [], msg=bad_suffix)

        # 7. Nejnovější pokus sestaveni selhal (i když pokus 1 uspěl) -> nesmí opakovat publikaci!
        build_job_fail_2 = {
            "id": 2001,
            "name": "sestaveni",
            "run_attempt": 2,
            "status": "completed",
            "conclusion": "failure",
            "steps": [{"name": "Archivovat ověřené sestavení před publikací", "conclusion": "skipped"}],
        }
        res, reruns = run_obnova(
            tag_arg=tag,
            published=False,
            job_pages=[{"jobs": [build_job_ok, pub_fail_1, build_job_fail_2, pub_fail_2]}],
            artifact_ok=True,
        )
        self.assertNotEqual(res.returncode, 0)
        self.assertEqual(reruns, [])

    def test_two_part_version_policy_55_and_56_rejects_three_part(self) -> None:
        bump = _load_module("polarita_bump_55", ROOT / "nastroje/bump_version.py")
        consistency = _load_module("polarita_cons_55", ROOT / "nastroje/check_consistency.py")
        vydani = _load_module("polarita_vydani_55", ROOT / "nasazeni/test/vydani.py")

        old_v, cur_v, next_v = "5.4", "5.5", "5.6"
        raw_canon = json.dumps({"version": old_v, "release_tag": TAG_PREFIX + old_v})
        updated_canon = bump.bump_canon(raw_canon, old_v, cur_v)
        self.assertEqual(json.loads(updated_canon), {"version": cur_v, "release_tag": TAG_PREFIX + cur_v})

        # Ověř také budoucí posun 5.5 -> 5.6 nad skutečným textem nových testů (bez rozbití syntetických vzorků)
        updated_next = bump.bump_canon(updated_canon, cur_v, next_v)
        self.assertEqual(json.loads(updated_next), {"version": next_v, "release_tag": TAG_PREFIX + next_v})
        bumped_self, _ = bump.bump_text(Path(__file__).read_text(encoding="utf-8"), cur_v, next_v)
        self.assertIn('old_v, cur_v, next_v = "5.4", "5.5", "5.6"', bumped_self)

        # Třísložkové verze (setinky) i ne-ASCII číslice musí bump_version i TWO_PART_TAG_RE odmítnout
        for bad_ver in ("5.4.1", "5.5.1", "05.5", "5.1\u0665"):
            self.assertEqual(bump.main([bad_ver]), 2)
            self.assertIsNone(vydani.TWO_PART_TAG_RE.fullmatch(TAG_PREFIX + bad_ver))

        sample_old = f"Verze {old_v} / Version {old_v} / {TAG_PREFIX}{old_v}"
        bumped_text, count = bump.bump_text(sample_old, old_v, cur_v)
        self.assertEqual(count, 3)
        self.assertEqual(bumped_text, f"Verze {cur_v} / Version {cur_v} / {TAG_PREFIX}{cur_v}")

        found = [m.group("number") for m in consistency.VERSION_RE.finditer(bumped_text)]
        self.assertEqual(found, [cur_v, cur_v, cur_v])
        self.assertIsNotNone(vydani.TWO_PART_TAG_RE.fullmatch(TAG_PREFIX + cur_v))
        self.assertIsNotNone(vydani.TWO_PART_TAG_RE.fullmatch(TAG_PREFIX + next_v))
        self.assertTrue(vydani.vyzaduje_provenance(TAG_PREFIX + cur_v))
        self.assertTrue(vydani.vyzaduje_provenance(TAG_PREFIX + next_v))
        self.assertFalse(vydani.vyzaduje_provenance(TAG_PREFIX + old_v))


if __name__ == "__main__":
    unittest.main()
