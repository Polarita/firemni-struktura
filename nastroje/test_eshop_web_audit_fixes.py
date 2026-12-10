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


def _build_valid_astro_dist(dist_dir: Path, ceny: dict) -> list[str]:
    """Vytvoří kompletní 26souborový výstup Astro odpovídající všem kontrolám over.py."""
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
            '<script src="/web-test/souhlas.js" defer></script>'
            f"{schema}</head><body>{body}</body></html>"
        )

    files: dict[str, str | bytes] = {
        "index.html": page_html(
            '<a href="/web-test/kalkulacka-svj/">Kalkulačka</a>'
            '<a href="/konfigurator">Konfigurátor</a>'
            '<a href="/web-test/prevzeti-sanonu/">Převzetí</a>'
            '<a href="/web-test/sluzby/">Služby</a>'
            '<a href="/web-test/faq/">FAQ</a>'
            '<a href="/web-test/clanky/">Články</a>'
            f"<p>{visible_tariffs}</p>",
            home_graph,
        ),
        "sluzby/index.html": page_html("<h1>Služby</h1>"),
        "projekce-a-revize/index.html": page_html("<h1>Projekce a revize</h1>"),
        "rozvadece/index.html": page_html("<h1>Rozváděče</h1>"),
        "elektromobilita-dlm/index.html": page_html("<h1>Elektromobilita</h1>"),
        "akademie/index.html": page_html("<h1>Akademie</h1>"),
        "o-nas/index.html": page_html("<h1>O nás</h1>"),
        "faq/index.html": page_html("<h1>FAQ</h1>", faq_graph),
        "clanky/index.html": page_html("<h1>Články</h1>"),
        "clanky/wallboxy-svj-dlm/index.html": page_html("<h1>Wallboxy</h1>", article_graph),
        "clanky/revize-svj-odpovednost/index.html": page_html("<h1>Revize SVJ</h1>", article_graph),
        "prevzeti-sanonu/index.html": page_html(
            '<a href="/lhutnik-test/spisy">Spisy</a>',
            transfer_graph,
        ),
        "kalkulacka-svj/index.html": page_html("<h1>Model roční úspory</h1>"),
        "obchod/index.html": (
            '<!doctype html><html lang="cs"><head>'
            '<script src="./nakup.js?v=20261209" defer></script>'
            '</head><body><button id="odeslat">Dokončit</button></body></html>'
        ),
        "obchod/nakup.js": NAKUP_JS.read_text(encoding="utf-8"),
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
        self.assertEqual(len(expected_files), 26)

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


if __name__ == "__main__":
    unittest.main()
