#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Akceptační testy pro auditní opravy webu a e-shopu (N08, llms.txt, N09, N10).

Čistý Python 3.10+ (standardní knihovna). Pokud je v systému k dispozici `node`,
spouští také `node --check` a přímé běhové testy `nakup.js` ve VM sandboxu.
"""

from __future__ import annotations

import json
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
WEB_DIR = ROOT / "nasazeni" / "test" / "web"
INSTALACE_SH = WEB_DIR / "instalace.sh"
OVER_PY = WEB_DIR / "over.py"
NAKUP_JS = WEB_DIR / "public" / "obchod" / "nakup.js"
PUBLIC_LLMS = WEB_DIR / "public" / "llms.txt"
DYNAMIC_LLMS_TS = WEB_DIR / "src" / "pages" / "llms.txt.ts"
S3_DIR = ROOT / "balicky" / "S3-konfigurator-a-tarify"


def _find_node() -> str | None:
    found = shutil.which("node")
    if found:
        return found
    candidate = Path("/srv/polarita/infra/paperclip-test/distribuce/node-v24.22.3-linux-x64/bin/node")
    if candidate.is_file():
        return str(candidate)
    return None


NODE_BIN = _find_node()


def _load_approved_price_list() -> dict:
    if str(S3_DIR) not in sys.path:
        sys.path.insert(0, str(S3_DIR))
    from pricing import load_price_list, public_price_list  # type: ignore

    data = public_price_list(load_price_list())
    if not data["meta"]["approved"]:
        raise AssertionError("Schválený ceník S3 musí mít meta.approved=True.")
    return data


def _build_valid_astro_dist(dist_dir: Path, ceny: dict, base: str = "/") -> list[str]:
    """Vytvoří kompletní 31souborový výstup Astro odpovídající všem kontrolám over.py."""
    base = base if base.endswith("/") else base + "/"
    services_ld = [
        {
            "@type": "Service",
            "name": tariff["label"],
            "offers": {"price": tariff["base_monthly_per_object_hellers"] / 100},
        }
        for tariff in ceny["mrr_tariffs"]
    ]
    visible_tariffs = " ".join(
        f"{t['label']} {format(t['base_monthly_per_object_hellers'] / 100, ',.0f').replace(',', ' ')} Kč"
        for t in ceny["mrr_tariffs"]
    )
    home_graph = {
        "@graph": [
            {"@type": "Organization", "name": "Polarita s.r.o."},
            {"@type": "LocalBusiness", "name": "Polarita s.r.o."},
            *services_ld,
        ]
    }
    transfer_graph = {
        "@graph": [
            {
                "@type": "FAQPage",
                "mainEntity": [
                    {"@type": "Question", "name": "Jak předat šanony?"},
                    {"@type": "Question", "name": "Jak dlouho to trvá?"},
                ],
            }
        ]
    }
    faq_graph = {
        "@graph": [
            {
                "@type": "FAQPage",
                "mainEntity": [{"@type": "Question", "name": f"Otázka {i}?"} for i in range(1, 13)],
            }
        ]
    }
    article_graph = {"@graph": [{"@type": "Article", "headline": "Odborný článek"}]}

    def page_html(body: str, ld: dict | None = None) -> str:
        schema = (
            f'<script type="application/ld+json">{json.dumps(ld, ensure_ascii=False)}</script>'
            if ld is not None
            else ""
        )
        return (
            '<!doctype html><html lang="cs"><head>'
            '<meta name="robots" content="index,follow">'
            f'<link rel="icon" type="image/jpeg" href="{base}brand/polarita-logo.jpg">'
            f'<script src="{base}souhlas.js" defer></script>'
            f"{schema}</head><body>"
            f'<header><img src="{base}brand/polarita-logo.jpg" alt="Polarita s.r.o.">'
            f'<nav><a href="{base}akademie/">Akademie</a></nav></header>'
            f"{body}"
            f'<footer><img src="{base}brand/polarita-logo.jpg" alt="Polarita s.r.o."></footer>'
            "</body></html>"
        )

    files: dict[str, str | bytes] = {
        "index.html": page_html(
            f'<a href="{base}kalkulacka-svj/">Kalkulačka</a>'
            f'<a href="{base}sluzby/#pausaly">Paušály</a>'
            f'<a href="{base}prevzeti-sanonu/">Převzetí</a>'
            f'<a href="{base}sluzby/">Služby</a>'
            f'<a href="{base}akademie/">Vybrat kurz</a>'
            f'<a href="{base}faq/">FAQ</a>'
            f'<a href="{base}clanky/">Články</a>'
            f"<p>{visible_tariffs}</p>",
            home_graph,
        ),
        "sluzby/index.html": page_html('<h1 id="pausaly">Služby</h1>'),
        "projekce-a-revize/index.html": page_html("<h1>Projekce a revize</h1>"),
        "rozvadece/index.html": page_html("<h1>Rozváděče</h1>"),
        "elektromobilita-dlm/index.html": page_html("<h1>Elektromobilita</h1>"),
        "akademie/index.html": page_html(
            "<h1>Akademie</h1>"
            f'<a href="{base}akademie/poucena/">Poučená</a>'
            f'<a href="{base}akademie/elektrotechnik-e2a/">E2A</a>'
            f'<a href="{base}akademie/vedouci-elektrotechnik/">Vedoucí</a>'
            f'<a href="{base}akademie/trenazer-rt/">Trenažér</a>'
        ),
        "akademie/poucena/index.html": page_html(
            f'<h1>Osoba poučená</h1><a href="{base}obchod/?kurz=AKAD-POUCENA&amp;pridat=1">Objednat</a>'
        ),
        "akademie/elektrotechnik-e2a/index.html": page_html(
            f'<h1>Elektrotechnik (E2A)</h1><a href="{base}obchod/?kurz=AKAD-E2A-ELEKTRO&amp;pridat=1">Objednat</a>'
        ),
        "akademie/vedouci-elektrotechnik/index.html": page_html(
            f'<h1>Vedoucí elektrotechnik (E2A)</h1><a href="{base}obchod/?kurz=AKAD-E2A-VEDOUCI&amp;pridat=1">Objednat</a>'
        ),
        "akademie/trenazer-rt/index.html": page_html(
            f'<h1>Trenažér RT</h1><a href="{base}obchod/?kurz=AKAD-TRENAZER-RT&amp;pridat=1">Objednat</a>'
        ),
        "o-nas/index.html": page_html("<h1>O nás</h1>"),
        "faq/index.html": page_html("<h1>FAQ</h1>", faq_graph),
        "clanky/index.html": page_html("<h1>Články</h1>"),
        "clanky/wallboxy-svj-dlm/index.html": page_html("<h1>Wallboxy</h1>", article_graph),
        "clanky/revize-svj-odpovednost/index.html": page_html("<h1>Revize SVJ</h1>", article_graph),
        "prevzeti-sanonu/index.html": page_html(
            '<a href="https://firma.polarita.cz/spisy">Spisy</a>',
            transfer_graph,
        ),
        "kalkulacka-svj/index.html": page_html(
            f'<h1>Model roční úspory</h1><form method="post" action="{base}kalkulacka-svj/"></form>'
            '<script data-polarita-calculator="svj">/* svj */</script>'
        ),
        "obchod/index.html": (
            '<!doctype html><html lang="cs"><head>'
            f'<link rel="icon" type="image/jpeg" href="{base}brand/polarita-logo.jpg">'
            '<script src="./nakup.js?v=20261211f1" defer></script>'
            '</head><body>'
            f'<img src="{base}brand/polarita-logo.jpg" alt="Polarita s.r.o.">'
            '<button id="odeslat">Objednat s povinností platby</button></body></html>'
        ),
        "obchod/nakup.js": NAKUP_JS.read_text(encoding="utf-8"),
        "obchod/katalog.json": (WEB_DIR / "public" / "obchod" / "katalog.json").read_text(encoding="utf-8"),
        "llms.txt": PUBLIC_LLMS.read_text(encoding="utf-8"),
        "llms-full.txt": (WEB_DIR / "public" / "llms-full.txt").read_text(encoding="utf-8"),
        "sitemap.xml": (WEB_DIR / "public" / "sitemap.xml").read_text(encoding="utf-8"),
        "robots.txt": (WEB_DIR / "public" / "robots.txt").read_text(encoding="utf-8"),
        "souhlas.js": (WEB_DIR / "public" / "souhlas.js").read_text(encoding="utf-8"),
        "reklama-test.js": (WEB_DIR / "public" / "reklama-test.js").read_text(encoding="utf-8"),
    }
    for logo_name in (
        "polarita-logo.jpg",
        "polarita-logo-stinovane.jpg",
        "polarita-logo-bw.jpg",
        "polarita-logo-bw-stinovane.jpg",
        "polarita-logo-ohen.jpg",
    ):
        files[f"brand/{logo_name}"] = (WEB_DIR / "public" / "brand" / logo_name).read_bytes()

    for rel_path, content in files.items():
        target = dist_dir / rel_path
        target.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(content, bytes):
            target.write_bytes(content)
        else:
            target.write_text(content, encoding="utf-8")
    return sorted(files)


def _extract_js_function(source: str, func_name: str) -> str:
    """Extrahuje tělo jedné JS funkce pomocí hlídání vnořených složených závorek."""
    match = re.search(rf"(?:async\s+)?function\s+{re.escape(func_name)}\s*\(", source)
    if not match:
        raise AssertionError(f"Funkce `{func_name}` nebyla v nakup.js nalezena.")
    brace_start = source.find("{", match.end())
    if brace_start < 0:
        raise AssertionError(f"Funkce `{func_name}` nemá otevírací složenou závorku.")
    depth = 0
    in_str: str | None = None
    escaped = False
    for idx in range(brace_start, len(source)):
        ch = source[idx]
        if in_str is not None:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == in_str:
                in_str = None
            continue
        if ch in ('"', "'", "`"):
            in_str = ch
        elif ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return source[match.start() : idx + 1]
    raise AssertionError(f"Funkce `{func_name}` nemá vyvážené složené závorky.")


class TestN08WebInstallerAndLlms(unittest.TestCase):
    """N08 + sjednocení llms.txt: kompletní kopie dist/, staging over.py, atomické přepnutí."""

    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.tmp = Path(self.tmpdir.name)
        self.ceny = _load_approved_price_list()

    def tearDown(self) -> None:
        self.tmpdir.cleanup()

    def _run_bash(self, script: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["bash", "-euo", "pipefail", "-c", script],
            capture_output=True,
            text=True,
            check=False,
        )

    def test_instalace_sh_bash_syntax_ok(self) -> None:
        proc = subprocess.run(
            ["bash", "-n", str(INSTALACE_SH)],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)

    def test_single_llms_txt_source_without_astro_collision(self) -> None:
        self.assertTrue(PUBLIC_LLMS.is_file(), "Autoritativní public/llms.txt musí existovat.")
        self.assertFalse(
            DYNAMIC_LLMS_TS.exists(),
            "Duplicitní src/pages/llms.txt.ts nesmí existovat (kolize s public/llms.txt v Astro).",
        )
        llms_text = PUBLIC_LLMS.read_text(encoding="utf-8")
        self.assertIn("/prevzeti-sanonu/", llms_text)
        self.assertIn("14180324", llms_text)
        self.assertIn("llms-full.txt", llms_text)
        self.assertNotIn("Praha / Česká republika", llms_text)

    def test_stage_copies_full_dist_verifies_and_switches_current_atomically(self) -> None:
        out_dir = self.tmp / "astro_out"
        prep_dir = self.tmp / "prep"
        apps_dir = self.tmp / "apps"
        (prep_dir / "src").mkdir(parents=True)
        (prep_dir / "src" / "cenik-verejny.json").write_text(
            json.dumps(self.ceny, ensure_ascii=False),
            encoding="utf-8",
        )
        expected_files = _build_valid_astro_dist(out_dir, self.ceny)
        self.assertEqual(len(expected_files), 31)

        rev = "a" * 64
        script = f"""
        export PYTHON_BIN="{sys.executable}"
        source "{INSTALACE_SH}"
        stage_and_verify_release "{out_dir}" "{prep_dir}" "{apps_dir}" "{rev}" "{OVER_PY}"
        switch_current_symlink "{apps_dir}" "{rev}" "{OVER_PY}"
        """
        proc = self._run_bash(script)
        self.assertEqual(proc.returncode, 0, proc.stdout + "\n" + proc.stderr)

        release_dist = apps_dir / "releases" / rev / "dist"
        actual_files = sorted(
            p.relative_to(release_dist).as_posix()
            for p in release_dist.rglob("*")
            if p.is_file()
        )
        self.assertEqual(actual_files, expected_files)
        self.assertTrue((apps_dir / "current").is_symlink())
        self.assertEqual((apps_dir / "current").readlink(), Path(f"releases/{rev}"))
        # Žádné opuštěné staging adresáře release-* po dokončení
        leftovers = list((apps_dir / "releases").glob("release-*"))
        self.assertEqual(leftovers, [])

        # Opakované nasazení stejné revize musí rovněž čistě projít
        proc_repeat = self._run_bash(script)
        self.assertEqual(proc_repeat.returncode, 0, proc_repeat.stdout + "\n" + proc_repeat.stderr)
        self.assertEqual((apps_dir / "current").readlink(), Path(f"releases/{rev}"))

    def test_over_py_failure_aborts_without_touching_current_symlink(self) -> None:
        good_out = self.tmp / "good_out"
        bad_out = self.tmp / "bad_out"
        prep_dir = self.tmp / "prep"
        apps_dir = self.tmp / "apps"
        (prep_dir / "src").mkdir(parents=True)
        (prep_dir / "src" / "cenik-verejny.json").write_text(
            json.dumps(self.ceny, ensure_ascii=False),
            encoding="utf-8",
        )
        _build_valid_astro_dist(good_out, self.ceny)
        _build_valid_astro_dist(bad_out, self.ceny)
        # Reprodukce chyby N08: chybí akademie/index.html a sitemap.xml
        (bad_out / "akademie" / "index.html").unlink()
        (bad_out / "sitemap.xml").unlink()

        rev_good = "1" * 64
        rev_bad = "2" * 64
        setup_good = f"""
        export PYTHON_BIN="{sys.executable}"
        source "{INSTALACE_SH}"
        stage_and_verify_release "{good_out}" "{prep_dir}" "{apps_dir}" "{rev_good}" "{OVER_PY}"
        switch_current_symlink "{apps_dir}" "{rev_good}" "{OVER_PY}"
        """
        proc_good = self._run_bash(setup_good)
        self.assertEqual(proc_good.returncode, 0, proc_good.stderr)
        self.assertEqual((apps_dir / "current").readlink(), Path(f"releases/{rev_good}"))

        attempt_bad = f"""
        export PYTHON_BIN="{sys.executable}"
        source "{INSTALACE_SH}"
        stage_and_verify_release "{bad_out}" "{prep_dir}" "{apps_dir}" "{rev_bad}" "{OVER_PY}"
        switch_current_symlink "{apps_dir}" "{rev_bad}" "{OVER_PY}"
        """
        proc_bad = self._run_bash(attempt_bad)
        self.assertNotEqual(proc_bad.returncode, 0, "Neúplný výstup musí selhat v over.py.")
        self.assertFalse((apps_dir / "releases" / rev_bad).exists())
        self.assertEqual(list((apps_dir / "releases").glob("release-*")), [])
        # Odkaz current nesmí být po selhání dotčen
        self.assertEqual((apps_dir / "current").readlink(), Path(f"releases/{rev_good}"))

    def test_switch_current_symlink_refuses_corrupted_release(self) -> None:
        good_out = self.tmp / "good_out"
        prep_dir = self.tmp / "prep"
        apps_dir = self.tmp / "apps"
        (prep_dir / "src").mkdir(parents=True)
        (prep_dir / "src" / "cenik-verejny.json").write_text(
            json.dumps(self.ceny, ensure_ascii=False),
            encoding="utf-8",
        )
        _build_valid_astro_dist(good_out, self.ceny)

        rev_good = "3" * 64
        rev_broken = "4" * 64
        proc_good = self._run_bash(
            f"""
            export PYTHON_BIN="{sys.executable}"
            source "{INSTALACE_SH}"
            stage_and_verify_release "{good_out}" "{prep_dir}" "{apps_dir}" "{rev_good}" "{OVER_PY}"
            switch_current_symlink "{apps_dir}" "{rev_good}" "{OVER_PY}"
            """
        )
        self.assertEqual(proc_good.returncode, 0, proc_good.stderr)

        # Vytvoř poškozený adresář vydání pouze s 1 souborem
        broken_dist = apps_dir / "releases" / rev_broken / "dist"
        broken_dist.mkdir(parents=True)
        (broken_dist / "index.html").write_text("<html></html>", encoding="utf-8")
        (apps_dir / "releases" / rev_broken / "src").mkdir(parents=True)
        (apps_dir / "releases" / rev_broken / "src" / "cenik-verejny.json").write_text(
            json.dumps(self.ceny, ensure_ascii=False),
            encoding="utf-8",
        )

        proc_switch = self._run_bash(
            f"""
            export PYTHON_BIN="{sys.executable}"
            source "{INSTALACE_SH}"
            switch_current_symlink "{apps_dir}" "{rev_broken}" "{OVER_PY}"
            """
        )
        self.assertNotEqual(proc_switch.returncode, 0)
        self.assertEqual((apps_dir / "current").readlink(), Path(f"releases/{rev_good}"))

    def test_x12_stage_and_verify_release_directly_returns_nonzero_on_incomplete_bundle(self) -> None:
        """X12: Pomocná funkce stage_and_verify_release sama musí vrátit nenulový kód (bez ztráty $? po negaci !) a ponechat current nedotčený."""
        good_out = self.tmp / "good_out"
        bad_out = self.tmp / "bad_out"
        prep_dir = self.tmp / "prep"
        apps_dir = self.tmp / "apps"
        (prep_dir / "src").mkdir(parents=True)
        (prep_dir / "src" / "cenik-verejny.json").write_text(
            json.dumps(self.ceny, ensure_ascii=False),
            encoding="utf-8",
        )
        _build_valid_astro_dist(good_out, self.ceny)
        _build_valid_astro_dist(bad_out, self.ceny)
        # Úmyslně neúplný balík: odeber akademie/index.html a sluzby/index.html.
        (bad_out / "akademie" / "index.html").unlink()
        (bad_out / "sluzby" / "index.html").unlink()

        rev_good = "5" * 64
        rev_bad = "6" * 64
        proc_good = self._run_bash(
            f"""
            export PYTHON_BIN="{sys.executable}"
            source "{INSTALACE_SH}"
            stage_and_verify_release "{good_out}" "{prep_dir}" "{apps_dir}" "{rev_good}" "{OVER_PY}"
            switch_current_symlink "{apps_dir}" "{rev_good}" "{OVER_PY}"
            """
        )
        self.assertEqual(proc_good.returncode, 0, proc_good.stderr)
        self.assertEqual((apps_dir / "current").readlink(), Path(f"releases/{rev_good}"))

        # Spusť samotnou pomocnou funkci stage_and_verify_release (BEZ switch_current_symlink) a zachyť její přesný návratový kód!
        proc_stage_only = self._run_bash(
            f"""
            export PYTHON_BIN="{sys.executable}"
            source "{INSTALACE_SH}"
            rc=0
            stage_and_verify_release "{bad_out}" "{prep_dir}" "{apps_dir}" "{rev_bad}" "{OVER_PY}" || rc=$?
            echo "STAGE_RC=$rc"
            exit "$rc"
            """
        )
        self.assertNotEqual(
            proc_stage_only.returncode,
            0,
            f"stage_and_verify_release nesmí vrátit 0 pro neúplný balík! stdout={proc_stage_only.stdout!r} stderr={proc_stage_only.stderr!r}",
        )
        self.assertNotIn("STAGE_RC=0", proc_stage_only.stdout)
        self.assertFalse((apps_dir / "releases" / rev_bad).exists())
        self.assertEqual(list((apps_dir / "releases").glob("release-*")), [])
        self.assertEqual((apps_dir / "current").readlink(), Path(f"releases/{rev_good}"))


class TestN09N10EshopNakupJs(unittest.TestCase):
    """N09 (prázdný e-mail kupujícího) a N10 (zachování cart ID při přechodné chybě)."""

    def setUp(self) -> None:
        self.js_src = NAKUP_JS.read_text(encoding="utf-8")

    def test_nakup_js_strict_mode_and_balanced_delimiters(self) -> None:
        self.assertTrue(self.js_src.startswith('"use strict";'))
        if NODE_BIN:
            proc = subprocess.run(
                [NODE_BIN, "--check", str(NAKUP_JS)],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)

        # Kontrola vyváženosti závorek mimo řetězce a komentáře (běží i bez Node)
        pairs = {"(": ")", "[": "]", "{": "}"}
        closers = set(pairs.values())
        stack: list[str] = []
        i = 0
        n = len(self.js_src)
        while i < n:
            ch = self.js_src[i]
            nxt = self.js_src[i + 1] if i + 1 < n else ""
            if ch == "/" and nxt == "/":
                nl = self.js_src.find("\n", i)
                i = n if nl < 0 else nl + 1
                continue
            if ch == "/" and nxt == "*":
                end = self.js_src.find("*/", i + 2)
                self.assertNotEqual(end, -1, "Neukončený blokový komentář v nakup.js.")
                i = end + 2
                continue
            if ch in ('"', "'", "`"):
                quote = ch
                i += 1
                while i < n:
                    if self.js_src[i] == "\\":
                        i += 2
                        continue
                    if self.js_src[i] == quote:
                        i += 1
                        break
                    i += 1
                continue
            if ch in pairs:
                stack.append(pairs[ch])
            elif ch in closers:
                self.assertTrue(stack, f"Přebytečná uzavírací závorka `{ch}` v nakup.js.")
                self.assertEqual(stack.pop(), ch, f"Nesouhlasící závorka `{ch}` v nakup.js.")
            i += 1
        self.assertEqual(stack, [], f"Neuzavřené závorky v nakup.js: {stack}")

    def test_n09_never_prefills_corporate_email_and_requires_buyer_email(self) -> None:
        add_fn = _extract_js_function(self.js_src, "addToCart")
        render_fn = _extract_js_function(self.js_src, "renderCart")
        checkout_fn = _extract_js_function(self.js_src, "checkout")

        # addToCart nesmí nikdy doplňovat firemní e-mail jako výchozí hodnotu
        self.assertNotIn("objednavka@polarita.cz", add_fn)
        self.assertIn("isValidBuyerEmail", add_fn)

        # renderCart nesmí nikdy předvyplnit zakázaný firemní e-mail
        self.assertIn("isForbiddenDefaultEmail", render_fn)
        self.assertIn("isValidBuyerEmail(cart.email)", render_fn)

        # checkout musí odmítnout prázdný, neplatný i firemní e-mail
        self.assertIn("if (!email)", checkout_fn)
        self.assertIn("isForbiddenDefaultEmail(email)", checkout_fn)
        self.assertIn("isValidBuyerEmail(email)", checkout_fn)
        self.assertIn("err.validation = true", checkout_fn)

    def test_n10_preserves_cart_id_on_transient_error_and_clears_only_on_404_410(self) -> None:
        gone_fn = _extract_js_function(self.js_src, "isCartPermanentlyGoneError")
        sync_fn = _extract_js_function(self.js_src, "syncCart")
        add_fn = _extract_js_function(self.js_src, "addToCart")

        self.assertIn("status === 404 || status === 410", gone_fn)
        self.assertIn("completed cart", gone_fn)
        self.assertIn("if (isCartPermanentlyGoneError(err))", sync_fn)
        self.assertIn("throw retryErr", sync_fn)
        # addToCart smí vypsat zprávu o přidání až po potvrzeném syncCart()
        synced_pos = add_fn.find("const synced = await syncCart()")
        guard_pos = add_fn.find("if (!synced || !synced.id)")
        banner_pos = add_fn.find("byl přidán do košíku.")
        self.assertGreater(synced_pos, -1)
        self.assertGreater(guard_pos, synced_pos)
        self.assertGreater(banner_pos, guard_pos)

    @unittest.skipUnless(NODE_BIN is not None, "node runtime není na tomto hostiteli nainstalován")
    def test_node_runtime_behavioral_n09_and_n10(self) -> None:
        harness = r"""
const assert = require("assert");
const fs = require("fs");
const vm = require("vm");

const code = fs.readFileSync(process.argv[1], "utf8");

function createHarness(fetchImpl) {
    const storeMap = new Map();
    const elements = new Map();
    function makeEl(id, tag) {
        const node = {
            id: id || "",
            tagName: (tag || "div").toUpperCase(),
            textContent: "",
            value: "",
            placeholder: "",
            hidden: false,
            disabled: false,
            type: "",
            className: "",
            dataset: {},
            children: [],
            listeners: {},
            attrs: {},
            focused: false,
            scrolled: false,
            appendChild(child) { this.children.push(child); return child; },
            addEventListener(evt, fn) { (this.listeners[evt] = this.listeners[evt] || []).push(fn); },
            setAttribute(k, v) { this.attrs[k] = String(v); },
            focus() { this.focused = true; },
            scrollIntoView() { this.scrolled = true; },
        };
        if (id) elements.set(id, node);
        return node;
    }
    [
        "katalog", "katalog-seznam", "kosik", "kosik-polozky", "doprava", "celkem",
        "zakaznik-email", "zakaznik-jmeno", "odeslat", "odeslat-chyba", "odeslat-stav",
        "potvrzeno", "doklad", "novy", "opakovat", "stav"
    ].forEach((id) => makeEl(id));

    const sandbox = {
        console,
        Intl,
        URLSearchParams,
        Set,
        Map,
        Error,
        Number,
        String,
        Array,
        Object,
        JSON,
        sessionStorage: {
            getItem(k) { return storeMap.has(k) ? storeMap.get(k) : null; },
            setItem(k, v) { storeMap.set(k, String(v)); },
            removeItem(k) { storeMap.delete(k); },
        },
        document: {
            getElementById(id) { return elements.get(id) || null; },
            createElement(tag) { return makeEl("", tag); },
            querySelectorAll() { return []; },
        },
        fetch: fetchImpl,
    };
    vm.createContext(sandbox);
    // Spusť kód bez automatického load() při inicializaci (odeslat existuje až po načtení funkcí)
    const savedOdeslat = elements.get("odeslat");
    elements.delete("odeslat");
    vm.runInContext(code, sandbox);
    elements.set("odeslat", savedOdeslat);
    vm.runInContext('config = { publishable: "pk_test", region_id: "reg_cz" };', sandbox);
    return { sandbox, elements, storeMap };
}

(async () => {
    // --- N09: První přidání do košíku nesmí poslat ani předvyplnit objednavka@polarita.cz ---
    const requests = [];
    const h1 = createHarness(async (url, opts) => {
        requests.push({ url, method: (opts && opts.method) || "GET", body: opts && opts.body ? JSON.parse(opts.body) : null });
        if (url === "/store/carts" && opts.method === "POST") {
            return { ok: true, status: 200, json: async () => ({ cart: { id: "cart_n09" } }) };
        }
        if (url.startsWith("/store/carts/cart_n09?")) {
            return {
                ok: true, status: 200,
                json: async () => ({
                    cart: {
                        id: "cart_n09",
                        email: null,
                        currency_code: "czk",
                        total: 1500,
                        subtotal: 1500,
                        shipping_total: 0,
                        items: [{ id: "li_1", variant_id: "var_1", variant_sku: "AKAD-POUCENA", quantity: 1, title: "Osoba poučená", unit_price: 1500, requires_shipping: false }],
                    },
                }),
            };
        }
        if (url === "/store/carts/cart_n09" && opts.method === "POST") {
            return { ok: true, status: 200, json: async () => ({ cart: { id: "cart_n09" } }) };
        }
        if (url === "/store/payment-collections") {
            return { ok: true, status: 200, json: async () => ({ payment_collection: { id: "pc_1", payment_sessions: [] } }) };
        }
        if (url === "/store/payment-collections/pc_1/payment-sessions") {
            return { ok: true, status: 200, json: async () => ({}) };
        }
        if (url === "/store/carts/cart_n09/complete") {
            return { ok: true, status: 200, json: async () => ({ type: "order", order: { display_id: 42, total: 1500, currency_code: "czk" } }) };
        }
        throw new Error("Unexpected fetch: " + url);
    });

    const fb1 = h1.sandbox.document.createElement("p");
    await h1.sandbox.addToCart("var_1", "Osoba poučená", fb1);
    assert.strictEqual(requests[0].body.email, undefined, "Nový košík nesmí mít výchozí firemní e-mail.");
    assert.strictEqual(h1.elements.get("zakaznik-email").value, "", "Pole e-mailu musí zůstat prázdné.");
    assert.ok(fb1.textContent.includes("byl přidán do košíku"), "Potvrzený 2xx zápis zobrazí potvrzení.");

    // Prázdný e-mail v checkout() -> chyba validace
    await assert.rejects(() => h1.sandbox.checkout(), (err) => err && err.validation === true);
    // Firemní e-mail v checkout() -> chyba validace
    h1.elements.get("zakaznik-email").value = "objednavka@polarita.cz";
    await assert.rejects(() => h1.sandbox.checkout(), (err) => err && err.validation === true);
    // Platný e-mail kupujícího -> projde a zapíše se do košíku
    h1.elements.get("zakaznik-email").value = "kupujici@example.cz";
    await h1.sandbox.checkout();
    const updateReq = requests.find((r) => r.url === "/store/carts/cart_n09" && r.method === "POST");
    assert.ok(updateReq && updateReq.body.email === "kupujici@example.cz");

    // --- N10: Přechodná chyba 503 a síťový výpadek zachová cart ID a nezobrazí úspěch ---
    let failMode = "503";
    const h2 = createHarness(async (url, opts) => {
        if (url === "/store/carts/cart_keep/line-items" && opts.method === "POST") {
            return { ok: true, status: 200, json: async () => ({ cart: { id: "cart_keep" } }) };
        }
        if (url.startsWith("/store/carts/cart_keep?")) {
            if (failMode === "503") {
                return { ok: false, status: 503, json: async () => ({ message: "Service Unavailable" }) };
            }
            if (failMode === "network") {
                throw new TypeError("Failed to fetch");
            }
            if (failMode === "404") {
                return { ok: false, status: 404, json: async () => ({ message: "Cart not found" }) };
            }
            if (failMode === "410") {
                return { ok: false, status: 410, json: async () => ({ message: "Gone" }) };
            }
            return {
                ok: true, status: 200,
                json: async () => ({
                    cart: {
                        id: "cart_keep",
                        email: "objednavka@polarita.cz",
                        currency_code: "czk",
                        total: 1500,
                        items: [{ id: "li_1", variant_id: "var_1", quantity: 1, title: "Osoba poučená", unit_price: 1500, requires_shipping: false }],
                    },
                }),
            };
        }
        throw new Error("Unexpected fetch: " + url);
    });
    h2.sandbox.sessionStorage.setItem("polarita-obchod-v2", JSON.stringify({ cart: "cart_keep" }));

    const fb2 = h2.sandbox.document.createElement("p");
    await assert.rejects(() => h2.sandbox.addToCart("var_1", "Osoba poučená", fb2));
    assert.strictEqual(JSON.parse(h2.sandbox.sessionStorage.getItem("polarita-obchod-v2")).cart, "cart_keep");
    assert.ok(!fb2.textContent.includes("byl přidán do košíku"), "Při 503 se nesmí zobrazit úspěšné přidání.");

    failMode = "network";
    await assert.rejects(() => h2.sandbox.syncCart());
    assert.strictEqual(JSON.parse(h2.sandbox.sessionStorage.getItem("polarita-obchod-v2")).cart, "cart_keep");

    // Obnovení služby -> tentýž košík se vrátí, ale starý firemní e-mail z košíku se nepředvyplní
    failMode = "ok";
    const recovered = await h2.sandbox.syncCart();
    assert.strictEqual(recovered.id, "cart_keep");
    assert.strictEqual(h2.elements.get("zakaznik-email").value, "");

    // Trvalá chyba 404 -> smaže cart ID
    failMode = "404";
    await h2.sandbox.syncCart();
    assert.strictEqual(JSON.parse(h2.sandbox.sessionStorage.getItem("polarita-obchod-v2")).cart, undefined);

    // Trvalá chyba 410 -> smaže cart ID
    h2.sandbox.sessionStorage.setItem("polarita-obchod-v2", JSON.stringify({ cart: "cart_keep" }));
    failMode = "410";
    await h2.sandbox.syncCart();
    assert.strictEqual(JSON.parse(h2.sandbox.sessionStorage.getItem("polarita-obchod-v2")).cart, undefined);
})().catch((err) => {
    console.error(err);
    process.exit(1);
});
"""
        proc = subprocess.run(
            [NODE_BIN, "-e", harness, str(NAKUP_JS)],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + "\n" + proc.stderr)


class TestWaveDE2ACustomerJourney(unittest.TestCase):
    """Wave D: zákaznická cesta E2A od výběru kurzu po 4stavové potvrzení a dohledání."""

    PAGES_DIR = WEB_DIR / "src" / "pages"
    DETAIL_SPECS = {
        "poucena.astro": {
            "sku": "AKAD-POUCENA",
            "price": "1 490 Kč",
            "must_contain": ("100 % online", "15 otázek", "30 minut", "3 pokusy", "80 %", "zápis o poučení"),
        },
        "elektrotechnik-e2a.astro": {
            "sku": "AKAD-E2A-ELEKTRO",
            "price": "3 900 Kč",
            "must_contain": (
                "Objednat Elektrotechnik (E2A)",
                "5 online lekcí",
                "25 otázek",
                "45 minut",
                "2 pokusy",
                "80 %",
                "prezenční komisionální",
                "Potvrzení o absolvování online přípravy",
                "Vedoucí elektrotechnik (E2A)",
            ),
        },
        "vedouci-elektrotechnik.astro": {
            "sku": "AKAD-E2A-VEDOUCI",
            "price": "4 900 Kč",
            "must_contain": (
                "Objednat Vedoucí elektrotechnik (E2A)",
                "6 online lekcí",
                "30 otázek",
                "60 minut",
                "2 pokusy",
                "80 %",
                "prezenční komisionální",
                "Potvrzení o absolvování online přípravy",
                "Elektrotechnik (E2A)",
            ),
        },
        "trenazer-rt.astro": {
            "sku": "AKAD-TRENAZER-RT",
            "price": "2 490 Kč",
            "must_contain": (
                "100 % online",
                "Nenahrazuje úřední zkoušku",
                "TIČR",
                "30",
                "45 minut",
                "80 %",
            ),
        },
    }

    def test_two_unmistakable_entries_and_no_forbidden_prague_slogan(self) -> None:
        index_src = (self.PAGES_DIR / "index.astro").read_text(encoding="utf-8")
        akademie_src = (self.PAGES_DIR / "akademie.astro").read_text(encoding="utf-8")
        obchod_src = (self.PAGES_DIR / "obchod.astro").read_text(encoding="utf-8")

        for label, src in (("index.astro", index_src), ("akademie.astro", akademie_src), ("obchod.astro", obchod_src)):
            self.assertIn("Vybrat kurz", src, f"{label} musí nabízet vstup 'Vybrat kurz'.")
            self.assertIn("Pokračovat ve studiu", src, f"{label} musí nabízet vstup 'Pokračovat ve studiu'.")
            self.assertIn("https://akademie.polarita.cz/my/", src, f"{label} musí směrovat zapsané studenty na /my/.")
            self.assertNotIn("Oprávnění TIČR E2A · Praha / Česká republika", src)

        for slug, spec in self.DETAIL_SPECS.items():
            detail_slug = slug.removesuffix(".astro")
            self.assertIn(f'akademie/{detail_slug}/', akademie_src)
            self.assertIn(f'obchod/?kurz={spec["sku"]}&pridat=1', akademie_src)

    def test_four_public_course_detail_pages_complete_before_cart(self) -> None:
        detail_dir = self.PAGES_DIR / "akademie"
        for filename, spec in self.DETAIL_SPECS.items():
            path = detail_dir / filename
            self.assertTrue(path.is_file(), f"Chybí veřejný detail kurzu: {path}")
            src = path.read_text(encoding="utf-8")
            self.assertNotIn("Oprávnění TIČR E2A · Praha / Česká republika", src)
            self.assertIn(spec["sku"], src)
            self.assertIn(spec["price"], src)
            self.assertIn(f'obchod/?kurz={spec["sku"]}&pridat=1', src)
            self.assertIn("Vstupní předpoklady", src)
            self.assertIn("https://akademie.polarita.cz/my/", src)
            for snippet in spec["must_contain"]:
                self.assertIn(snippet, src, f"{filename} musí obsahovat '{snippet}'.")

    def test_obchod_and_nakup_js_have_public_detail_links_and_4state_receipt_hooks(self) -> None:
        obchod_src = (self.PAGES_DIR / "obchod.astro").read_text(encoding="utf-8")
        js_src = NAKUP_JS.read_text(encoding="utf-8")

        for url in (
            "https://www.polarita.cz/akademie/poucena/",
            "https://www.polarita.cz/akademie/elektrotechnik-e2a/",
            "https://www.polarita.cz/akademie/vedouci-elektrotechnik/",
            "https://www.polarita.cz/akademie/trenazer-rt/",
        ):
            self.assertIn(url, js_src)

        self.assertIn("Detail kurzu", js_src)
        self.assertNotIn("Detail v Akademii", js_src)
        self.assertIn("Objednávka je přijata. Zbývá zaplatit ", js_src)
        self.assertIn("Poslat přístup znovu / Podpora", obchod_src)
        for dom_id in (
            "kosik-vice-mist",
            "kosik-souhrn",
            "potvrzeno-stav-platby",
            "potvrzeno-detail",
            "potvrzeno-platba",
            "potvrzeno-kroky",
            "znovu-poslat-pristup",
            "znovu-poslat-panel",
            "dohledani-objednavky",
            "posledni-objednavka-box",
            "dohledat-cislo",
            "dohledat-email",
            "dohledat-btn",
            "dohledat-vysledek",
        ):
            self.assertIn(f'id="{dom_id}"', obchod_src)

    @unittest.skipUnless(NODE_BIN is not None, "node runtime není na tomto hostiteli nainstalován")
    def test_node_runtime_wave_d_query_preserve_summary_and_4state_receipt(self) -> None:
        harness = r"""
const assert = require("assert");
const fs = require("fs");
const vm = require("vm");

const code = fs.readFileSync(process.argv[1], "utf8");

function makeDomNode(id, tag, registry) {
    const node = {
        id: id || "",
        tagName: (tag || "div").toUpperCase(),
        _textContent: "",
        get textContent() { return this._textContent; },
        set textContent(v) { this._textContent = v == null ? "" : String(v); this.children = []; },
        value: "",
        placeholder: "",
        href: "",
        hidden: false,
        disabled: false,
        type: "",
        className: "",
        dataset: {},
        children: [],
        listeners: {},
        attrs: {},
        focused: false,
        scrolled: false,
        onclick: null,
        appendChild(child) { this.children.push(child); return child; },
        addEventListener(evt, fn) { (this.listeners[evt] = this.listeners[evt] || []).push(fn); },
        setAttribute(k, v) { this.attrs[k] = String(v); },
        focus() { this.focused = true; },
        scrollIntoView() { this.scrolled = true; },
    };
    if (id && registry) registry.set(id, node);
    return node;
}

function collectText(node) {
    if (!node) return "";
    return (node.textContent || "") + " " + (node.children || []).map(collectText).join(" ");
}

function findLinks(node, acc) {
    acc = acc || [];
    if (!node) return acc;
    if (node.tagName === "A") acc.push(node);
    (node.children || []).forEach((c) => findLinks(c, acc));
    return acc;
}

function createWaveDHarness(searchQuery, sharedLocalStorage, sharedSessionStorage, fetchImpl) {
    const elements = new Map();
    [
        "katalog", "katalog-seznam", "kosik", "kosik-polozky", "kosik-vice-mist", "kosik-souhrn",
        "doprava", "celkem", "zakaznik-email", "zakaznik-jmeno", "odeslat", "odeslat-chyba",
        "odeslat-stav", "potvrzeno", "potvrzeno-stav-platby", "doklad", "potvrzeno-detail",
        "potvrzeno-platba", "potvrzeno-kroky", "znovu-poslat-pristup", "otevrit-kurz-odkaz",
        "znovu-poslat-panel", "dohledani-objednavky", "posledni-objednavka-box",
        "dohledat-cislo", "dohledat-email", "dohledat-btn", "dohledat-vysledek",
        "novy", "opakovat", "stav"
    ].forEach((id) => makeDomNode(id, "div", elements));

    const winLocation = {
        pathname: "/obchod/",
        search: searchQuery || "",
        hash: "",
    };
    const replacedUrls = [];
    const sandbox = {
        console,
        Intl,
        URLSearchParams,
        Set,
        Map,
        Error,
        Number,
        String,
        Array,
        Object,
        JSON,
        Math,
        encodeURIComponent,
        setTimeout,
        window: {
            location: winLocation,
            history: {
                replaceState(_state, _title, nextUrl) {
                    replacedUrls.push(nextUrl);
                    const qIdx = nextUrl.indexOf("?");
                    winLocation.search = qIdx >= 0 ? nextUrl.slice(qIdx) : "";
                },
            },
        },
        sessionStorage: {
            getItem(k) { return sharedSessionStorage.has(k) ? sharedSessionStorage.get(k) : null; },
            setItem(k, v) { sharedSessionStorage.set(k, String(v)); },
            removeItem(k) { sharedSessionStorage.delete(k); },
        },
        localStorage: {
            getItem(k) { return sharedLocalStorage.has(k) ? sharedLocalStorage.get(k) : null; },
            setItem(k, v) { sharedLocalStorage.set(k, String(v)); },
            removeItem(k) { sharedLocalStorage.delete(k); },
        },
        document: {
            getElementById(id) { return elements.get(id) || null; },
            createElement(tag) { return makeDomNode("", tag, null); },
            createElementNS(_ns, tag) { return makeDomNode("", tag, null); },
            querySelectorAll() { return []; },
        },
        fetch: fetchImpl,
    };
    vm.createContext(sandbox);
    const savedOdeslat = elements.get("odeslat");
    elements.delete("odeslat");
    vm.runInContext(code, sandbox);
    elements.set("odeslat", savedOdeslat);
    return { sandbox, elements, replacedUrls, winLocation };
}

(async () => {
    const productsPayload = {
        products: [
            {
                id: "p1",
                title: "Školení osob poučených v elektrotechnice",
                description: "Osoba poučená",
                metadata: { course_shortname: "AKAD-POUCENA" },
                variants: [{ id: "var_poucena", sku: "AKAD-POUCENA", calculated_price: { calculated_amount: 1490, currency_code: "czk" } }],
            },
            {
                id: "p2",
                title: "Příprava a přezkoušení: Elektrotechnik (E2A)",
                description: "Elektrotechnik E2A",
                metadata: { course_shortname: "AKAD-E2A-ELEKTRO" },
                variants: [{ id: "var_e2a", sku: "AKAD-E2A-ELEKTRO", calculated_price: { calculated_amount: 3900, currency_code: "czk" } }],
            },
            {
                id: "p3",
                title: "Příprava a přezkoušení: Vedoucí elektrotechnik (E2A)",
                description: "Vedoucí E2A",
                metadata: { course_shortname: "AKAD-E2A-VEDOUCI" },
                variants: [{ id: "var_vedouci", sku: "AKAD-E2A-VEDOUCI", calculated_price: { calculated_amount: 4900, currency_code: "czk" } }],
            },
            {
                id: "p4",
                title: "Online trenažér ke zkoušce revizního technika (TIČR)",
                description: "Trenažér RT",
                metadata: { course_shortname: "AKAD-TRENAZER-RT" },
                variants: [{ id: "var_rt", sku: "AKAD-TRENAZER-RT", calculated_price: { calculated_amount: 2490, currency_code: "czk" } }],
            },
        ],
    };

    let cartCreateCount = 0;
    let lineAddCount = 0;
    let cartQty = 1;
    let savedBuyerEmail = null;
    const sessionStore = new Map();
    const localStore = new Map();

    const makeFetch = () => async (url, opts) => {
        const method = (opts && opts.method) || "GET";
        const body = opts && opts.body ? JSON.parse(opts.body) : null;
        if (url === "./katalog.json") {
            return { ok: true, status: 200, json: async () => ({ publishable: "pk_test", region_id: "reg_cz" }) };
        }
        if (url.startsWith("/store/products?")) {
            return { ok: true, status: 200, json: async () => productsPayload };
        }
        if (url === "/store/carts" && method === "POST") {
            cartCreateCount += 1;
            assert.strictEqual(body.items[0].variant_id, "var_e2a");
            assert.strictEqual(body.email, undefined);
            return { ok: true, status: 200, json: async () => ({ cart: { id: "cart_e2a_1" } }) };
        }
        if (url === "/store/carts/cart_e2a_1/line-items" && method === "POST") {
            lineAddCount += 1;
            cartQty += 1;
            return { ok: true, status: 200, json: async () => ({ cart: { id: "cart_e2a_1" } }) };
        }
        if (url.startsWith("/store/carts/cart_e2a_1?")) {
            return {
                ok: true,
                status: 200,
                json: async () => ({
                    cart: {
                        id: "cart_e2a_1",
                        email: savedBuyerEmail,
                        currency_code: "czk",
                        total: 3900 * cartQty,
                        subtotal: 3900 * cartQty,
                        shipping_total: 0,
                        items: [{
                            id: "li_e2a",
                            variant_id: "var_e2a",
                            variant_sku: "AKAD-E2A-ELEKTRO",
                            quantity: cartQty,
                            title: "Příprava a přezkoušení: Elektrotechnik (E2A)",
                            unit_price: 3900,
                            requires_shipping: false,
                        }],
                    },
                }),
            };
        }
        if (url === "/store/carts/cart_e2a_1" && method === "POST") {
            savedBuyerEmail = body.email;
            return { ok: true, status: 200, json: async () => ({ cart: { id: "cart_e2a_1" } }) };
        }
        if (url === "/store/payment-collections") {
            return { ok: true, status: 200, json: async () => ({ payment_collection: { id: "pc_e2a", payment_sessions: [] } }) };
        }
        if (url === "/store/payment-collections/pc_e2a/payment-sessions") {
            return { ok: true, status: 200, json: async () => ({}) };
        }
        if (url === "/store/carts/cart_e2a_1/complete") {
            return {
                ok: true,
                status: 200,
                json: async () => ({
                    type: "order",
                    order: {
                        id: "ord_e2a_90042",
                        display_id: 90042,
                        total: 3900,
                        currency_code: "czk",
                        status: "pending",
                        payment_status: "not_paid",
                        metadata: { variable_symbol: "90042", vs: "90042" },
                    },
                }),
            };
        }
        if (url.startsWith("/store/orders/ord_e2a_90042?")) {
            return {
                ok: true,
                status: 200,
                json: async () => ({
                    order: {
                        id: "ord_e2a_90042",
                        display_id: 90042,
                        email: savedBuyerEmail,
                        total: 3900,
                        currency_code: "czk",
                        status: "pending",
                        payment_status: "not_paid",
                        metadata: { variable_symbol: "90042", vs: "90042" },
                    },
                }),
            };
        }
        if (url === "/store/polarita-vs") {
            return {
                ok: true,
                status: 200,
                json: async () => ({
                    order_id: "ord_e2a_90042",
                    variable_symbol: "90042",
                    vs: "90042",
                    authoritative: true,
                    source: "server_db",
                }),
            };
        }
        throw new Error("Unexpected fetch: " + method + " " + url);
    };

    // 1. Příchod s ?kurz=AKAD-E2A-ELEKTRO&pridat=1 zvýrazní kartu, vloží právě 1 ks a zaměří pole e-mailu
    const h1 = createWaveDHarness("?kurz=AKAD-E2A-ELEKTRO&pridat=1", localStore, sessionStore, makeFetch());
    await h1.sandbox.load();
    assert.strictEqual(cartCreateCount, 1, "Kurz E2A se musí automaticky vložit do nového košíku.");
    assert.strictEqual(lineAddCount, 0, "Nesmí přidat položku podruhé.");
    assert.strictEqual(h1.elements.get("zakaznik-email").focused, true, "Pole e-mailu účastníka musí získat focus.");
    assert.strictEqual(h1.elements.get("kosik-vice-mist").hidden, true, "Pro 1 ks zůstává nápověda pro více míst skrytá.");

    // Ověř veřejné odkazy Detail kurzu na všech 4 kartách (ne Moodle přihlášení!)
    const allCardLinks = findLinks(h1.elements.get("katalog-seznam"));
    assert.strictEqual(allCardLinks.length, 4);
    assert.deepStrictEqual(
        allCardLinks.map((a) => a.href),
        [
            "https://www.polarita.cz/akademie/poucena/",
            "https://www.polarita.cz/akademie/elektrotechnik-e2a/",
            "https://www.polarita.cz/akademie/vedouci-elektrotechnik/",
            "https://www.polarita.cz/akademie/trenazer-rt/",
        ]
    );
    assert.ok(allCardLinks.every((a) => a.textContent === "Detail kurzu"));

    // 2. Opakované načtení (reload) se stejným ?kurz=AKAD-E2A-ELEKTRO&pridat=1 musí být idempotentní (stále 1 ks)
    const hReload = createWaveDHarness("?kurz=AKAD-E2A-ELEKTRO&pridat=1", localStore, sessionStore, makeFetch());
    await hReload.sandbox.load();
    assert.strictEqual(cartCreateCount, 1, "Reload nesmí založit nový košík.");
    assert.strictEqual(lineAddCount, 0, "Reload s pridat=1 nesmí přidat duplicitní místo.");

    // 3. Více míst (quantity > 1) zobrazí český návod pro přiřazení účastníků / firemní nákup (info@polarita.cz)
    cartQty = 2;
    await hReload.sandbox.syncCart();
    assert.strictEqual(hReload.elements.get("kosik-vice-mist").hidden, false);
    assert.ok(hReload.elements.get("kosik-vice-mist").textContent.includes("info@polarita.cz"));
    cartQty = 1;
    await hReload.sandbox.syncCart();
    assert.strictEqual(hReload.elements.get("kosik-vice-mist").hidden, true);

    // 4. Jednotný souhrn účastníka a 4stavové potvrzení po dokončení objednávky
    hReload.elements.get("zakaznik-jmeno").value = "Karel Elektrikář";
    hReload.elements.get("zakaznik-email").value = "karel.e2a@priklad.cz";
    hReload.sandbox.updateParticipantSummary();
    const summaryText = collectText(hReload.elements.get("kosik-souhrn"));
    assert.ok(summaryText.includes("AKAD-E2A-ELEKTRO"));
    assert.ok(summaryText.includes("Karel Elektrikář"));
    assert.ok(summaryText.includes("karel.e2a@priklad.cz"));

    await hReload.sandbox.checkout();
    assert.strictEqual(hReload.elements.get("potvrzeno").hidden, false);
    const payBanner = hReload.elements.get("potvrzeno-stav-platby").textContent;
    assert.ok(payBanner.includes("Objednávka je přijata. Zbývá zaplatit"), "Nezaplacená objednávka musí uvést 'Zbývá zaplatit': " + payBanner);
    assert.ok(payBanner.includes("3\u00a0900") || payBanner.includes("3 900"), "Musí obsahovat částku 3 900 Kč.");

    // #doklad musí zůstat 100 % kompatibilní s prohlizec_obchodu.py
    const dokladText = hReload.elements.get("doklad").textContent;
    assert.ok(/^Číslo objednávky #90042 · Celkem 3[\s\u00a0\u202f]?900[\s\u00a0\u202f]*Kč · Přístupové údaje k vybraným kurzům Akademie Polarita zašleme na uvedený e-mail po úhradě\.$/.test(dokladText), dokladText);

    // 4stavový sledovač
    const stepsEl = hReload.elements.get("potvrzeno-kroky");
    assert.strictEqual(stepsEl.children.length, 4, "Musí zobrazit přesně 4 stavy objednávky.");
    const stepsText = collectText(stepsEl);
    assert.ok(stepsText.includes("1. Objednávka přijata"));
    assert.ok(stepsText.includes("2. Úhrada potvrzena"));
    assert.ok(stepsText.includes("3. Kurz zpřístupněn v Akademii"));
    assert.ok(stepsText.includes("4. E-mail nedorazil?"));

    // Platební pokyny s variabilním symbolem = #display_id a živým QR kódem SPAYD 1.0
    const payInstructions = collectText(hReload.elements.get("potvrzeno-platba"));
    assert.ok(payInstructions.includes("variabilní symbol 90042"));
    assert.ok(payInstructions.includes("6359094389/0800"));
    assert.ok(payInstructions.includes("CZ55 0800 0000 0063 5909 4389"));
    assert.ok(payInstructions.includes("GIBACZPX"));
    const expectedSpayd = "SPD*1.0*ACC:CZ5508000000006359094389+GIBACZPX*AM:3900.00*CC:CZK*RN:POLARITA S.R.O.*MSG:POLARITA AKADEMIE 90042*X-VS:90042";
    assert.strictEqual(hReload.sandbox.buildSpaydString({ display_id: 90042, total: 3900, currency_code: "czk" }), expectedSpayd);
    assert.ok(payInstructions.includes(expectedSpayd));
    const findTag = (node, tagName, acc) => {
        acc = acc || [];
        if (!node) return acc;
        if (node.tagName === tagName) acc.push(node);
        (node.children || []).forEach((c) => findTag(c, tagName, acc));
        return acc;
    };
    const qrSvgs = findTag(hReload.elements.get("potvrzeno-platba"), "SVG");
    assert.strictEqual(qrSvgs.length, 1, "Potvrzení objednávky musí vykreslit přesně 1 QR Platba SVG.");
    assert.strictEqual(qrSvgs[0].attrs["data-spayd"], expectedSpayd);
    const qrPaths = findTag(qrSvgs[0], "PATH");
    assert.strictEqual(qrPaths.length, 1);
    assert.ok((qrPaths[0].attrs.d || "").length > 500, "QR SVG path musí obsahovat kompletní matici.");

    // 5. Po zavření prohlížeče (prázdná sessionStorage, zachovaná localStorage) funguje dohledání a Poslat přístup znovu bez nové objednávky
    const emptySessionAfterRestart = new Map();
    const hRestart = createWaveDHarness("", localStore, emptySessionAfterRestart, makeFetch());
    await hRestart.sandbox.load();
    assert.strictEqual(hRestart.elements.get("posledni-objednavka-box").hidden, false, "Po restartu prohlížeče musí být dostupná uložená objednávka.");
    assert.ok(collectText(hRestart.elements.get("posledni-objednavka-box")).includes("#90042"));

    hRestart.elements.get("dohledat-cislo").value = "90042";
    hRestart.elements.get("dohledat-email").value = "karel.e2a@priklad.cz";
    hRestart.sandbox.handleOrderLookup();
    const lookupPanel = hRestart.elements.get("dohledat-vysledek");
    assert.strictEqual(lookupPanel.hidden, false);
    const lookupText = collectText(lookupPanel);
    assert.ok(lookupText.includes("#90042"));
    assert.ok(lookupText.includes("karel.e2a@priklad.cz"));
    assert.ok(lookupText.includes("AKAD-E2A-ELEKTRO"));
    const mailtoLinks = findLinks(lookupPanel).filter((a) => a.href.startsWith("mailto:info@polarita.cz"));
    assert.strictEqual(mailtoLinks.length, 1, "Podpora/Poslat přístup znovu musí nabídnout předvyplněný mailto odkaz.");
    assert.ok(mailtoLinks[0].href.includes("90042"));
})().catch((err) => {
    console.error(err);
    process.exit(1);
});
"""
        proc = subprocess.run(
            [NODE_BIN, "-e", harness, str(NAKUP_JS)],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + "\n" + proc.stderr)

    def test_qr_platba_spayd_and_corporate_bank_details(self) -> None:
        kanon = json.loads((ROOT / "nastroje/kanon.json").read_text(encoding="utf-8"))
        company = kanon["company"]
        self.assertEqual(company["bank_account"], "6359094389/0800")
        self.assertEqual(company["iban"], "CZ5508000000006359094389")
        self.assertEqual(company["iban_formatted"], "CZ55 0800 0000 0063 5909 4389")
        self.assertEqual(company["bic"], "GIBACZPX")

        nakup_js = NAKUP_JS.read_text(encoding="utf-8")
        for token in (
            "6359094389/0800",
            "CZ5508000000006359094389",
            "CZ55 0800 0000 0063 5909 4389",
            "GIBACZPX",
            "buildSpaydString",
            "encodeQrMatrix",
            "renderQrPaymentBox",
            "SPD*1.0",
        ):
            self.assertIn(token, nakup_js)

        tisk_py = (ROOT / "nasazeni/test/finance/tisk.py").read_text(encoding="utf-8")
        self.assertIn("POLARITA_IBAN = \"CZ5508000000006359094389\"", tisk_py)
        self.assertIn("POLARITA_BIC = \"GIBACZPX\"", tisk_py)
        self.assertIn("def spayd_pro_platbu(", tisk_py)


class TestWaveEPublicWebAuditFixes(unittest.TestCase):
    """Wave E (audit 4.9): veřejná základní cesta /, audit odkazů v over.py, kalkulačka SVJ, opravy faktů a QR/VS UX."""

    PAGES_DIR = WEB_DIR / "src" / "pages"
    LAYOUT_PATH = WEB_DIR / "src" / "layouts" / "Web.astro"

    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.tmp = Path(self.tmpdir.name)
        self.ceny = _load_approved_price_list()

    def tearDown(self) -> None:
        self.tmpdir.cleanup()

    def _run_over_py(self, dist_dir: Path, env_extra: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
        import os

        ceny_path = self.tmp / "cenik.json"
        ceny_path.write_text(json.dumps(self.ceny, ensure_ascii=False), encoding="utf-8")
        env = dict(os.environ)
        env.pop("POLARITA_WEB_BASE", None)
        if env_extra:
            env.update(env_extra)
        return subprocess.run(
            [sys.executable, str(OVER_PY), str(dist_dir), str(ceny_path)],
            capture_output=True,
            text=True,
            env=env,
            check=False,
        )

    def test_astro_config_defaults_to_public_root_base_and_sestav_sh_valid(self) -> None:
        cfg_src = (WEB_DIR / "astro.config.mjs").read_text(encoding="utf-8")
        self.assertIn('base: process.env.POLARITA_WEB_BASE || "/"', cfg_src)
        self.assertNotIn('base: "/web-test"', cfg_src)

        sestav_sh = WEB_DIR / "sestav.sh"
        sestav_src = sestav_sh.read_text(encoding="utf-8")
        self.assertIn('POLARITA_WEB_BASE="${POLARITA_WEB_BASE:-/}"', sestav_src)
        proc = subprocess.run(["bash", "-n", str(sestav_sh)], capture_output=True, text=True, check=False)
        self.assertEqual(proc.returncode, 0, proc.stderr)

    def test_public_navigation_brand_images_and_no_broken_konfigurator_links(self) -> None:
        web_layout = self.LAYOUT_PATH.read_text(encoding="utf-8")
        index_src = (self.PAGES_DIR / "index.astro").read_text(encoding="utf-8")
        sluzby_src = (self.PAGES_DIR / "sluzby.astro").read_text(encoding="utf-8")
        obchod_src = (self.PAGES_DIR / "obchod.astro").read_text(encoding="utf-8")
        souhlas_src = (WEB_DIR / "public" / "souhlas.js").read_text(encoding="utf-8")

        # Horní menu Akademie musí vést na veřejný přehled /akademie/, ne na Moodle přihlášení
        nav_match = re.search(r"<nav class=\"site-nav\"[^>]*>(.*?)</nav>", web_layout, flags=re.DOTALL)
        self.assertIsNotNone(nav_match)
        nav_html = nav_match.group(1)
        self.assertIn('<a href={base + "akademie/"}>Akademie</a>', nav_html)
        self.assertNotIn("https://akademie.polarita.cz/", nav_html)

        # Obrázky značky používají base + "brand/polarita-logo.jpg" (tj. /brand/polarita-logo.jpg ve veřejném sestavení)
        self.assertGreaterEqual(web_layout.count('src={base + "brand/polarita-logo.jpg"}'), 2)
        self.assertGreaterEqual(obchod_src.count('src={base + "brand/polarita-logo.jpg"}'), 2)

        # Žádný rozbitý odkaz /konfigurator na veřejném webu; kotva #pausaly existuje na /sluzby/
        self.assertNotIn('href="/konfigurator', index_src)
        self.assertIn('base + "sluzby/#pausaly"', index_src)
        self.assertIn('id="pausaly"', sluzby_src)

        # souhlas.js nesmí natvrdo načítat /web-test/reklama-test.js na veřejném webu
        self.assertNotIn('tag.src = "/web-test/reklama-test.js"', souhlas_src)
        self.assertIn('tag.src = basePath + "reklama-test.js"', souhlas_src)

    def test_over_py_strict_rendered_html_link_and_image_audit(self) -> None:
        # 1. Čistý veřejný výstup (base="/") projde
        pub_dist = self.tmp / "pub_ok"
        _build_valid_astro_dist(pub_dist, self.ceny, base="/")
        proc_ok = self._run_over_py(pub_dist)
        self.assertEqual(proc_ok.returncode, 0, proc_ok.stdout + "\n" + proc_ok.stderr)

        # 2. Výstup s /web-test/ musí ve výchozím veřejném režimu selhat, ale s POLARITA_WEB_BASE=/web-test projde
        preview_dist = self.tmp / "preview_dist"
        _build_valid_astro_dist(preview_dist, self.ceny, base="/web-test/")
        proc_preview_as_pub = self._run_over_py(preview_dist)
        self.assertNotEqual(proc_preview_as_pub.returncode, 0, "over.py musí odmítnout /web-test/ ve veřejném režimu.")
        self.assertIn("/web-test", proc_preview_as_pub.stderr)

        proc_preview_ok = self._run_over_py(preview_dist, {"POLARITA_WEB_BASE": "/web-test"})
        self.assertEqual(proc_preview_ok.returncode, 0, proc_preview_ok.stdout + "\n" + proc_preview_ok.stderr)

        # 3. Rozbitý <a href="/konfigurator"> ve veřejném režimu musí selhat
        bad_konf = self.tmp / "bad_konf"
        _build_valid_astro_dist(bad_konf, self.ceny, base="/")
        idx_file = bad_konf / "index.html"
        idx_file.write_text(
            idx_file.read_text(encoding="utf-8").replace("</body>", '<a href="/konfigurator">Rozbitý</a></body>'),
            encoding="utf-8",
        )
        proc_konf = self._run_over_py(bad_konf)
        self.assertNotEqual(proc_konf.returncode, 0, "over.py musí odmítnout neexistující /konfigurator ve veřejném sestavení.")

        # 4. Rozbitý <img src="/brand/neexistuje.jpg"> musí selhat
        bad_img = self.tmp / "bad_img"
        _build_valid_astro_dist(bad_img, self.ceny, base="/")
        sluzby_file = bad_img / "sluzby" / "index.html"
        sluzby_file.write_text(
            sluzby_file.read_text(encoding="utf-8").replace("</body>", '<img src="/brand/neexistuje.jpg" alt=""></body>'),
            encoding="utf-8",
        )
        proc_img = self._run_over_py(bad_img)
        self.assertNotEqual(proc_img.returncode, 0, "over.py musí odmítnout neexistující obrázek.")

        # 5. <form action="/web-test/kalkulacka-svj/"> ve veřejném režimu musí selhat
        bad_form = self.tmp / "bad_form"
        _build_valid_astro_dist(bad_form, self.ceny, base="/")
        calc_file = bad_form / "kalkulacka-svj" / "index.html"
        calc_file.write_text(
            calc_file.read_text(encoding="utf-8").replace('action="/kalkulacka-svj/"', 'action="/web-test/kalkulacka-svj/"'),
            encoding="utf-8",
        )
        proc_form = self._run_over_py(bad_form)
        self.assertNotEqual(proc_form.returncode, 0, "over.py musí odmítnout /web-test/ form action ve veřejném sestavení.")

        # 6. Povolený reverse-proxied endpoint (/obchod/katalog.json) projde
        ok_endpoint = self.tmp / "ok_endpoint"
        _build_valid_astro_dist(ok_endpoint, self.ceny, base="/")
        shop_file = ok_endpoint / "obchod" / "index.html"
        shop_file.write_text(
            shop_file.read_text(encoding="utf-8").replace("</body>", '<a href="/obchod/katalog.json">Katalog</a></body>'),
            encoding="utf-8",
        )
        proc_ep = self._run_over_py(ok_endpoint)
        self.assertEqual(proc_ep.returncode, 0, proc_ep.stdout + "\n" + proc_ep.stderr)

    def test_kalkulacka_svj_no_web_test_action_and_client_side_model(self) -> None:
        calc_src = (self.PAGES_DIR / "kalkulacka-svj.astro").read_text(encoding="utf-8")
        self.assertNotIn("/web-test/", calc_src)
        self.assertIn('action={base + "kalkulacka-svj/"}', calc_src)
        self.assertIn('data-polarita-calculator="svj"', calc_src)
        self.assertIn("event.preventDefault()", calc_src)
        self.assertIn("computeSvjModel", calc_src)
        self.assertIn("SVJ bez zaměstnanců", calc_src)
        self.assertIn("SVJ se zaměstnanci", calc_src)
        self.assertIn("Firma nebo podnikatel", calc_src)
        self.assertIn("2 000 000 Kč", calc_src)
        self.assertIn("Math.floor((energieHundredths * jednotka + 5000) / 10000)", calc_src)

    def test_course_detail_pages_factual_corrections(self) -> None:
        poucena_src = (self.PAGES_DIR / "akademie" / "poucena.astro").read_text(encoding="utf-8")
        vedouci_src = (self.PAGES_DIR / "akademie" / "vedouci-elektrotechnik.astro").read_text(encoding="utf-8")
        elektro_src = (self.PAGES_DIR / "akademie" / "elektrotechnik-e2a.astro").read_text(encoding="utf-8")
        trenazer_src = (self.PAGES_DIR / "akademie" / "trenazer-rt.astro").read_text(encoding="utf-8")
        akademie_src = (self.PAGES_DIR / "akademie.astro").read_text(encoding="utf-8")

        # 1. Osoba poučená: žádné slibování okamžitého zákonného zápisu o poučení po online testu
        self.assertIn("Potvrzení o absolvování obecné online přípravy osoby poučené", poucena_src)
        self.assertIn("nevydává okamžitý zákonný zápis o poučení", poucena_src)
        self.assertIn("specifikace konkrétního pracoviště a individuálního rozsahu", poucena_src)
        self.assertIn("ověření pověřenou znalou osobou", poucena_src)
        self.assertIn("stanovení lhůty opakování", poucena_src)
        self.assertIn("zajištění obou podpisů", poucena_src)
        self.assertNotIn("ihned odemkne zápis o poučení", poucena_src)
        self.assertNotIn("zápis o poučení)</strong> ihned po splnění testu", poucena_src)

        # 2. Vedoucí elektrotechnik & Akademie: přesné pravidlo praxe E2A, předseda komise, rozlišení platnosti 3 vs 5 let
        for label, src in (("vedouci-elektrotechnik.astro", vedouci_src), ("akademie.astro", akademie_src)):
            self.assertNotIn("odstupňovaná podle stupně vzdělání", src, label)
            self.assertIn("2 roky praxe, z toho nejméně 1 rok na zařízení příslušného druhu a napětí", src, label)
            self.assertIn("způsobilost k provádění revizí", src, label)
            self.assertIn("výjimkou pro provozovatele sítí", src, label)
            self.assertIn("tříletou platnost (3 roky)", src, label)
            self.assertIn("pětiletou platnost (5 let)", src, label)

        self.assertIn("způsobilost k provádění revizí", elektro_src)
        self.assertIn("tříletou platností (3 roky)", elektro_src)
        self.assertIn("pětiletou platnost (5 let)", elektro_src)
        self.assertIn("pětiletou platnost (5 let)", trenazer_src)
        self.assertIn("tříletou platnost (3 roky)", trenazer_src)

        # 3. Žádné zakázané slogany ani čísla předpisů/norem na upravených stránkách
        for src in (poucena_src, vedouci_src, elektro_src, trenazer_src, akademie_src):
            self.assertNotIn("Oprávnění TIČR E2A · Praha / Česká republika", src)
            self.assertNotRegex(src, r"§ ?\d|\d+/\d{4} Sb\.|ČSN ?\d")

    def test_nakup_js_static_clipboard_fallback_and_tail_preserving_vs(self) -> None:
        js_src = NAKUP_JS.read_text(encoding="utf-8")
        vs_fn = _extract_js_function(js_src, "normalizeSpaydVs")
        qr_fn = _extract_js_function(js_src, "renderQrPaymentBox")

        self.assertIn("extractBackendVs", vs_fn)
        self.assertIn("hashFullOrderIdTo10DigitVs", vs_fn)
        self.assertNotIn(".slice(0, 10)", vs_fn)
        self.assertNotIn(".slice(-10)", vs_fn)
        self.assertIn("Automatické kopírování bylo blokováno", qr_fn)
        self.assertIn("showManualCopyFallback", qr_fn)
        self.assertIn("input.readOnly = true", qr_fn)
        self.assertIn("input.focus()", qr_fn)
        self.assertIn("input.select()", qr_fn)
        self.assertIn(".catch(() => {", qr_fn)

    @unittest.skipUnless(NODE_BIN is not None, "node runtime není na tomto hostiteli nainstalován")
    def test_node_runtime_clipboard_fallback_and_unique_11_digit_vs(self) -> None:
        harness = r"""
const assert = require("assert");
const fs = require("fs");
const vm = require("vm");

const code = fs.readFileSync(process.argv[1], "utf8");

function makeNode(tag) {
    return {
        tagName: (tag || "div").toUpperCase(),
        _textContent: "",
        get textContent() { return this._textContent; },
        set textContent(v) { this._textContent = v == null ? "" : String(v); this.children = []; },
        value: "",
        type: "",
        readOnly: false,
        hidden: false,
        className: "",
        dataset: {},
        attrs: {},
        children: [],
        listeners: {},
        focused: false,
        selected: false,
        appendChild(c) { this.children.push(c); return c; },
        addEventListener(evt, fn) { (this.listeners[evt] = this.listeners[evt] || []).push(fn); },
        setAttribute(k, v) { this.attrs[k] = String(v); },
        focus() { this.focused = true; },
        select() { this.selected = true; },
    };
}

function walk(node, pred, acc) {
    acc = acc || [];
    if (!node) return acc;
    if (pred(node)) acc.push(node);
    (node.children || []).forEach((c) => walk(c, pred, acc));
    return acc;
}

function collectText(node) {
    if (!node) return "";
    return (node.textContent || "") + " " + (node.children || []).map(collectText).join(" ");
}

function loadSandbox(navigatorObj) {
    const sandbox = {
        console, Intl, URLSearchParams, Set, Map, Error, Number, String, Array, Object, JSON, Math,
        encodeURIComponent, setTimeout,
        navigator: navigatorObj,
        document: {
            getElementById() { return null; },
            createElement(tag) { return makeNode(tag); },
            createElementNS(_ns, tag) { return makeNode(tag); },
            querySelectorAll() { return []; },
        },
        sessionStorage: { getItem() { return null; }, setItem() {}, removeItem() {} },
        localStorage: { getItem() { return null; }, setItem() {}, removeItem() {} },
        fetch: async () => { throw new Error("unexpected fetch"); },
    };
    vm.createContext(sandbox);
    vm.runInContext(code, sandbox);
    return sandbox;
}

(async () => {
    // 1. Jedinečnost 10místného VS pro 11místná čísla objednávek včetně shodných posledních 10 číslic
    const sb1 = loadSandbox({
        clipboard: { writeText: () => Promise.reject(new Error("Permission denied")) },
    });
    const vs1 = sb1.normalizeSpaydVs("10000000001");
    const vs2 = sb1.normalizeSpaydVs("10000000002");
    const vs3 = sb1.normalizeSpaydVs("20000000001");
    assert.strictEqual(vs1.length, 10);
    assert.strictEqual(vs2.length, 10);
    assert.strictEqual(vs3.length, 10);
    assert.notStrictEqual(vs1, vs2, "Dvě po sobě jdoucí 11místná ID nesmí kolidovat na stejném VS.");
    assert.notStrictEqual(vs1, vs3, "11místná ID se shodnými posledními 10 číslicemi (10000000001 vs 20000000001) nesmí kolidovat na stejném VS.");
    assert.strictEqual(sb1.normalizeSpaydVs(90042), "90042");
    assert.strictEqual(sb1.resolveOrderVs({ display_id: "10000000001", metadata: { vs: "7788990011" } }), "7788990011");

    const spayd1 = sb1.buildSpaydString({ display_id: "10000000001", total: 3900, currency_code: "czk" });
    const spayd2 = sb1.buildSpaydString({ display_id: "10000000002", total: 3900, currency_code: "czk" });
    const spayd3 = sb1.buildSpaydString({ display_id: "20000000001", total: 3900, currency_code: "czk" });
    assert.ok(spayd1.includes("*X-VS:" + vs1));
    assert.ok(spayd2.includes("*X-VS:" + vs2));
    assert.ok(spayd3.includes("*X-VS:" + vs3));
    assert.notStrictEqual(spayd1, spayd3);

    // 2. Zamítnutý zápis do schránky (Promise.reject) zobrazí ruční fallback a označí read-only input
    const container1 = makeNode("div");
    sb1.renderQrPaymentBox(container1, { display_id: "10000000001", total: 3900, currency_code: "czk" });
    const buttons1 = walk(container1, (n) => n.tagName === "BUTTON");
    assert.strictEqual(buttons1.length, 3);
    for (const btn of buttons1) {
        btn.listeners.click[0]();
        await new Promise((r) => setTimeout(r, 0));
        const fallback = walk(container1, (n) => n.className === "qr-platba-kopie-fallback")[0];
        assert.strictEqual(fallback.hidden, false, "Fallback box musí být viditelný při zamítnutí schránky.");
        assert.ok(collectText(fallback).includes("Automatické kopírování bylo blokováno"));
        const inp = walk(fallback, (n) => n.tagName === "INPUT")[0];
        assert.ok(inp && inp.readOnly === true && inp.focused === true && inp.selected === true);
        assert.ok(inp.value.length > 0);
    }

    // 3. Chybějící navigator.clipboard rovněž zobrazí ruční fallback
    const sb2 = loadSandbox({});
    const container2 = makeNode("div");
    sb2.renderQrPaymentBox(container2, { display_id: 90017, total: 1490, currency_code: "czk" });
    const vsBtn = walk(container2, (n) => n.tagName === "BUTTON" && n.textContent === "Zkopírovat VS")[0];
    assert.ok(vsBtn);
    vsBtn.listeners.click[0]();
    const fallback2 = walk(container2, (n) => n.className === "qr-platba-kopie-fallback")[0];
    assert.strictEqual(fallback2.hidden, false);
    const inp2 = walk(fallback2, (n) => n.tagName === "INPUT")[0];
    assert.strictEqual(inp2.value, "90017");
    assert.strictEqual(inp2.readOnly, true);
    assert.strictEqual(inp2.focused, true);
    assert.strictEqual(inp2.selected, true);
})().catch((err) => {
    console.error(err);
    process.exit(1);
});
"""
        proc = subprocess.run(
            [NODE_BIN, "-e", harness, str(NAKUP_JS)],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + "\n" + proc.stderr)


class TestWaveFAudit51Fixes(unittest.TestCase):
    """Wave F (Polarita 5.1): katalog.json na .cz/.eu, paid order bez QR, anonymní nový nákup, tisk SVJ, ČOI tlačítko, VS evidence a rozsah projektování Vedoucího."""

    PAGES_DIR = WEB_DIR / "src" / "pages"
    KATALOG_JSON = WEB_DIR / "public" / "obchod" / "katalog.json"

    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.tmp = Path(self.tmpdir.name)
        self.ceny = _load_approved_price_list()

    def tearDown(self) -> None:
        self.tmpdir.cleanup()

    def _run_over_py(self, dist_dir: Path) -> subprocess.CompletedProcess[str]:
        import os

        ceny_path = self.tmp / "cenik.json"
        ceny_path.write_text(json.dumps(self.ceny, ensure_ascii=False), encoding="utf-8")
        env = dict(os.environ)
        env.pop("POLARITA_WEB_BASE", None)
        return subprocess.run(
            [sys.executable, str(OVER_PY), str(dist_dir), str(ceny_path)],
            capture_output=True,
            text=True,
            env=env,
            check=False,
        )

    def test_katalog_json_in_public_and_verified_by_over_py_and_sestav_sh(self) -> None:
        self.assertTrue(self.KATALOG_JSON.is_file(), "public/obchod/katalog.json musí existovat v repozitáři.")
        data = json.loads(self.KATALOG_JSON.read_text(encoding="utf-8"))
        self.assertTrue(data.get("publishable"))
        self.assertTrue(data.get("region_id"))
        self.assertEqual(data.get("academy_url"), "https://akademie.polarita.cz/")
        courses = {c["sku"]: c["price_czk"] for c in data.get("courses", [])}
        self.assertEqual(
            courses,
            {
                "AKAD-POUCENA": 1490,
                "AKAD-E2A-ELEKTRO": 3900,
                "AKAD-E2A-VEDOUCI": 4900,
                "AKAD-TRENAZER-RT": 2490,
            },
        )

        sestav_src = (WEB_DIR / "sestav.sh").read_text(encoding="utf-8")
        self.assertIn("dist/obchod/katalog.json", sestav_src)
        proc_bash = subprocess.run(["bash", "-n", str(WEB_DIR / "sestav.sh")], capture_output=True, text=True, check=False)
        self.assertEqual(proc_bash.returncode, 0, proc_bash.stderr)

        # over.py musí odmítnout chybějící katalog.json
        dist_missing = self.tmp / "dist_missing_katalog"
        _build_valid_astro_dist(dist_missing, self.ceny, base="/")
        (dist_missing / "obchod" / "katalog.json").unlink()
        proc_missing = self._run_over_py(dist_missing)
        self.assertNotEqual(proc_missing.returncode, 0, "over.py musí selhat při chybějícím obchod/katalog.json.")

        # over.py musí odmítnout neúplný katalog.json (jen 3 kurzy)
        dist_incomplete = self.tmp / "dist_incomplete_katalog"
        _build_valid_astro_dist(dist_incomplete, self.ceny, base="/")
        bad_katalog = dict(data)
        bad_katalog["courses"] = data["courses"][:3]
        (dist_incomplete / "obchod" / "katalog.json").write_text(json.dumps(bad_katalog), encoding="utf-8")
        proc_incomplete = self._run_over_py(dist_incomplete)
        self.assertNotEqual(proc_incomplete.returncode, 0, "over.py musí vyžadovat všechny 4 kurzy v katalog.json.")

        # over.py musí odmítnout staré tlačítko 'Dokončit objednávku'
        dist_old_btn = self.tmp / "dist_old_btn"
        _build_valid_astro_dist(dist_old_btn, self.ceny, base="/")
        shop_html = dist_old_btn / "obchod" / "index.html"
        shop_html.write_text(
            shop_html.read_text(encoding="utf-8").replace("Objednat s povinností platby", "Dokončit objednávku"),
            encoding="utf-8",
        )
        proc_old_btn = self._run_over_py(dist_old_btn)
        self.assertNotEqual(proc_old_btn.returncode, 0, "over.py musí odmítnout nejednoznačné tlačítko 'Dokončit objednávku'.")

    def test_coi_button_and_vedouci_public_scope_without_forbidden_tokens(self) -> None:
        obchod_src = (self.PAGES_DIR / "obchod.astro").read_text(encoding="utf-8")
        self.assertIn("Objednat s povinností platby", obchod_src)
        self.assertNotIn("Dokončit objednávku", obchod_src)
        self.assertIn('src="./nakup.js?v=20261214i2"', obchod_src)

        vedouci_src = (self.PAGES_DIR / "akademie" / "vedouci-elektrotechnik.astro").read_text(encoding="utf-8")
        akademie_src = (self.PAGES_DIR / "akademie.astro").read_text(encoding="utf-8")
        elektro_src = (self.PAGES_DIR / "akademie" / "elektrotechnik-e2a.astro").read_text(encoding="utf-8")
        katalog_src = self.KATALOG_JSON.read_text(encoding="utf-8")

        required_phrase = "nepodléhá autorizaci podle jiného právního předpisu"
        for label, src in (
            ("vedouci-elektrotechnik.astro", vedouci_src),
            ("akademie.astro", akademie_src),
            ("elektrotechnik-e2a.astro", elektro_src),
            ("katalog.json", katalog_src),
        ):
            self.assertIn(required_phrase, src, f"{label} musí upřesnit rozsah projektování Vedoucího.")
            self.assertNotRegex(src, r"§|\b194/2022\b|\b250/2021\b|\b190/2022\b|\bČSN\b|\bISO\b|\bIEC\b", label)
            self.assertNotIn("Oprávnění TIČR E2A · Praha / Česká republika", src, label)

    def test_finance_vs_evidence_ledger_prevents_collisions_and_matches_js_hash(self) -> None:
        finance_dir = str(ROOT / "nasazeni" / "test" / "finance")
        if finance_dir not in sys.path:
            sys.path.insert(0, finance_dir)
        import tisk  # type: ignore

        vs_a = tisk.odvod_unikatni_vs("10000000001")
        vs_b = tisk.odvod_unikatni_vs("20000000001")
        self.assertEqual(len(vs_a), 10)
        self.assertEqual(len(vs_b), 10)
        self.assertNotEqual(vs_a, vs_b, "10000000001 a 20000000001 nesmí mít stejný VS.")
        self.assertEqual(tisk.odvod_unikatni_vs("90042"), "90042")

        with tisk.VsEvidenceLedger(":memory:") as ledger:
            alloc_a = ledger.allocate("order_10000000001", preferred_vs="10000000001")
            alloc_b = ledger.allocate("order_20000000001", preferred_vs="20000000001")
            self.assertEqual(alloc_a, vs_a)
            self.assertEqual(alloc_b, vs_b)
            self.assertNotEqual(alloc_a, alloc_b)
            # Idempotence pro stejnou objednávku
            self.assertEqual(ledger.allocate("order_10000000001", preferred_vs="10000000001"), alloc_a)
            # Přísná detekce kolize pro jinou objednávku se stejným VS
            with self.assertRaises(tisk.VsCollisionError):
                ledger.verify_unique("order_collision", alloc_a)
            # Alokátor při vynuceném shodném preferovaném VS přiřadí jiný volný 10místný VS
            resolved_c = ledger.allocate("order_forced_dup", preferred_vs=alloc_a)
            self.assertNotEqual(resolved_c, alloc_a)
            self.assertRegex(resolved_c, r"^[0-9]{10}$")

            spayd_a = tisk.spayd_pro_platbu("1490.00", "10000000001", order_ref="order_10000000001", vs_ledger=ledger)
            spayd_b = tisk.spayd_pro_platbu("1490.00", "20000000001", order_ref="order_20000000001", vs_ledger=ledger)
            self.assertIn(f"*X-VS:{alloc_a}", spayd_a)
            self.assertIn(f"*X-VS:{alloc_b}", spayd_b)
            self.assertNotEqual(spayd_a, spayd_b)

    @unittest.skipUnless(NODE_BIN is not None, "node runtime není na tomto hostiteli nainstalován")
    def test_node_runtime_wave_f_paid_status_privacy_4_courses_and_vs_parity(self) -> None:
        finance_dir = str(ROOT / "nasazeni" / "test" / "finance")
        if finance_dir not in sys.path:
            sys.path.insert(0, finance_dir)
        import tisk  # type: ignore

        expected_py_vs_1 = tisk.odvod_unikatni_vs("10000000001")
        expected_py_vs_2 = tisk.odvod_unikatni_vs("20000000001")

        harness = r"""
const assert = require("assert");
const fs = require("fs");
const vm = require("vm");

const code = fs.readFileSync(process.argv[1], "utf8");
const expectedPyVs1 = process.argv[2];
const expectedPyVs2 = process.argv[3];

function makeDomNode(id, tag, registry) {
    const node = {
        id: id || "",
        tagName: (tag || "div").toUpperCase(),
        _textContent: "",
        get textContent() { return this._textContent; },
        set textContent(v) { this._textContent = v == null ? "" : String(v); this.children = []; },
        value: "",
        placeholder: "",
        href: "",
        hidden: false,
        disabled: false,
        type: "",
        className: "",
        dataset: {},
        children: [],
        listeners: {},
        attrs: {},
        focused: false,
        scrolled: false,
        onclick: null,
        appendChild(child) { this.children.push(child); return child; },
        addEventListener(evt, fn) { (this.listeners[evt] = this.listeners[evt] || []).push(fn); },
        setAttribute(k, v) { this.attrs[k] = String(v); },
        focus() { this.focused = true; },
        scrollIntoView() { this.scrolled = true; },
    };
    if (id && registry) registry.set(id, node);
    return node;
}

function collectText(node) {
    if (!node) return "";
    return (node.textContent || "") + " " + (node.children || []).map(collectText).join(" ");
}

function findTag(node, tagName, acc) {
    acc = acc || [];
    if (!node) return acc;
    if (node.tagName === tagName) acc.push(node);
    (node.children || []).forEach((c) => findTag(c, tagName, acc));
    return acc;
}

function createHarness(pathname, searchQuery, localMap, sessionMap, fetchImpl) {
    const elements = new Map();
    [
        "katalog", "katalog-seznam", "kosik", "kosik-polozky", "kosik-vice-mist", "kosik-souhrn",
        "doprava", "celkem", "zakaznik-email", "zakaznik-jmeno", "zakaznik-telefon",
        "zakaznik-firma", "zakaznik-ico", "zakaznik-poznamka",
        "odeslat", "odeslat-chyba", "odeslat-stav", "potvrzeno", "potvrzeno-stav-platby",
        "doklad", "potvrzeno-detail", "potvrzeno-platba", "potvrzeno-kroky",
        "znovu-poslat-pristup", "otevrit-kurz-odkaz", "znovu-poslat-panel",
        "dohledani-objednavky", "posledni-objednavka-box", "dohledat-cislo",
        "dohledat-email", "dohledat-btn", "dohledat-vysledek", "novy", "opakovat", "stav"
    ].forEach((id) => makeDomNode(id, "div", elements));

    const winLocation = { pathname: pathname || "/obchod/", search: searchQuery || "", hash: "" };
    const sandbox = {
        console, Intl, URLSearchParams, Set, Map, Error, Number, String, Array, Object, JSON, Math,
        encodeURIComponent, setTimeout,
        window: {
            location: winLocation,
            history: {
                replaceState(_s, _t, nextUrl) {
                    const qIdx = nextUrl.indexOf("?");
                    winLocation.search = qIdx >= 0 ? nextUrl.slice(qIdx) : "";
                },
            },
        },
        sessionStorage: {
            getItem(k) { return sessionMap.has(k) ? sessionMap.get(k) : null; },
            setItem(k, v) { sessionMap.set(k, String(v)); },
            removeItem(k) { sessionMap.delete(k); },
        },
        localStorage: {
            getItem(k) { return localMap.has(k) ? localMap.get(k) : null; },
            setItem(k, v) { localMap.set(k, String(v)); },
            removeItem(k) { localMap.delete(k); },
        },
        document: {
            getElementById(id) { return elements.get(id) || null; },
            createElement(tag) { return makeDomNode("", tag, null); },
            createElementNS(_ns, tag) { return makeDomNode("", tag, null); },
            querySelectorAll() { return []; },
        },
        fetch: fetchImpl,
    };
    vm.createContext(sandbox);
    const savedOdeslat = elements.get("odeslat");
    elements.delete("odeslat");
    vm.runInContext(code, sandbox);
    elements.set("odeslat", savedOdeslat);
    return { sandbox, elements, localMap, sessionMap };
}

const allFourProducts = [
    { id: "p1", title: "Školení osob poučených", metadata: { course_shortname: "AKAD-POUCENA" }, variants: [{ id: "var_poucena", sku: "AKAD-POUCENA", calculated_price: { calculated_amount: 1490, currency_code: "czk" } }] },
    { id: "p2", title: "Elektrotechnik (E2A)", metadata: { course_shortname: "AKAD-E2A-ELEKTRO" }, variants: [{ id: "var_e2a", sku: "AKAD-E2A-ELEKTRO", calculated_price: { calculated_amount: 3900, currency_code: "czk" } }] },
    { id: "p3", title: "Vedoucí elektrotechnik (E2A)", metadata: { course_shortname: "AKAD-E2A-VEDOUCI" }, variants: [{ id: "var_vedouci", sku: "AKAD-E2A-VEDOUCI", calculated_price: { calculated_amount: 4900, currency_code: "czk" } }] },
    { id: "p4", title: "Trenažér RT", metadata: { course_shortname: "AKAD-TRENAZER-RT" }, variants: [{ id: "var_rt", sku: "AKAD-TRENAZER-RT", calculated_price: { calculated_amount: 2490, currency_code: "czk" } }] },
];

(async () => {
    // 1. Parita VS hashe mezi JS (nakup.js) a Pythonem (tisk.py)
    const sbVs = createHarness("/obchod/", "", new Map(), new Map(), async () => { throw new Error("no fetch"); });
    assert.strictEqual(sbVs.sandbox.normalizeSpaydVs("10000000001"), expectedPyVs1);
    assert.strictEqual(sbVs.sandbox.normalizeSpaydVs("20000000001"), expectedPyVs2);
    assert.notStrictEqual(expectedPyVs1, expectedPyVs2);

    // 2. Všechny 4 kurzy lze vložit do košíku jak z .cz (/obchod/), tak z .eu (/)
    for (const domainPath of ["/obchod/", "/"]) {
        for (const prod of allFourProducts) {
            const v = prod.variants[0];
            let createdVariant = null;
            const hCourse = createHarness(domainPath, "?kurz=" + v.sku + "&pridat=1", new Map(), new Map(), async (url, opts) => {
                const method = (opts && opts.method) || "GET";
                const body = opts && opts.body ? JSON.parse(opts.body) : null;
                if (url === "./katalog.json") return { ok: true, status: 200, json: async () => ({ publishable: "pk_test", region_id: "reg_cz" }) };
                if (url.startsWith("/store/products?")) return { ok: true, status: 200, json: async () => ({ products: allFourProducts }) };
                if (url === "/store/carts" && method === "POST") {
                    createdVariant = body.items[0].variant_id;
                    assert.strictEqual(body.email, undefined);
                    return { ok: true, status: 200, json: async () => ({ cart: { id: "cart_" + v.sku } }) };
                }
                if (url.startsWith("/store/carts/cart_" + v.sku + "?")) {
                    return {
                        ok: true, status: 200,
                        json: async () => ({
                            cart: {
                                id: "cart_" + v.sku,
                                email: null,
                                currency_code: "czk",
                                total: v.calculated_price.calculated_amount,
                                subtotal: v.calculated_price.calculated_amount,
                                shipping_total: 0,
                                items: [{ id: "li_1", variant_id: v.id, variant_sku: v.sku, quantity: 1, title: prod.title, unit_price: v.calculated_price.calculated_amount, requires_shipping: false }],
                            },
                        }),
                    };
                }
                throw new Error("Unexpected fetch: " + method + " " + url);
            });
            await hCourse.sandbox.load();
            assert.strictEqual(createdVariant, v.id, "Kurz " + v.sku + " se musí přidat do košíku na " + domainPath);
            assert.strictEqual(hCourse.elements.get("kosik").hidden, false);
        }
    }

    // 3. Simulovaná plná úhrada ('captured' / 1490 Kč): uloží 'paid', skryje QR i výzvu k platbě, po reloadu i na jiném zařízení zůstane uhrazena
    const sessionPaid = new Map();
    const localPaid = new Map();
    let orderLookupCalls = 0;
    const paidFetch = async (url, opts) => {
        const method = (opts && opts.method) || "GET";
        if (url === "./katalog.json") return { ok: true, status: 200, json: async () => ({ publishable: "pk_test", region_id: "reg_cz" }) };
        if (url.startsWith("/store/products?")) return { ok: true, status: 200, json: async () => ({ products: allFourProducts }) };
        if (url === "/store/carts" && method === "POST") return { ok: true, status: 200, json: async () => ({ cart: { id: "cart_paid_1" } }) };
        if (url.startsWith("/store/carts/cart_paid_1?")) {
            return {
                ok: true, status: 200,
                json: async () => ({
                    cart: {
                        id: "cart_paid_1",
                        email: "platce@priklad.cz",
                        currency_code: "czk",
                        total: 1490,
                        subtotal: 1490,
                        shipping_total: 0,
                        items: [{ id: "li_p", variant_id: "var_poucena", variant_sku: "AKAD-POUCENA", quantity: 1, title: "Školení osob poučených", unit_price: 1490, requires_shipping: false }],
                    },
                }),
            };
        }
        if (url === "/store/carts/cart_paid_1" && method === "POST") return { ok: true, status: 200, json: async () => ({ cart: { id: "cart_paid_1" } }) };
        if (url === "/store/payment-collections") return { ok: true, status: 200, json: async () => ({ payment_collection: { id: "pc_paid", payment_sessions: [] } }) };
        if (url === "/store/payment-collections/pc_paid/payment-sessions") return { ok: true, status: 200, json: async () => ({}) };
        if (url === "/store/carts/cart_paid_1/complete") {
            return {
                ok: true, status: 200,
                json: async () => ({
                    type: "order",
                    order: {
                        id: "order_paid_1",
                        display_id: 90111,
                        total: 1490,
                        currency_code: "czk",
                        payment_status: "captured",
                        summary: { paid_total: 1490, current_order_total: 1490, pending_difference: 0 },
                    },
                }),
            };
        }
        if (url.startsWith("/store/orders/order_paid_1?")) {
            orderLookupCalls += 1;
            return {
                ok: true, status: 200,
                json: async () => ({
                    order: {
                        id: "order_paid_1",
                        display_id: 90111,
                        email: "platce@priklad.cz",
                        total: 1490,
                        currency_code: "czk",
                        payment_status: "captured",
                        summary: { paid_total: 1490, current_order_total: 1490, pending_difference: 0 },
                    },
                }),
            };
        }
        throw new Error("Unexpected fetch: " + method + " " + url);
    };

    const hPaid = createHarness("/obchod/", "?kurz=AKAD-POUCENA&pridat=1", localPaid, sessionPaid, paidFetch);
    await hPaid.sandbox.load();
    hPaid.elements.get("zakaznik-jmeno").value = "Jan Platící";
    hPaid.elements.get("zakaznik-email").value = "platce@priklad.cz";
    await hPaid.sandbox.checkout();

    const storedSession = JSON.parse(sessionPaid.get("polarita-obchod-v2"));
    const storedLocal = JSON.parse(localPaid.get("polarita-obchod-posledni-objednavka-v1"));
    assert.strictEqual(storedSession.order.payment_status, "paid", "Captured objednávka nesmí uložit unpaid.");
    assert.strictEqual(storedLocal.payment_status, "paid", "LocalStorage musí uložit paid.");
    assert.strictEqual(hPaid.elements.get("potvrzeno-platba").hidden, true, "U zaplacené objednávky musí být QR a výzva k platbě skryty.");
    assert.strictEqual(findTag(hPaid.elements.get("potvrzeno-platba"), "SVG").length, 0, "U zaplacené objednávky nesmí být vykreslen QR kód.");
    assert.ok(!hPaid.elements.get("potvrzeno-stav-platby").textContent.includes("Zbývá zaplatit"));
    assert.ok(hPaid.elements.get("potvrzeno-stav-platby").textContent.includes("plně uhrazena"));

    // Simulace reloadu i když byl v sessionStorage dříve uložen stav 'unpaid' -> prohlížeč živě ověří /store/orders/order_paid_1 a skryje QR!
    sessionPaid.set("polarita-obchod-v2", JSON.stringify({
        order: Object.assign({}, storedSession.order, { payment_status: "unpaid" }),
    }));
    const hPaidReload = createHarness("/obchod/", "", localPaid, sessionPaid, paidFetch);
    await hPaidReload.sandbox.load();
    assert.ok(orderLookupCalls >= 1, "Reload musí živě dotázat /store/orders/{id}.");
    assert.strictEqual(JSON.parse(sessionPaid.get("polarita-obchod-v2")).order.payment_status, "paid");
    assert.strictEqual(hPaidReload.elements.get("potvrzeno-platba").hidden, true);
    assert.strictEqual(findTag(hPaidReload.elements.get("potvrzeno-platba"), "SVG").length, 0);

    // Normalizace: 'authorized' + captured payment nebo paid_total >= total -> 'paid'
    assert.strictEqual(hPaidReload.sandbox.normalizePaymentStatus({
        total: 1490,
        payment_status: "authorized",
        payment_collections: [{ status: "captured", captured_amount: 1490 }],
    }), "paid");
    assert.strictEqual(hPaidReload.sandbox.normalizePaymentStatus({
        total: 1490,
        payment_status: "not_paid",
        paid_total: 1490,
    }), "paid");

    // 4. „Začít nový nákup“ privacy leak: vymaže všechna kontaktní pole i úložiště a další košík je striktně anonymní
    const sessionPriv = new Map();
    const localPriv = new Map();
    const cartCreates = [];
    let cartSeq = 0;
    const privFetch = async (url, opts) => {
        const method = (opts && opts.method) || "GET";
        const body = opts && opts.body ? JSON.parse(opts.body) : null;
        if (url === "./katalog.json") return { ok: true, status: 200, json: async () => ({ publishable: "pk_test", region_id: "reg_cz" }) };
        if (url.startsWith("/store/products?")) return { ok: true, status: 200, json: async () => ({ products: allFourProducts }) };
        if (url === "/store/carts" && method === "POST") {
            cartSeq += 1;
            cartCreates.push(body);
            return { ok: true, status: 200, json: async () => ({ cart: { id: "cart_priv_" + cartSeq } }) };
        }
        if (url.startsWith("/store/carts/cart_priv_")) {
            const cid = url.split("/")[3].split("?")[0];
            if (url.endsWith("/complete")) {
                return { ok: true, status: 200, json: async () => ({ type: "order", order: { id: "order_priv_1", display_id: 90222, total: 1490, currency_code: "czk", payment_status: "not_paid" } }) };
            }
            if (method === "POST") return { ok: true, status: 200, json: async () => ({ cart: { id: cid } }) };
            return {
                ok: true, status: 200,
                json: async () => ({
                    cart: {
                        id: cid,
                        email: null,
                        currency_code: "czk",
                        total: 1490,
                        subtotal: 1490,
                        shipping_total: 0,
                        items: [{ id: "li_1", variant_id: "var_poucena", variant_sku: "AKAD-POUCENA", quantity: 1, title: "Školení osob poučených", unit_price: 1490, requires_shipping: false }],
                    },
                }),
            };
        }
        if (url === "/store/payment-collections") return { ok: true, status: 200, json: async () => ({ payment_collection: { id: "pc_priv", payment_sessions: [] } }) };
        if (url === "/store/payment-collections/pc_priv/payment-sessions") return { ok: true, status: 200, json: async () => ({}) };
        if (url.startsWith("/store/orders/order_priv_1?")) {
            return { ok: true, status: 200, json: async () => ({ order: { id: "order_priv_1", display_id: 90222, total: 1490, currency_code: "czk", payment_status: "not_paid" } }) };
        }
        throw new Error("Unexpected fetch: " + method + " " + url);
    };

    const hPriv = createHarness("/obchod/", "", localPriv, sessionPriv, privFetch);
    await hPriv.sandbox.load();
    await hPriv.sandbox.addToCart("var_poucena", "Školení osob poučených", null);
    hPriv.elements.get("zakaznik-jmeno").value = "Jan První";
    hPriv.elements.get("zakaznik-email").value = "jan.prvni@priklad.cz";
    hPriv.elements.get("zakaznik-telefon").value = "+420777111222";
    hPriv.elements.get("zakaznik-firma").value = "První Firma s.r.o.";
    hPriv.elements.get("zakaznik-ico").value = "12345678";
    hPriv.elements.get("zakaznik-poznamka").value = "Poznámka zákazníka 1";
    hPriv.elements.get("dohledat-cislo").value = "90222";
    hPriv.elements.get("dohledat-email").value = "jan.prvni@priklad.cz";
    await hPriv.sandbox.checkout();

    // Simulace kliknutí na „Začít nový nákup“
    await hPriv.sandbox.startNewPurchase();
    for (const fid of [
        "zakaznik-email", "zakaznik-jmeno", "zakaznik-telefon",
        "zakaznik-firma", "zakaznik-ico", "zakaznik-poznamka",
        "dohledat-cislo", "dohledat-email"
    ]) {
        assert.strictEqual(hPriv.elements.get(fid).value, "", "Pole " + fid + " musí být po 'Začít nový nákup' prázdné.");
    }
    assert.strictEqual(localPriv.get("polarita-obchod-posledni-objednavka-v1"), undefined, "Persisted order musí být smazán.");
    assert.strictEqual(hPriv.elements.get("posledni-objednavka-box").hidden, true);
    assert.strictEqual(hPriv.elements.get("potvrzeno").hidden, true);

    // Další přidání kurzu do košíku nesmí poslat starý e-mail předchozího zákazníka
    await hPriv.sandbox.addToCart("var_e2a", "Elektrotechnik (E2A)", null);
    assert.strictEqual(cartCreates.length, 2);
    assert.strictEqual(cartCreates[1].email, undefined, "Nový košík po 'Začít nový nákup' musí být striktně anonymní!");
})().catch((err) => {
    console.error(err);
    process.exit(1);
});
"""
        proc = subprocess.run(
            [NODE_BIN, "-e", harness, str(NAKUP_JS), expected_py_vs_1, expected_py_vs_2],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + "\n" + proc.stderr)

    @unittest.skipUnless(NODE_BIN is not None, "node runtime není na tomto hostiteli nainstalován")
    def test_node_runtime_kalkulacka_svj_updates_on_input_and_beforeprint(self) -> None:
        calc_astro = (self.PAGES_DIR / "kalkulacka-svj.astro").read_text(encoding="utf-8")
        match = re.search(
            r'<script[^>]*data-polarita-calculator="svj"[^>]*>(.*?)</script>',
            calc_astro,
            flags=re.DOTALL,
        )
        self.assertIsNotNone(match, "Inline skript kalkulačky SVJ nebyl nalezen.")
        calc_js = match.group(1)

        harness = r"""
const assert = require("assert");
const vm = require("vm");

const calcCode = process.argv[1];

function makeNode(id, tag) {
    return {
        id: id || "",
        tagName: (tag || "div").toUpperCase(),
        _textContent: "",
        get textContent() { return this._textContent; },
        set textContent(v) { this._textContent = v == null ? "" : String(v); this.children = []; },
        hidden: true,
        className: "",
        href: "",
        target: "",
        rel: "",
        type: "",
        attrs: {},
        children: [],
        listeners: {},
        appendChild(c) { this.children.push(c); return c; },
        addEventListener(evt, fn) { (this.listeners[evt] = this.listeners[evt] || []).push(fn); },
        setAttribute(k, v) { this.attrs[k] = String(v); },
        getAttribute(k) { return this.attrs[k] || null; },
        scrollIntoView() {},
    };
}

function collectText(node) {
    if (!node) return "";
    return (node.textContent || "") + " " + (node.children || []).map(collectText).join(" ");
}

function findTag(node, tagName, acc) {
    acc = acc || [];
    if (!node) return acc;
    if (node.tagName === tagName) acc.push(node);
    (node.children || []).forEach((c) => findTag(c, tagName, acc));
    return acc;
}

const formFields = {
    subjekt: { value: "svj" },
    revize: { value: "po-lhute" },
    kwh: { value: "12000" },
    cena: { value: "5.50" },
    procent: { value: "10" },
};
const form = makeNode("kalkulacka-svj-form", "form");
form.elements = formFields;
const errBox = makeNode("kalkulacka-svj-chyba", "p");
const outBox = makeNode("kalkulacka-svj-vysledek", "section");

const winListeners = {};
let printCalls = 0;
let printedSnapshot = "";

const sandbox = {
    console, Intl, Math, Number, String, Array, Object, Boolean, RegExp,
    FormData: class {
        constructor(f) { this.f = f; }
        get(k) { return this.f.elements[k] ? this.f.elements[k].value : null; }
    },
    window: {
        addEventListener(evt, fn) { (winListeners[evt] = winListeners[evt] || []).push(fn); },
        print() {
            printCalls += 1;
            printedSnapshot = collectText(outBox);
        },
    },
    document: {
        currentScript: { getAttribute(k) { return k === "data-base" ? "/" : null; } },
        getElementById(id) {
            if (id === "kalkulacka-svj-form") return form;
            if (id === "kalkulacka-svj-chyba") return errBox;
            if (id === "kalkulacka-svj-vysledek") return outBox;
            return null;
        },
        createElement(tag) { return makeNode("", tag); },
        createTextNode(txt) { return { tagName: "#TEXT", textContent: String(txt), children: [] }; },
    },
};

vm.createContext(sandbox);
vm.runInContext(calcCode, sandbox);

// 1. Výpočet 12 000 kWh * 5,50 * 10 % = 6 600 Kč
form.listeners.submit[0]({ preventDefault() {} });
assert.strictEqual(outBox.hidden, false);
assert.strictEqual(outBox.attrs["data-uspora-kc"], "6600");
assert.ok(collectText(outBox).includes("6\u00a0600 Kč") || collectText(outBox).includes("6 600 Kč"));

// 2. Změna na 24 000 kWh -> input listener okamžitě přepočítá na 13 200 Kč
formFields.kwh.value = "24000";
form.listeners.input[0]({});
assert.strictEqual(outBox.attrs["data-uspora-kc"], "13200");
const afterInput = collectText(outBox);
assert.ok(afterInput.includes("13\u00a0200 Kč") || afterInput.includes("13 200 Kč"), afterInput);

// 3. Změna na 36 000 kWh BEZ input eventu + klik na tlačítko Tisk -> přepočítá na 19 800 Kč PŘED window.print()
formFields.kwh.value = "36000";
const printBtn = findTag(outBox, "BUTTON")[0];
assert.ok(printBtn);
printBtn.listeners.click[0]();
assert.strictEqual(printCalls, 1);
assert.strictEqual(outBox.attrs["data-uspora-kc"], "19800");
assert.ok(printedSnapshot.includes("19\u00a0800 Kč") || printedSnapshot.includes("19 800 Kč"), printedSnapshot);

// 4. Změna zpět na 24 000 kWh BEZ input eventu + window beforeprint -> přepočítá na 13 200 Kč
formFields.kwh.value = "24000";
assert.ok(Array.isArray(winListeners.beforeprint) && winListeners.beforeprint.length >= 1);
winListeners.beforeprint[0]();
assert.strictEqual(outBox.attrs["data-uspora-kc"], "13200");
const afterBeforePrint = collectText(outBox);
assert.ok(afterBeforePrint.includes("13\u00a0200 Kč") || afterBeforePrint.includes("13 200 Kč"), afterBeforePrint);

// 5. Neplatný vstup před tiskem -> skryje zastaralý výsledek a nezavolá window.print()
formFields.kwh.value = "";
const printBtn2 = findTag(outBox, "BUTTON")[0];
printBtn2.listeners.click[0]();
assert.strictEqual(outBox.hidden, true, "Zastaralý výsledek se nesmí zobrazovat ani tisknout pro neplatný vstup.");
assert.strictEqual(errBox.hidden, false);
assert.strictEqual(printCalls, 1, "Neplatný vstup nesmí spustit window.print().");
"""
        proc = subprocess.run(
            [NODE_BIN, "-e", harness, calc_js],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + "\n" + proc.stderr)


if __name__ == "__main__":
    unittest.main()
