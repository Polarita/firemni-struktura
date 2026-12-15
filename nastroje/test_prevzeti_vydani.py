"""Převzetí starší sady, nezávislé ověření původu sestavení (od 5.5) a offline kontrola."""
import io
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "nasazeni/test"))
import vydani

TAG_PREFIX = "Polarita-"


class _FakeResponse(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        self.close()
        return False


class PrevzetiVydani(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        self.target = self.base / "tisk"
        self.target.mkdir()
        self.commit = "a" * 40
        self.tag = json.loads(Path(__file__).with_name("kanon.json").read_bytes())["release_tag"]
        self.hashes = {}
        for name in sorted(vydani.DOKUMENTY | {"konfigurator.html", "manifesty-S1.zip", "formular.pdf"}):
            file = self.target / name
            payload = (b"%PDF-1.4\n" + name.encode()) if name.endswith(".pdf") else name.encode()
            file.write_bytes(payload)
            self.hashes[name] = vydani.otisk(file)
        manifest = self.target / "SHA256SUMS"
        manifest.write_text("".join(f"{h}  {name}\n" for name, h in self.hashes.items()))
        self.hashes[manifest.name] = vydani.otisk(manifest)
        self.provenance = {
            "schema_version": vydani.PROVENANCE_SCHEMA,
            "repository": vydani.REPO,
            "tag": self.tag,
            "commit_sha": self.commit,
            "build_run_id": "49516000001",
            "build_run_attempt": 1,
            "sha256sums_sha256": self.hashes["SHA256SUMS"],
            "asset_count": len(self.hashes),
        }

    def test_migrace_a_offline_kontrola(self):
        vydani.mistni_vydani(self.base, self.commit, None, self.hashes)
        self.assertFalse((self.base / "tisk-github.json").exists())
        self.assertIsNone(vydani.mistni_vydani(self.base, self.commit, self.tag))
        # Od 5.5 musí příjem odmítnout zápis bez provenance
        with self.assertRaises(ValueError):
            vydani.mistni_vydani(self.base, self.commit, self.tag, self.hashes)
        vydani.mistni_vydani(self.base, self.commit, self.tag, self.hashes, provenance=self.provenance)
        self.assertEqual(self.hashes, vydani.mistni_vydani(self.base, self.commit, self.tag))
        receipt = json.loads((self.base / "tisk-github.json").read_bytes())
        self.assertEqual(receipt["provenance"], self.provenance)
        with self.assertRaises(ValueError):
            vydani.mistni_vydani(self.base, "b" * 40, self.tag)
        with self.assertRaises(ValueError):
            vydani.mistni_vydani(self.base, self.commit, self.tag + ".1")

    def test_podvrzena_priloha_nebo_manifest(self):
        vydani.mistni_vydani(self.base, self.commit, self.tag, self.hashes, provenance=self.provenance)
        (self.target / "formular.pdf").write_text("změněný formulář")
        with self.assertRaises(ValueError):
            vydani.mistni_vydani(self.base, self.commit, self.tag)
        (self.target / "formular.pdf").write_bytes(b"%PDF-1.4\nformular.pdf")
        (self.target / "SHA256SUMS").write_text("")
        with self.assertRaises(ValueError):
            vydani.mistni_vydani(self.base, self.commit, self.tag)

    def test_zmena_sady_a_opakovane_prevzeti(self):
        vydani.mistni_vydani(self.base, self.commit, self.tag, self.hashes, provenance=self.provenance)
        receipt = self.base / "tisk-github.json"
        before = json.loads(receipt.read_bytes())
        with self.assertRaises(ValueError):
            vydani.mistni_vydani(
                self.base,
                self.commit,
                self.tag,
                self.hashes | {"formular.pdf": "b" * 64},
                provenance=self.provenance,
            )
        self.assertEqual(before, json.loads(receipt.read_bytes()))
        # Změna provenance u již převzatého vydání -> odmítnuto
        with self.assertRaises(ValueError):
            vydani.mistni_vydani(
                self.base,
                self.commit,
                self.tag,
                self.hashes,
                provenance=self.provenance | {"build_run_id": "999999999"},
            )
        (self.target / "neocekavany.pdf").touch()
        with self.assertRaises(ValueError):
            vydani.mistni_vydani(self.base, self.commit, self.tag)

    def test_nedokonceny_prijem_nevytvori_potvrzeni(self):
        (self.target / "formular.pdf").unlink()
        with self.assertRaises(ValueError):
            vydani.mistni_vydani(self.base, self.commit, self.tag, self.hashes, provenance=self.provenance)
        self.assertFalse((self.base / "tisk-github.json").exists())

    def test_stara_evidence_54_zustava_citelna_bez_falesneho_dukazu(self):
        legacy_tag = TAG_PREFIX + "5.4"
        self.assertFalse(vydani.vyzaduje_provenance(legacy_tag))
        vydani.mistni_vydani(self.base, self.commit, legacy_tag, self.hashes)
        stored = json.loads((self.base / "tisk-github.json").read_bytes())
        self.assertNotIn("provenance", stored)
        self.assertEqual(vydani.mistni_vydani(self.base, self.commit, legacy_tag), self.hashes)

    def test_stahni_overi_puvod_behu_a_odmitne_presunuty_tag_ci_odlisny_otisk(self):
        names = set(self.hashes)
        file_bytes = {name: (self.target / name).read_bytes() for name in names}
        body_ok = (
            f"Ověřené vydání {self.tag}\n\n"
            f"{vydani.PROVENANCE_MARKER_START}\n"
            f"{json.dumps(self.provenance, sort_keys=True)}\n"
            f"{vydani.PROVENANCE_MARKER_END}\n"
        )

        def make_urlopen(
            *,
            tag_commit=None,
            release_body=body_ok,
            release_author="github-actions[bot]",
            run_head_sha=None,
            run_head_branch=None,
            run_status="completed",
            run_conclusion="success",
            build_success=True,
            build_attempt_in_jobs=1,
            publish_conclusion_latest="success",
        ):
            eff_tag_commit = tag_commit or self.commit
            eff_run_sha = run_head_sha or self.commit
            eff_run_branch = run_head_branch or self.tag
            assets_api = [
                {
                    "name": name,
                    "digest": f"sha256:{digest}",
                    "size": len(file_bytes[name]),
                    "browser_download_url": f"https://github.com/{vydani.REPO}/releases/download/{self.tag}/{name}",
                }
                for name, digest in sorted(self.hashes.items())
            ]
            release_api = {
                "tag_name": self.tag,
                "draft": False,
                "prerelease": False,
                "author": {"login": release_author},
                "body": release_body,
                "assets": assets_api,
            }
            run_api = {
                "id": int(self.provenance["build_run_id"]),
                "head_sha": eff_run_sha,
                "head_branch": eff_run_branch,
                "event": "push",
                "status": run_status,
                "conclusion": run_conclusion,
                "path": ".github/workflows/vydani.yml",
            }
            jobs_api = {
                "jobs": [
                    {
                        "id": 1001,
                        "name": "sestaveni",
                        "run_attempt": build_attempt_in_jobs,
                        "status": "completed",
                        "conclusion": "success" if build_success else "failure",
                        "steps": [{
                            "name": "Archivovat ověřené sestavení před publikací",
                            "conclusion": "success" if build_success else "skipped",
                        }],
                    },
                    {"id": 1002, "name": "zverejneni", "run_attempt": 1, "status": "completed", "conclusion": "failure", "steps": []},
                    {"id": 2002, "name": "zverejneni", "run_attempt": 2, "status": "completed", "conclusion": publish_conclusion_latest, "steps": []},
                ]
            }

            def fake_urlopen(url, timeout=45):
                if url == f"https://api.github.com/repos/{vydani.REPO}/commits/{self.tag}":
                    return _FakeResponse(json.dumps({"sha": eff_tag_commit}).encode("utf-8"))
                if url == f"https://api.github.com/repos/{vydani.REPO}/releases/tags/{self.tag}":
                    return _FakeResponse(json.dumps(release_api).encode("utf-8"))
                if url == f"https://api.github.com/repos/{vydani.REPO}/actions/runs/{self.provenance['build_run_id']}":
                    return _FakeResponse(json.dumps(run_api).encode("utf-8"))
                if f"/actions/runs/{self.provenance['build_run_id']}/jobs?" in url:
                    return _FakeResponse(json.dumps(jobs_api).encode("utf-8"))
                prefix = f"https://github.com/{vydani.REPO}/releases/download/{self.tag}/"
                if url.startswith(prefix):
                    fname = url[len(prefix):]
                    return _FakeResponse(file_bytes[fname])
                raise AssertionError(f"Nečekané URL: {url}")

            return fake_urlopen

        # 1. Platné převzetí (build pokus 1, opakovaná publikace pokus 2) + opakování na čerstvé složce
        for _ in range(2):
            with TemporaryDirectory() as dl:
                with patch.object(vydani, "urlopen", side_effect=make_urlopen()):
                    got_hashes, got_prov = vydani.stahni(self.commit, self.tag, names, Path(dl), vrat_provenance=True)
                self.assertEqual(got_hashes, self.hashes)
                self.assertEqual(got_prov, self.provenance)

        # 2. Přesunutý tag (běh patřil starému commitu 00d069e2..., tag ukazuje na self.commit) -> odmítnuto
        old_commit = "00d069e2dd4499e42a3d1cca78ea4855f4a3c569"
        with TemporaryDirectory() as dl:
            with patch.object(vydani, "urlopen", side_effect=make_urlopen(run_head_sha=old_commit)):
                with self.assertRaisesRegex(ValueError, "úspěšnému vydání"):
                    vydani.stahni(self.commit, self.tag, names, Path(dl))

        # 3. Odlišný otisk SHA256SUMS v popisu vydání -> odmítnuto
        bad_prov = self.provenance | {"sha256sums_sha256": "0" * 64}
        bad_body = f"{vydani.PROVENANCE_MARKER_START}\n{json.dumps(bad_prov)}\n{vydani.PROVENANCE_MARKER_END}\n"
        with TemporaryDirectory() as dl:
            with patch.object(vydani, "urlopen", side_effect=make_urlopen(release_body=bad_body)):
                with self.assertRaisesRegex(ValueError, "SHA256SUMS"):
                    vydani.stahni(self.commit, self.tag, names, Path(dl))

        # 4. Chybějící záznam původu v popisu vydání 5.5 -> odmítnuto
        with TemporaryDirectory() as dl:
            with patch.object(vydani, "urlopen", side_effect=make_urlopen(release_body="Jen lidský text bez záznamu")):
                with self.assertRaisesRegex(ValueError, "záznam původu"):
                    vydani.stahni(self.commit, self.tag, names, Path(dl))

        # 5. Neúspěšné sestavení v běhu -> odmítnuto
        with TemporaryDirectory() as dl:
            with patch.object(vydani, "urlopen", side_effect=make_urlopen(build_success=False)):
                with self.assertRaisesRegex(ValueError, "archivované sestavení"):
                    vydani.stahni(self.commit, self.tag, names, Path(dl))

        # 6. Nesoulad build_run_attempt (sestaveni bylo v pokusu 1, popis tvrdí pokus 2) -> odmítnuto
        wrong_attempt_prov = self.provenance | {"build_run_attempt": 2}
        wrong_attempt_body = f"{vydani.PROVENANCE_MARKER_START}\n{json.dumps(wrong_attempt_prov)}\n{vydani.PROVENANCE_MARKER_END}\n"
        with TemporaryDirectory() as dl:
            with patch.object(vydani, "urlopen", side_effect=make_urlopen(release_body=wrong_attempt_body, build_attempt_in_jobs=1)):
                with self.assertRaisesRegex(ValueError, "uvedený pokus vydání"):
                    vydani.stahni(self.commit, self.tag, names, Path(dl))

        # 7. Finální běh skončil failure -> odmítnuto
        with TemporaryDirectory() as dl:
            with patch.object(vydani, "urlopen", side_effect=make_urlopen(run_conclusion="failure")):
                with self.assertRaisesRegex(ValueError, "úspěšnému vydání"):
                    vydani.stahni(self.commit, self.tag, names, Path(dl))

        # 8. Nejnovější úloha zverejneni skončila failure -> odmítnuto
        with TemporaryDirectory() as dl:
            with patch.object(vydani, "urlopen", side_effect=make_urlopen(publish_conclusion_latest="failure")):
                with self.assertRaisesRegex(ValueError, "zverejneni"):
                    vydani.stahni(self.commit, self.tag, names, Path(dl))


if __name__ == "__main__":
    unittest.main()
