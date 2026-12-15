import hashlib
import json
import os
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import publish_release as release

REPO_ROOT = Path(__file__).resolve().parents[1]
TAG_PREFIX = "Polarita-"


def _make_bundle(root: Path, files: dict[str, bytes] | None = None) -> tuple[Path, Path, dict[str, str]]:
    assets_dir = root / "assets"
    assets_dir.mkdir(parents=True, exist_ok=True)
    payloads = files or {
        "00-KOMPLETNI-NAVRH-FIRMY-POLARITA-2026.pdf": b"%PDF-1.4\nPolarita 5.5\n",
        "konfigurator.html": b"<!doctype html><title>Polarita 5.5</title>\n",
    }
    sums_lines = []
    expected = {}
    for name in sorted(payloads):
        p = assets_dir / name
        p.write_bytes(payloads[name])
        h = hashlib.sha256(payloads[name]).hexdigest()
        sums_lines.append(f"{h}  {name}\n")
        expected[name] = f"sha256:{h}"
    sums_path = assets_dir / "SHA256SUMS"
    sums_bytes = "".join(sums_lines).encode("utf-8")
    sums_path.write_bytes(sums_bytes)
    expected["SHA256SUMS"] = "sha256:" + hashlib.sha256(sums_bytes).hexdigest()
    return assets_dir, root / "provenance.json", expected


def _make_full_repo_bundle(root: Path) -> tuple[Path, Path, dict[str, str]]:
    names = release.ocekavane_nazvy_priloh(REPO_ROOT) - {"SHA256SUMS"}
    payloads = {}
    for name in sorted(names):
        if name.endswith(".pdf"):
            payloads[name] = f"%PDF-1.4\n% {name}\n".encode("utf-8")
        else:
            payloads[name] = f"obsah {name}\n".encode("utf-8")
    return _make_bundle(root, payloads)


class PublikaceTest(unittest.TestCase):
    def setUp(self):
        self.tag = json.loads((REPO_ROOT / "nastroje/kanon.json").read_text(encoding="utf-8"))["release_tag"]
        self.repo = "Polarita/firemni-struktura"
        self.commit = "81b8d0a7e8afafac76f6d1020547a6cf19f283db"
        self.run_id = "49599900001"
        self.expected = {"a.pdf": "sha256:" + "a" * 64, "SHA256SUMS": "sha256:" + "b" * 64}
        self.draft = {"tag_name": self.tag, "id": 11, "author": {"login": "github-actions[bot]"}, "draft": True, "body": ""}
        self.uploaded = {"a.pdf": self.expected["a.pdf"]}
        self.remote_tag_sha = self.commit
        self.writes = []

    def gh(self, *args):
        if args[0] == "api":
            if f"repos/{self.repo}/commits/{self.tag}" in args:
                return self.remote_tag_sha + "\n"
            if "/assets?" in args[-1]:
                return json.dumps([[{"name": n, "digest": h, "state": "uploaded"} for n, h in self.uploaded.items()]])
            return json.dumps([[self.draft]])
        self.writes.append(args[:2])
        if args[:2] == ("release", "upload"):
            self.assertIn("balik/SHA256SUMS", args)
            self.assertNotIn("balik/a.pdf", args)
            self.uploaded.update(self.expected)
            raise subprocess.CalledProcessError(1, ["gh", "release", "upload"])
        if args[:2] == ("release", "edit"):
            self.draft["draft"] = False
            if "--notes-file" in args:
                self.draft["body"] = Path(args[args.index("--notes-file") + 1]).read_text(encoding="utf-8")
            return ""
        self.fail(args[:2])

    def dokonci(self, *, commit_sha=None):
        with patch.object(release, "gh", side_effect=self.gh):
            release.dokonci(self.repo, self.tag, Path("balik"), self.expected, expected_commit_sha=commit_sha)

    def test_navazani_po_chybejici_odpovedi(self):
        with self.assertRaises(subprocess.CalledProcessError):
            self.dokonci(commit_sha=self.commit)
        self.dokonci(commit_sha=self.commit)
        self.dokonci(commit_sha=self.commit)
        self.assertEqual(self.writes, [("release", "upload"), ("release", "edit")])

    def test_odlisne_zverejnene_prilohy(self):
        self.draft["draft"] = False
        with self.assertRaises(ValueError):
            self.dokonci(commit_sha=self.commit)
        self.assertEqual(self.writes, [])

    def test_zverejnene_vydani_od_jineho_autora_nebo_prerelease_odmitnuto(self):
        self.uploaded = dict(self.expected)
        self.draft["draft"] = False
        self.draft["author"] = {"login": "rucni-uzivatel"}
        with self.assertRaisesRegex(ValueError, "jiný vydavatel"):
            self.dokonci(commit_sha=self.commit)
        self.assertEqual(self.writes, [])

        self.draft["author"] = {"login": "github-actions[bot]"}
        self.draft["prerelease"] = True
        with self.assertRaisesRegex(ValueError, "prerelease"):
            self.dokonci(commit_sha=self.commit)
        self.assertEqual(self.writes, [])

    def test_neznama_priloha_konceptu(self):
        self.uploaded["jina.pdf"] = "sha256:" + "c" * 64
        with self.assertRaises(ValueError):
            self.dokonci(commit_sha=self.commit)
        self.assertEqual(self.writes, [])

    def test_posunuty_vzdaleny_tag_odmitne_bez_zapisu(self):
        self.remote_tag_sha = "00d069e2dd4499e42a3d1cca78ea4855f4a3c569"
        with self.assertRaisesRegex(ValueError, "ukazuje na"):
            self.dokonci(commit_sha=self.commit)
        self.assertEqual(self.writes, [])

    def test_prepare_a_publish_vyzaduje_uplnou_sadu_22_priloh_a_neprazdna_pdf(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            assets_dir, prov_path, expected = _make_full_repo_bundle(root)
            self.assertEqual(len(expected), 22)

            prov = release.sestav_provenance(
                assets_dir,
                repo=self.repo,
                tag=self.tag,
                commit_sha=self.commit,
                run_id=self.run_id,
                kanon_path=REPO_ROOT / "nastroje/kanon.json",
                repo_root=REPO_ROOT,
            )
            self.assertEqual(prov["asset_count"], 22)
            release.zapis_provenance(prov_path, prov)
            _, verified = release.over_archiv(
                assets_dir,
                prov_path,
                repo=self.repo,
                tag=self.tag,
                commit_sha=self.commit,
                run_id=self.run_id,
                repo_root=REPO_ROOT,
            )
            self.assertEqual(verified, expected)

            # Výpadek jednoho PDF (21 místo 22 souborů) i s přepočteným SHA256SUMS -> odmítnuto!
            partial_dir = root / "partial"
            partial_files = {
                p.name: p.read_bytes()
                for p in assets_dir.iterdir()
                if p.name not in ("SHA256SUMS", "07-predzalobni-vyzva.pdf")
            }
            p_assets, _, _ = _make_bundle(partial_dir, partial_files)
            with self.assertRaisesRegex(ValueError, "Sada příloh neodpovídá"):
                release.sestav_provenance(
                    p_assets,
                    repo=self.repo,
                    tag=self.tag,
                    commit_sha=self.commit,
                    run_id=self.run_id,
                    kanon_path=REPO_ROOT / "nastroje/kanon.json",
                )

            # Prázdné 0B PDF -> odmítnuto!
            empty_dir = root / "empty"
            empty_files = {p.name: p.read_bytes() for p in assets_dir.iterdir() if p.name != "SHA256SUMS"}
            empty_files["07-predzalobni-vyzva.pdf"] = b""
            e_assets, _, _ = _make_bundle(empty_dir, empty_files)
            with self.assertRaisesRegex(ValueError, "Prázdný soubor"):
                release.sestav_provenance(
                    e_assets,
                    repo=self.repo,
                    tag=self.tag,
                    commit_sha=self.commit,
                    run_id=self.run_id,
                    repo_root=REPO_ROOT,
                )

            # Neplatná hlavička PDF -> odmítnuto!
            corrupt_dir = root / "corrupt"
            corrupt_files = {p.name: p.read_bytes() for p in assets_dir.iterdir() if p.name != "SHA256SUMS"}
            corrupt_files["07-predzalobni-vyzva.pdf"] = b"<html>Chyba</html>"
            c_assets, _, _ = _make_bundle(corrupt_dir, corrupt_files)
            with self.assertRaisesRegex(ValueError, "Neplatná hlavička PDF"):
                release.sestav_provenance(
                    c_assets,
                    repo=self.repo,
                    tag=self.tag,
                    commit_sha=self.commit,
                    run_id=self.run_id,
                    repo_root=REPO_ROOT,
                )

    def test_prepare_a_publish_z_archivu_vcetne_popisu_a_opakovani_pokus_2(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            assets_dir, prov_path, expected = _make_full_repo_bundle(root)

            env_build = {
                "GITHUB_REPOSITORY": self.repo,
                "GITHUB_REF_NAME": self.tag,
                "GITHUB_SHA": self.commit,
                "GITHUB_RUN_ID": self.run_id,
                "GITHUB_RUN_ATTEMPT": "1",
                "GITHUB_WORKFLOW": "Vydání Polarity",
            }
            with patch.dict(os.environ, env_build, clear=False):
                release.main([
                    "--prepare", str(assets_dir),
                    "--provenance", str(prov_path),
                    "--kanon", str(REPO_ROOT / "nastroje/kanon.json"),
                    "--repo-root", str(REPO_ROOT),
                ])

            prov = json.loads(prov_path.read_text(encoding="utf-8"))
            self.assertEqual(prov["schema_version"], release.PROVENANCE_SCHEMA)
            self.assertEqual(prov["asset_count"], 22)
            self.assertEqual(prov["assets"], expected)

            state = {"release": None, "uploaded": {}, "writes": [], "fail_once": True}

            def fake_gh(*args):
                if args[0] == "api":
                    if f"repos/{self.repo}/commits/{self.tag}" in args:
                        return self.commit + "\n"
                    if "/assets?" in args[-1]:
                        return json.dumps([
                            [{"name": n, "digest": h, "state": "uploaded"} for n, h in state["uploaded"].items()]
                        ])
                    return json.dumps([[state["release"]] if state["release"] else []])
                state["writes"].append(args[:2])
                if args[:2] == ("release", "create"):
                    body = Path(args[args.index("--notes-file") + 1]).read_text(encoding="utf-8")
                    state["release"] = {
                        "tag_name": self.tag,
                        "id": 99,
                        "author": {"login": "github-actions[bot]"},
                        "draft": True,
                        "body": body,
                    }
                    return ""
                if args[:2] == ("release", "upload"):
                    for item in args[3:]:
                        if item in ("--clobber", "--repo", self.repo):
                            continue
                        p = Path(item)
                        if p.is_file():
                            state["uploaded"][p.name] = "sha256:" + hashlib.sha256(p.read_bytes()).hexdigest()
                    if state["fail_once"]:
                        state["fail_once"] = False
                        raise subprocess.CalledProcessError(1, ["gh", "release", "upload"])
                    return ""
                if args[:2] == ("release", "edit"):
                    state["release"]["draft"] = False
                    state["release"]["body"] = Path(args[args.index("--notes-file") + 1]).read_text(encoding="utf-8")
                    return ""
                self.fail(f"Nečekané volání gh: {args}")

            env_retry = dict(env_build, GITHUB_RUN_ATTEMPT="2")
            with patch.dict(os.environ, env_retry, clear=False), patch.object(release, "gh", side_effect=fake_gh):
                release.main([
                    "--publish", str(assets_dir),
                    "--provenance", str(prov_path),
                    "--repo-root", str(REPO_ROOT),
                ])

            self.assertFalse(state["release"]["draft"])
            self.assertEqual(len(state["uploaded"]), 22)
            self.assertEqual(state["uploaded"], expected)
            self.assertEqual(state["writes"], [("release", "create"), ("release", "upload"), ("release", "edit")])
            parsed_body = release.vytahni_provenance_z_popisu(state["release"]["body"])
            self.assertIsNotNone(parsed_body)
            self.assertEqual(parsed_body["commit_sha"], self.commit)
            self.assertEqual(parsed_body["build_run_id"], self.run_id)
            self.assertEqual(parsed_body["sha256sums_sha256"], prov["sha256sums_sha256"])

    def test_over_archiv_odmitne_vsechny_rozpory(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            assets_dir, prov_path, _ = _make_bundle(root)
            prov = release.sestav_provenance(
                assets_dir,
                repo=self.repo,
                tag=self.tag,
                commit_sha=self.commit,
                run_id=self.run_id,
                run_attempt="1",
            )
            release.zapis_provenance(prov_path, prov)

            _, verified = release.over_archiv(
                assets_dir, prov_path, repo=self.repo, tag=self.tag, commit_sha=self.commit, run_id=self.run_id, run_attempt="2"
            )
            self.assertEqual(len(verified), 3)

            with self.assertRaisesRegex(ValueError, "commit SHA"):
                release.over_archiv(assets_dir, prov_path, repo=self.repo, tag=self.tag, commit_sha="b" * 40, run_id=self.run_id)

            other_tag = TAG_PREFIX + "9.9"
            with self.assertRaisesRegex(ValueError, "tagu"):
                release.over_archiv(assets_dir, prov_path, repo=self.repo, tag=other_tag, commit_sha=self.commit, run_id=self.run_id)

            with self.assertRaisesRegex(ValueError, "run_id"):
                release.over_archiv(assets_dir, prov_path, repo=self.repo, tag=self.tag, commit_sha=self.commit, run_id="999999")

            with self.assertRaisesRegex(ValueError, "repozitáři"):
                release.over_archiv(assets_dir, prov_path, repo="jiny/repo", tag=self.tag, commit_sha=self.commit, run_id=self.run_id)

            (assets_dir / "konfigurator.html").write_bytes(b"PODVRZENO")
            with self.assertRaisesRegex(ValueError, "SHA256SUMS neodpovídá"):
                release.over_archiv(assets_dir, prov_path, repo=self.repo, tag=self.tag, commit_sha=self.commit, run_id=self.run_id)

    def test_neplatny_tag_a_symlink_v_archivu_odmitnuty(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            assets_dir, _, _ = _make_bundle(root)
            for bad_suffix in ("05.5", "5.05", "5.5.1", "5.4.1", "5"):
                with self.assertRaises(ValueError, msg=bad_suffix):
                    release.sestav_provenance(
                        assets_dir, repo=self.repo, tag=TAG_PREFIX + bad_suffix, commit_sha=self.commit, run_id=self.run_id
                    )
            with self.assertRaises(ValueError):
                release.sestav_provenance(assets_dir, repo=self.repo, tag="v5.5", commit_sha=self.commit, run_id=self.run_id)
            (assets_dir / "link.pdf").symlink_to(assets_dir / "konfigurator.html")
            with self.assertRaisesRegex(ValueError, "Neočekávaná položka"):
                release.spocitej_prilohy(assets_dir)


if __name__ == "__main__":
    unittest.main()
