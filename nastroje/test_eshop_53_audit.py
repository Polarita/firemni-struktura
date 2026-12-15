#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Komplexní regresní testy pro vlnu H-1 (Polarita-5.5) pokrývající všech 5 nálezů auditu 5.2:

1. P1-01 (`nakup.js` + `obchod.astro`):
   - Storno má přednost před nezaplaceno (`status === "canceled"` / `payment_status === "canceled"`).
   - Neznámá zaplacená částka u částečné úhrady (`partially_paid` / `partial` bez kladného `paid_total`) skryje QR a nabídne `#znovu-overit-platbu`.
   - Výpadek katalogu (`./katalog.json` HTTP 503) / ruční dohledání uloženého dokladu nikdy negeneruje QR bez živého ověření `GET /store/orders/{id}`.
2. P1-02 (`vs-evidence.ts`, `route.ts`, `middlewares.ts`, `tisk.py`, `polarita_info_posta.py`):
   - Zachování obou historických tvarů VS (`metadata.variable_symbol`, `metadata.vs`) bez přepisu (`74601` nesmí přepsat na `95205`).
   - Rezervace historických VS z `public."order"`, aby je nemohla získat nová objednávka (`95207`).
   - Detekce kolize dvou objednávek na stejném historickém VS -> předání účetní (`3601`), bez připsání špatné objednávce.
   - `tisk.py`: `spayd_pro_platbu` a `resolve_authoritative_vs` zachovávají historické VS a hlásí kolizi při předání evidence.
3. P1-03 (`polarita_info_posta.py`):
   - Souběh dvou splátek (`500 Kč` + `990 Kč` na `1 490 Kč`) v obou pořadích přes 2 vlákna -> vždy dluh `0 Kč`, stav `paid`, přesně 1 zápis do kurzu.
   - Transakční SQL `PgMedusaOrderPaymentStore` zamyká řádek `FOR UPDATE`, vkládá `ON CONFLICT DO NOTHING` a počítá `SUM(amount_hellers)` z evidence.
4. P1-04 (`polarita_info_posta.py`):
   - Při dočasné chybě DB se IMAP UID / Message-ID neoznačí jako trvale zpracované a další běh e-mail znovu zpracuje.
   - Při chybě zápisu do kurzu (`on_enrol`) opakování platby nezapočítá platbu podruhé, ale chybějící zápis provede a uloží až po potvrzení.
   - Záporné odpovědi `on_enrol` (`False`, `None`, `{}`, `{"ok": False}`, `{"enrolled": False}`, výjimka) se nikdy nevykládají jako úspěch.
   - Všechny vstupní body synchronizace (`sync_info_mailbox`, `main`) předávají funkci zápisu `enrol_paid_order_in_moodle`.
   - Stornovaná objednávka nikdy nevolá zápis do kurzu -> předá k vyrovnání / refundaci (`3601`).
5. P2-13 (`polarita_info_posta.py`):
   - Parser částky přečte `"1.490,00 Kč"` přesně jako `1490.00` (nikoli `490.00`), zachová mezery/NBSP a nejednoznačné/poškozené formáty fail-closed odmítne.
"""

from __future__ import annotations

from email.message import EmailMessage
import inspect
import json
from pathlib import Path
import re
import shutil
import subprocess
import sys
import threading
import unittest

ROOT = Path(__file__).resolve().parents[1]
WEB_DIR = ROOT / "nasazeni" / "test" / "web"
MEDUSA_DIR = ROOT / "nasazeni" / "test" / "medusa"
FINANCE_DIR = ROOT / "nasazeni" / "test" / "finance"
PROD_DIR = ROOT / "nasazeni" / "produkce"
NAKUP_JS = WEB_DIR / "public" / "obchod" / "nakup.js"
OBCHOD_ASTRO = WEB_DIR / "src" / "pages" / "obchod.astro"
VS_EVIDENCE_TS = MEDUSA_DIR / "src" / "lib" / "vs-evidence.ts"

for _p in (str(FINANCE_DIR), str(PROD_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import polarita_info_posta as info_posta  # noqa: E402
import tisk  # noqa: E402


def _find_node() -> str | None:
    found = shutil.which("node")
    if found:
        return found
    for candidate in (
        Path("/srv/polarita/infra/medusa-test/distribuce/node-v26.13.1-linux-x64/bin/node"),
        Path("/srv/polarita/infra/paperclip-test/distribuce/node-v24.22.3-linux-x64/bin/node"),
    ):
        if candidate.is_file():
            return str(candidate)
    return None


NODE_BIN = _find_node()


def _make_raw_email(
    *,
    sender: str,
    subject: str,
    body: str,
    message_id: str,
    to_addr: str = "info@polarita.cz",
    auth_results: str = "mx.polarita.cz; dkim=pass header.d=csas.cz; spf=pass smtp.mailfrom=info@csas.cz",
) -> bytes:
    msg = EmailMessage()
    msg["From"] = sender
    msg["To"] = to_addr
    msg["Subject"] = subject
    msg["Date"] = "Mon, 14 Dec 2026 11:30:00 +0100"
    msg["Message-ID"] = message_id
    if auth_results:
        msg["Authentication-Results"] = auth_results
    msg.set_content(body, subtype="plain", charset="utf-8")
    return msg.as_bytes()


def _make_cs_avizo_email(
    *,
    amount_text: str,
    vs: str,
    tx_id: str | None,
    message_id: str,
    imap_uid: int,
    auth_results: str = "mx.polarita.cz; dkim=pass header.d=csas.cz; spf=pass smtp.mailfrom=info@csas.cz",
) -> tuple[bytes, info_posta.ParsedEmailMessage]:
    tx_line = f"ID transakce: {tx_id}\n" if tx_id else ""
    raw = _make_raw_email(
        sender="George Business <info@csas.cz>",
        subject=f"Česká spořitelna — Avízo o příchozí platbě na účet 6359094389/0800 ({tx_id or 'bez-id'})",
        body=(
            "Dobrý den,\n"
            "na váš účet 6359094389/0800 (CZ55 0800 0000 0063 5909 4389) byla připsána příchozí platba.\n"
            f"Částka: {amount_text}\n"
            f"Variabilní symbol: {vs}\n"
            "Datum zaúčtování: 14.12.2026\n"
            "Protiúčet: 19-123456789/0100\n"
            "Název protistrany: Petr Novotný\n"
            f"{tx_line}"
        ),
        message_id=message_id,
        auth_results=auth_results,
    )
    return raw, info_posta.parse_rfc822_email(raw, imap_uid=imap_uid)


class _FakeImapClient:
    """Read-only IMAP stub pro deterministické testy `sync_info_mailbox`."""

    def __init__(self, messages: dict[int, bytes]) -> None:
        self._messages = dict(messages)
        self.selected_readonly = False

    def login(self, _user: str, _password: str) -> tuple[str, list[bytes]]:
        return "OK", [b"Logged in"]

    def select(self, _mailbox: str, readonly: bool = False) -> tuple[str, list[bytes]]:
        self.selected_readonly = bool(readonly)
        return "OK", [str(len(self._messages)).encode("ascii")]

    def uid(self, command: str, *args: str) -> tuple[str, list]:
        cmd = command.upper()
        if cmd == "SEARCH":
            uids = " ".join(str(u) for u in sorted(self._messages)).encode("ascii")
            return "OK", [uids]
        if cmd == "FETCH":
            uid_spec = args[0]
            wanted = [int(x) for x in uid_spec.split(",") if x.strip().isdigit()]
            items: list = []
            for uid in wanted:
                raw = self._messages.get(uid)
                if raw is None:
                    continue
                header = f'{uid} (UID {uid} INTERNALDATE "14-Dec-2026 11:30:00 +0100" BODY[] {{{len(raw)}}})'.encode("ascii")
                items.append((header, raw))
                items.append(b")")
            return "OK", items
        raise AssertionError(f"Neočekávaný IMAP příkaz: {command}")

    def logout(self) -> tuple[str, list[bytes]]:
        return "BYE", [b"Logout"]


class TestP101EshopClientPaymentGuards(unittest.TestCase):
    """P1-01: Storno, neznámá částečná částka a výpadek katalogu / dohledání v `nakup.js`."""

    def test_static_cachebuster_and_storno_styles(self) -> None:
        obchod_src = OBCHOD_ASTRO.read_text(encoding="utf-8")
        js_src = NAKUP_JS.read_text(encoding="utf-8")
        self.assertIn('src="./nakup.js?v=20261214i2"', obchod_src)
        self.assertIn('id="dohledat-form"', obchod_src)
        self.assertIn("platba-vyzva-storno", obchod_src)
        self.assertIn("isCanceled", js_src)
        self.assertIn("isPartialStatusWithoutAmount", js_src)
        self.assertIn("ensureCatalogConfig", js_src)
        self.assertIn("isCartCompletedConflictError", js_src)
        self.assertIn("syncEuCrossDomainLinks", js_src)

    @unittest.skipUnless(NODE_BIN is not None, "node runtime není na tomto hostiteli nainstalován")
    def test_node_runtime_p101_storno_unknown_partial_and_catalog_outage(self) -> None:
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
        onclick: null,
        appendChild(child) { this.children.push(child); return child; },
        addEventListener(evt, fn) { (this.listeners[evt] = this.listeners[evt] || []).push(fn); },
        setAttribute(k, v) { this.attrs[k] = String(v); },
        focus() {},
        scrollIntoView() {},
    };
    if (id && registry) registry.set(id, node);
    return node;
}

function collectText(node) {
    if (!node) return "";
    return (node.textContent || "") + " " + (node.children || []).map(collectText).join(" ");
}

function findNodes(node, pred, acc) {
    acc = acc || [];
    if (!node) return acc;
    if (pred(node)) acc.push(node);
    (node.children || []).forEach((c) => findNodes(c, pred, acc));
    return acc;
}

function createHarness(fetchImpl, sessionMap, localMap, initConfig) {
    const elements = new Map();
    [
        "katalog", "katalog-seznam", "kosik", "kosik-polozky", "kosik-vice-mist", "kosik-souhrn",
        "doprava", "celkem", "zakaznik-email", "zakaznik-jmeno",
        "odeslat", "odeslat-chyba", "odeslat-stav", "odeslat-opakovat-box", "odeslat-znovu",
        "potvrzeno", "potvrzeno-stav-platby", "doklad", "potvrzeno-detail",
        "potvrzeno-platba", "potvrzeno-kroky", "znovu-poslat-pristup", "otevrit-kurz-odkaz",
        "znovu-poslat-panel", "dohledani-objednavky", "posledni-objednavka-box",
        "dohledat-cislo", "dohledat-email", "dohledat-btn", "dohledat-vysledek",
        "novy", "opakovat", "stav"
    ].forEach((id) => {
        const n = makeDomNode(id, "div", elements);
        if (id === "potvrzeno" || id === "kosik" || id === "posledni-objednavka-box") {
            n.hidden = true;
        }
    });

    const sMap = sessionMap || new Map();
    const lMap = localMap || new Map();
    const sandbox = {
        console, Intl, URLSearchParams, Set, Map, Error, Number, String, Array, Object, JSON, Math, Date,
        encodeURIComponent, setTimeout,
        performance: { now() { return 100; } },
        window: { location: { pathname: "/obchod/", search: "", hash: "" }, history: { replaceState() {} } },
        sessionStorage: {
            getItem(k) { return sMap.has(k) ? sMap.get(k) : null; },
            setItem(k, v) { sMap.set(k, String(v)); },
            removeItem(k) { sMap.delete(k); },
        },
        localStorage: {
            getItem(k) { return lMap.has(k) ? lMap.get(k) : null; },
            setItem(k, v) { lMap.set(k, String(v)); },
            removeItem(k) { lMap.delete(k); },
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
    if (initConfig !== false) {
        vm.runInContext('config = { publishable: "pk_test", region_id: "reg_cz" };', sandbox);
    }
    return { sandbox, elements, sMap, lMap };
}

(async () => {
    // === 1. STORNO MÁ PŘEDNOST PŘED NEZAPLACENO ===
    const h1 = createHarness(async () => { throw new Error("no fetch"); });
    const canceledOrder = {
        id: "ord_canceled_1",
        display_id: 95001,
        status: "canceled",
        payment_status: "not_paid",
        total: 1490,
        currency_code: "czk",
        email: "storno@priklad.cz",
        items: [{ title: "Školení osob poučených", sku: "AKAD-POUCENA", quantity: 1 }],
    };
    const psCanceled = h1.sandbox.computeOrderPaymentState(canceledOrder);
    assert.strictEqual(psCanceled.status, "canceled");
    assert.strictEqual(psCanceled.isCanceled, true);
    assert.strictEqual(psCanceled.showQr, false);
    assert.strictEqual(psCanceled.showPaymentPrompt, false);
    assert.strictEqual(psCanceled.remainingDue, 0);
    assert.strictEqual(h1.sandbox.buildSpaydString(canceledOrder), "");

    h1.sandbox.receipt(canceledOrder);
    const canceledBanner = h1.elements.get("potvrzeno-stav-platby").textContent;
    assert.ok(canceledBanner.includes("stornována"), "Banner musí jasně oznámit storno: " + canceledBanner);
    assert.ok(!canceledBanner.includes("Zbývá zaplatit"), "Stornovaná objednávka nesmí psát 'Zbývá zaplatit'.");
    assert.strictEqual(h1.elements.get("potvrzeno-platba").hidden, true, "Platební údaje musí být skryty.");
    assert.strictEqual(findNodes(h1.elements.get("potvrzeno-platba"), (n) => n.tagName === "SVG").length, 0);
    assert.ok(!collectText(h1.elements.get("potvrzeno-kroky")).includes("Zbývá zaplatit"));

    // Také payment_status === "canceled" bez status === "canceled"
    const psPayCanceled = h1.sandbox.computeOrderPaymentState({
        id: "ord_canceled_2",
        display_id: 95002,
        status: "pending",
        payment_status: "canceled",
        total: 1490,
        currency_code: "czk",
    });
    assert.strictEqual(psPayCanceled.isCanceled, true);
    assert.strictEqual(psPayCanceled.showQr, false);

    // mergeOrderSnapshot musí zachovat status: "canceled" ze serveru
    const mergedCanceled = h1.sandbox.mergeOrderSnapshot(
        { id: "ord_canceled_3", display_id: 95003, total: 1490, payment_status: "unpaid" },
        { id: "ord_canceled_3", display_id: 95003, total: 1490, status: "canceled", payment_status: "not_paid" }
    );
    assert.strictEqual(mergedCanceled.status, "canceled");
    assert.strictEqual(mergedCanceled.payment_status, "canceled");
    assert.strictEqual(h1.sandbox.computeOrderPaymentState(mergedCanceled).showQr, false);

    // === 2. NEZNÁMÁ ZAPLACENÁ ČÁSTKA U ČÁSTEČNÉ ÚHRADY ===
    for (const badPartial of [
        { id: "ord_p_missing", display_id: 95011, total: 1490, payment_status: "partially_paid", currency_code: "czk" },
        { id: "ord_p_null", display_id: 95012, total: 1490, payment_status: "partial", paid_total: null, currency_code: "czk" },
        { id: "ord_p_zero", display_id: 95013, total: 1490, payment_status: "partially_captured", paid_total: 0, currency_code: "czk" },
        { id: "ord_p_nan", display_id: 95014, total: 1490, payment_status: "partially_paid", paid_total: "neznama", currency_code: "czk" },
    ]) {
        const psBad = h1.sandbox.computeOrderPaymentState(badPartial);
        assert.strictEqual(psBad.status, "unverified", "Neznámá částečná platba musí být unverified: " + badPartial.id);
        assert.strictEqual(psBad.isUnverified, true);
        assert.strictEqual(psBad.showQr, false, "Nesmí zobrazit QR na plnou cenu: " + badPartial.id);
        assert.strictEqual(psBad.showPaymentPrompt, false);
        assert.strictEqual(h1.sandbox.buildSpaydString(badPartial), "");

        h1.sandbox.receipt(badPartial);
        const svgs = findNodes(h1.elements.get("potvrzeno-platba"), (n) => n.tagName === "SVG");
        assert.strictEqual(svgs.length, 0, "Nesmí vykreslit QR SVG: " + badPartial.id);
        const retryBtns = findNodes(h1.elements.get("potvrzeno-platba"), (n) => n.id === "znovu-overit-platbu");
        assert.strictEqual(retryBtns.length, 1, "Musí nabídnout tlačítko #znovu-overit-platbu: " + badPartial.id);
    }

    // === 3. VÝPADEK KATALOGU + RUČNÍ DOHLEDÁNÍ ULOŽENÉHO DOKLADU BEZ ŽIVÉHO OVĚŘENÍ ===
    let catalogUp = false;
    let serverOrderMode = "active_unpaid";
    let orderFetchCount = 0;
    const lOutage = new Map();
    lOutage.set("polarita-obchod-posledni-objednavka-v1", JSON.stringify({
        id: "ord_cat_outage",
        display_id: 95099,
        total: 1490,
        currency_code: "czk",
        payment_status: "unpaid",
        email: "klient@priklad.cz",
        items: [{ title: "Školení osob poučených", sku: "AKAD-POUCENA", quantity: 1 }],
    }));

    const outageFetch = async (url) => {
        if (url === "./katalog.json") {
            if (!catalogUp) {
                return { ok: false, status: 503, json: async () => ({ message: "Catalog down" }) };
            }
            return { ok: true, status: 200, json: async () => ({ publishable: "pk_test", region_id: "reg_cz" }) };
        }
        if (url.startsWith("/store/orders/ord_cat_outage?")) {
            orderFetchCount += 1;
            if (serverOrderMode === "canceled") {
                return {
                    ok: true, status: 200,
                    json: async () => ({
                        order: {
                            id: "ord_cat_outage",
                            display_id: 95099,
                            total: 1490,
                            currency_code: "czk",
                            status: "canceled",
                            payment_status: "not_paid",
                            metadata: { variable_symbol: "95099" },
                        },
                    }),
                };
            }
            return {
                ok: true, status: 200,
                json: async () => ({
                    order: {
                        id: "ord_cat_outage",
                        display_id: 95099,
                        total: 1490,
                        currency_code: "czk",
                        status: "pending",
                        payment_status: "not_paid",
                        metadata: { variable_symbol: "95099" },
                    },
                }),
            };
        }
        if (url === "/store/polarita-vs") {
            return {
                ok: true, status: 200,
                json: async () => ({
                    order_id: "ord_cat_outage",
                    variable_symbol: "95099",
                    vs: "95099",
                    authoritative: true,
                    source: "server_db",
                }),
            };
        }
        throw new Error("Unexpected fetch: " + url);
    };

    const hCatDown = createHarness(outageFetch, new Map(), lOutage, false);
    // load() při výpadku ./katalog.json selže a config zůstane null
    let loadFailed = false;
    try {
        await hCatDown.sandbox.load();
    } catch (_err) {
        loadFailed = true;
    }
    assert.strictEqual(loadFailed, true, "load() musí při výpadku katalogu selhat.");

    // Ruční dohledání uloženého dokladu během výpadku katalogu -> ŽÁDNÝ QR kód!
    hCatDown.elements.get("dohledat-cislo").value = "95099";
    hCatDown.elements.get("dohledat-email").value = "klient@priklad.cz";
    await hCatDown.sandbox.handleOrderLookup();
    const outBox = hCatDown.elements.get("dohledat-vysledek");
    assert.strictEqual(findNodes(outBox, (n) => n.tagName === "SVG").length, 0, "Při výpadku katalogu nesmí ruční dohledání vygenerovat QR!");
    const lookupTextDown = collectText(outBox);
    assert.ok(lookupTextDown.includes("nepodařilo živě ověřit") || lookupTextDown.includes("QR kód je skryt"), lookupTextDown);
    const lookupRetryBtns = findNodes(outBox, (n) => n.tagName === "BUTTON" && n.textContent.includes("Znovu ověřit"));
    assert.strictEqual(lookupRetryBtns.length, 1, "Dohledání musí nabídnout opakování ověření.");
    assert.strictEqual(orderFetchCount, 0, "Při výpadku katalogu se objednávka neověřila a QR nesměl vzniknout.");

    // Po obnovení katalogu a živém ověření stornované objednávky -> stále ŽÁDNÝ QR kód!
    catalogUp = true;
    serverOrderMode = "canceled";
    await hCatDown.sandbox.handleOrderLookup();
    assert.strictEqual(orderFetchCount, 1, "Po obnově musí proběhnout živé GET /store/orders/{id}.");
    assert.strictEqual(findNodes(outBox, (n) => n.tagName === "SVG").length, 0, "Stornovaná objednávka v dohledání nesmí vygenerovat QR!");
    assert.ok(collectText(outBox).includes("stornována"), collectText(outBox));

    // Po obnovení pro aktivní nezaplacenou objednávku s kladným zůstatkem -> QR kód na 1490.00 se vykreslí až PO živém ověření
    serverOrderMode = "active_unpaid";
    await hCatDown.sandbox.handleOrderLookup();
    assert.strictEqual(orderFetchCount, 2);
    const svgsActive = findNodes(outBox, (n) => n.tagName === "SVG");
    assert.strictEqual(svgsActive.length, 1, "Po živém ověření aktivní nezaplacené objednávky má vzniknout právě 1 QR.");
    assert.ok(svgsActive[0].attrs["data-spayd"].includes("*AM:1490.00*"));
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


class TestP102HistoricalVsAndCollisions(unittest.TestCase):
    """P1-02: Zachování historických VS v Medusa `vs-evidence.ts`, `tisk.py` i `polarita_info_posta.py`."""

    def test_medusa_files_cover_both_historical_vs_formats_and_conflict_handling(self) -> None:
        vs_lib = VS_EVIDENCE_TS.read_text(encoding="utf-8")
        mw_src = (MEDUSA_DIR / "src" / "api" / "middlewares.ts").read_text(encoding="utf-8")
        route_src = (MEDUSA_DIR / "src" / "api" / "store" / "polarita-vs" / "route.ts").read_text(encoding="utf-8")

        self.assertIn("backfillLegacyOrdersToVsEvidence", vs_lib)
        self.assertIn("isVsClaimedByOtherOrder", vs_lib)
        self.assertIn("VsCollisionError", vs_lib)
        self.assertIn("metadata->>'variable_symbol'", vs_lib)
        self.assertIn("metadata->>'vs'", vs_lib)
        self.assertIn("metadata->>'vs'", mw_src)
        self.assertIn("metadata->>'variable_symbol'", mw_src)
        self.assertIn("VsCollisionError", route_src)
        self.assertIn("409", route_src)
        # Red-Team pojistka: /store/polarita-vs nesmí zapisovat pro neexistující order_id ani věřit klientskému preferred_vs!
        self.assertIn('FROM public."order"', route_src)
        self.assertIn("res.status(404)", route_src)
        self.assertNotIn("q.preferred_vs", route_src)
        self.assertNotIn("b.preferred_vs", route_src)
        self.assertNotIn("q.display_id", route_src)
        self.assertNotIn("b.display_id", route_src)

    @unittest.skipUnless(NODE_BIN is not None, "node runtime není na tomto hostiteli nainstalován")
    def test_node_runtime_medusa_vs_evidence_preserves_74601_and_reserves_95207(self) -> None:
        """Ověří reálný modul `vs-evidence.ts` proti in-memory PG emulátoru pro oba historické scénáře z auditu 5.2."""
        harness = r"""
const assert = require("assert");
const path = require("path");
const { pathToFileURL } = require("url");

(async () => {
    const mod = await import(pathToFileURL(path.resolve(process.argv[1])).href);

    // In-memory PostgreSQL emulátor tabulek public."order" a public.polarita_vs_evidence
    const orders = new Map([
        // Scénář A z auditu 5.2: stará objednávka bez záznamu v polarita_vs_evidence s display_id=95205 a metadata.vs="74601"
        ["ord_hist_74601", { id: "ord_hist_74601", display_id: 95205, deleted_at: null, metadata: { vs: "74601" } }],
        // Scénář B: stará objednávka s metadata.variable_symbol="74602"
        ["ord_hist_74602", { id: "ord_hist_74602", display_id: 95206, deleted_at: null, metadata: { variable_symbol: "74602" } }],
        // Scénář C z auditu 5.2: nezaregistrovaná stará objednávka držící historický VS "95207"
        ["ord_hist_95207", { id: "ord_hist_95207", display_id: 95207, deleted_at: null, metadata: { vs: "95207" } }],
        // Scénář D: dvě staré objednávky kolidující na stejném historickém VS "74609"
        ["ord_col_1", { id: "ord_col_1", display_id: 95210, deleted_at: null, metadata: { vs: "74609" } }],
        ["ord_col_2", { id: "ord_col_2", display_id: 95211, deleted_at: null, metadata: { variable_symbol: "74609" } }],
    ]);
    const evidenceByRef = new Map();
    const evidenceByVs = new Map();

    const extractHistVs = (o) => {
        const m = o.metadata || {};
        for (const v of [m.variable_symbol, m.vs, m.payment_vs]) {
            const s = String(v || "").trim();
            if (/^[0-9]{1,10}$/.test(s) && /[1-9]/.test(s)) return s;
        }
        if (o.display_id != null && /^[0-9]{1,10}$/.test(String(o.display_id))) return String(o.display_id);
        return null;
    };

    const fakePg = {
        async raw(sql, params = []) {
            const q = sql.replace(/\s+/g, " ").trim();
            if (q.startsWith("CREATE TABLE IF NOT EXISTS public.polarita_vs_evidence")) {
                return { rows: [] };
            }
            if (q.startsWith("WITH legacy_candidates AS")) {
                // Emulace backfillu jednoznačných historických VS (kolize se nepřidělují)
                const counts = new Map();
                for (const o of orders.values()) {
                    if (o.deleted_at) continue;
                    const v = extractHistVs(o);
                    if (v) counts.set(v, (counts.get(v) || 0) + 1);
                }
                for (const o of orders.values()) {
                    if (o.deleted_at) continue;
                    const v = extractHistVs(o);
                    if (v && counts.get(v) === 1 && !evidenceByRef.has(o.id) && !evidenceByVs.has(v)) {
                        evidenceByRef.set(o.id, { order_ref: o.id, vs: v, display_id: String(o.display_id) });
                        evidenceByVs.set(v, o.id);
                    }
                }
                return { rows: [] };
            }
            if (q.startsWith("SELECT vs, display_id FROM public.polarita_vs_evidence WHERE order_ref")) {
                const row = evidenceByRef.get(params[0]);
                return { rows: row ? [row] : [] };
            }
            if (q.startsWith("SELECT vs FROM public.polarita_vs_evidence WHERE order_ref")) {
                const row = evidenceByRef.get(params[0]);
                return { rows: row ? [{ vs: row.vs }] : [] };
            }
            if (q.startsWith("SELECT display_id, metadata->>'variable_symbol'")) {
                const o = orders.get(params[0]);
                if (!o || o.deleted_at) return { rows: [] };
                const m = o.metadata || {};
                return {
                    rows: [{
                        display_id: o.display_id,
                        meta_vs: m.variable_symbol || null,
                        meta_vs_short: m.vs || null,
                        meta_payment_vs: m.payment_vs || null,
                    }],
                };
            }
            if (q.startsWith('SELECT id FROM public."order" WHERE deleted_at IS NULL AND id <>')) {
                const excludeId = params[0];
                const cand = params[1];
                for (const o of orders.values()) {
                    if (o.deleted_at || o.id === excludeId) continue;
                    const m = o.metadata || {};
                    const fields = [m.variable_symbol, m.vs, m.payment_vs].map((x) => String(x || "").trim());
                    const effective = extractHistVs(o);
                    if (fields.includes(cand) || effective === cand) {
                        return { rows: [{ id: o.id }] };
                    }
                }
                return { rows: [] };
            }
            if (q.startsWith("INSERT INTO public.polarita_vs_evidence")) {
                const [ref, cand, disp] = params;
                if (evidenceByRef.has(ref) || evidenceByVs.has(cand)) {
                    return { rows: [] };
                }
                evidenceByRef.set(ref, { order_ref: ref, vs: cand, display_id: disp });
                evidenceByVs.set(cand, ref);
                return { rows: [{ vs: cand }] };
            }
            if (q.startsWith('UPDATE public."order" SET metadata')) {
                const [vs1, vs2, ref] = params;
                const o = orders.get(ref);
                if (o) {
                    o.metadata = Object.assign({}, o.metadata || {}, { variable_symbol: vs1, vs: vs2 });
                }
                return { rows: [] };
            }
            throw new Error("Neočekávaný SQL dotaz v testu: " + q);
        },
    };

    // 1. Načtení staré objednávky s display_id=95205 a historickým metadata.vs="74601" -> MUSÍ zachovat 74601!
    const res74601 = await mod.allocateAuthoritativeVs(fakePg, { orderRef: "ord_hist_74601", displayId: "95205" });
    assert.strictEqual(res74601.vs, "74601", "Historické VS 74601 nesmí být přepsáno na 95205!");
    assert.strictEqual(orders.get("ord_hist_74601").metadata.variable_symbol, "74601");
    assert.strictEqual(orders.get("ord_hist_74601").metadata.vs, "74601");

    // 2. Také druhý historický tvar (metadata.variable_symbol="74602") musí zůstat zachován
    const res74602 = await mod.allocateAuthoritativeVs(fakePg, { orderRef: "ord_hist_74602", displayId: "95206" });
    assert.strictEqual(res74602.vs, "74602");

    // 3. Nová objednávka nesmí ukrást historické VS 95207 (ani když je další historická objednávka přidána až po backfillu!)
    orders.set("ord_late_legacy", { id: "ord_late_legacy", display_id: 95208, deleted_at: null, metadata: { vs: "95208" } });
    const resNew1 = await mod.allocateAuthoritativeVs(fakePg, { orderRef: "ord_new_trying_95207", displayId: "95207", preferredVs: "95207" });
    assert.notStrictEqual(resNew1.vs, "95207", "Nová objednávka nesmí získat historické VS 95207!");
    const resNew2 = await mod.allocateAuthoritativeVs(fakePg, { orderRef: "ord_new_trying_95208", displayId: "95208", preferredVs: "95208" });
    assert.notStrictEqual(resNew2.vs, "95208", "Nová objednávka nesmí získat pozdně přidané historické VS 95208!");
    const resLate = await mod.allocateAuthoritativeVs(fakePg, { orderRef: "ord_late_legacy", displayId: "95208" });
    assert.strictEqual(resLate.vs, "95208", "Původní historická objednávka si své VS 95208 musí zachovat.");

    // 4. Dvě staré objednávky kolidující na historickém VS 74609 -> vyvolá VsCollisionError a NEPŘEPÍŠE metadata!
    let collisionCaught = false;
    try {
        await mod.allocateAuthoritativeVs(fakePg, { orderRef: "ord_col_1", displayId: "95210" });
    } catch (err) {
        collisionCaught = err && err.code === "VS_COLLISION";
    }
    assert.strictEqual(collisionCaught, true, "Kolize dvou historických objednávek na 74609 musí vyvolat VsCollisionError.");
    assert.strictEqual(orders.get("ord_col_1").metadata.vs, "74609");
    assert.strictEqual(orders.get("ord_col_2").metadata.variable_symbol, "74609");
})().catch((err) => {
    console.error(err);
    process.exit(1);
});
"""
        proc = subprocess.run(
            [NODE_BIN, "-e", harness, str(VS_EVIDENCE_TS)],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + "\n" + proc.stderr)

    def test_ambiguous_historical_vs_routed_to_accountant_3601(self) -> None:
        store = info_posta.InMemoryOrderPaymentStore([
            {"id": "ord_hist_a", "display_id": 95210, "total": 1490, "metadata": {"vs": "74609"}, "email": "a@priklad.cz"},
            {"id": "ord_hist_b", "display_id": 95211, "total": 1490, "metadata": {"variable_symbol": "74609"}, "email": "b@priklad.cz"},
        ])
        enrol_calls: list[str] = []
        _, parsed = _make_cs_avizo_email(
            amount_text="+1 490,00 Kč",
            vs="74609",
            tx_id="TX-AMB-74609",
            message_id="<amb-74609@csas.cz>",
            imap_uid=701,
        )
        avizo = info_posta.parse_cs_payment_avizo(parsed)
        assert avizo is not None
        res = info_posta.pair_cs_payment_avizo(
            avizo,
            order_store=store,
            enrol_callback=lambda o, a, p: enrol_calls.append(o["id"]) or {"enrolled": True},
            require_bank_settlement=False,
        )
        self.assertEqual(res["status"], "ambiguous_vs")
        self.assertTrue(res["ambiguous"])
        self.assertTrue(res["manual_review_required"])
        self.assertEqual(res["target_agent_id"], "3601")
        self.assertEqual(sorted(res["candidate_order_ids"]), ["ord_hist_a", "ord_hist_b"])
        self.assertEqual(len(enrol_calls), 0)
        self.assertEqual(store.orders["ord_hist_a"]["paid_total"], 0.0)
        self.assertEqual(store.orders["ord_hist_b"]["paid_total"], 0.0)

    def test_tisk_py_preserves_historical_vs_and_reports_collisions(self) -> None:
        with tisk.VsEvidenceLedger(":memory:") as ledger:
            collisions = ledger.register_historical_orders([
                {"id": "ord_74601", "display_id": 95205, "metadata": {"vs": "74601"}},
                {"id": "ord_95207", "display_id": 95207, "metadata": {"variable_symbol": "95207"}},
                {"id": "ord_dup_1", "display_id": 95210, "metadata": {"vs": "74609"}},
                {"id": "ord_dup_2", "display_id": 95211, "metadata": {"variable_symbol": "74609"}},
            ])
            self.assertEqual(collisions, {"74609": ["ord_dup_1", "ord_dup_2"]})
            self.assertEqual(ledger.get("ord_74601"), "74601")
            self.assertEqual(ledger.get("ord_95207"), "95207")
            self.assertIsNone(ledger.get("ord_dup_1"))
            self.assertIsNone(ledger.get("ord_dup_2"))

            # Zachování historického VS při volání resolve_authoritative_vs i spayd_pro_platbu
            self.assertEqual(
                tisk.resolve_authoritative_vs({"id": "ord_74601", "display_id": 95205}, vs_ledger=ledger),
                "74601",
            )
            spayd_hist = tisk.spayd_pro_platbu(
                "1490.00",
                "95205",
                order={"id": "ord_74601", "display_id": 95205, "metadata": {"vs": "74601"}},
                vs_ledger=ledger,
            )
            self.assertIn("*X-VS:74601", spayd_hist)

            # Přímé volání spayd_pro_platbu pro jinou objednávku se stejným VS musí hlásit VsCollisionError
            with self.assertRaises(tisk.VsCollisionError):
                tisk.spayd_pro_platbu("1490.00", "74601", order_ref="ord_other", vs_ledger=ledger)

            # Pokus přepsat historický VS na stejné objednávce na jiný VS musí hlásit VsCollisionError
            with self.assertRaises(tisk.VsCollisionError):
                tisk.spayd_pro_platbu("1490.00", "95205", order_ref="ord_74601", vs_ledger=ledger)

            # Rozporné metadata.variable_symbol vs metadata.vs na téže objednávce
            with self.assertRaises(tisk.VsCollisionError):
                tisk.resolve_authoritative_vs(
                    {"id": "ord_conflict", "metadata": {"variable_symbol": "74601", "vs": "95205"}},
                    vs_ledger=ledger,
                )


class TestP103ConcurrentInstallments(unittest.TestCase):
    """P1-03: Souběh dvou splátek (500 + 990 Kč) v obou pořadích a transakční SQL `FOR UPDATE`."""

    def test_concurrent_500_and_990_in_both_orders_zero_debt_single_enrolment(self) -> None:
        for order_pair in ((500, 990), (990, 500)):
            for iteration in range(10):
                store = info_posta.InMemoryOrderPaymentStore([
                    {
                        "id": f"ord_conc_{order_pair[0]}_{iteration}",
                        "display_id": 96000 + iteration,
                        "variable_symbol": f"96000{iteration:02d}",
                        "total": 1490,
                        "email": "soubeh@priklad.cz",
                    }
                ])
                vs = f"96000{iteration:02d}"
                avizos = []
                for idx, amt in enumerate(order_pair):
                    _, parsed = _make_cs_avizo_email(
                        amount_text=f"+{amt},00 Kč",
                        vs=vs,
                        tx_id=f"TX-CONC-{order_pair[0]}-{iteration}-{idx}",
                        message_id=f"<conc-{order_pair[0]}-{iteration}-{idx}@csas.cz>",
                        imap_uid=800 + idx,
                    )
                    av = info_posta.parse_cs_payment_avizo(parsed)
                    assert av is not None
                    avizos.append(av)

                enrol_lock = threading.Lock()
                enrol_calls: list[dict] = []

                def on_enrol(order, avizo, pairing):
                    with enrol_lock:
                        enrol_calls.append({"order_id": order["id"], "tx_id": avizo.tx_id, "paid": pairing["paid_total_czk"]})
                    return {"ok": True, "enrolled": True}

                barrier = threading.Barrier(2)
                results: list[dict] = []
                errors: list[BaseException] = []

                def worker(av):
                    try:
                        barrier.wait(timeout=5)
                        r = info_posta.pair_cs_payment_avizo(av, order_store=store, enrol_callback=on_enrol, require_bank_settlement=False)
                        results.append(r)
                    except BaseException as exc:
                        errors.append(exc)

                t1 = threading.Thread(target=worker, args=(avizos[0],))
                t2 = threading.Thread(target=worker, args=(avizos[1],))
                t1.start()
                t2.start()
                t1.join(timeout=10)
                t2.join(timeout=10)

                self.assertEqual(errors, [], f"Souběh selhal s chybou: {errors}")
                self.assertEqual(len(results), 2)
                oid = f"ord_conc_{order_pair[0]}_{iteration}"
                final_order = store.orders[oid]
                self.assertEqual(final_order["paid_total"], 1490.0)
                self.assertEqual(final_order["remaining_due"], 0.0)
                self.assertEqual(final_order["payment_status"], "paid")
                self.assertTrue(final_order["enrolled"])
                self.assertEqual(len(enrol_calls), 1, f"Musí proběhnout přesně 1 zápis do kurzu ({order_pair} #{iteration})")

    def test_concurrent_two_full_payments_enrol_exactly_once(self) -> None:
        store = info_posta.InMemoryOrderPaymentStore([
            {"id": "ord_two_full", "display_id": 96100, "variable_symbol": "96100", "total": 1490, "email": "dve@priklad.cz"}
        ])
        _, p1 = _make_cs_avizo_email(amount_text="+1 490,00 Kč", vs="96100", tx_id="TX-F1", message_id="<f1@csas.cz>", imap_uid=811)
        _, p2 = _make_cs_avizo_email(amount_text="+1 490,00 Kč", vs="96100", tx_id="TX-F2", message_id="<f2@csas.cz>", imap_uid=812)
        av1 = info_posta.parse_cs_payment_avizo(p1)
        av2 = info_posta.parse_cs_payment_avizo(p2)
        assert av1 is not None and av2 is not None

        enrol_count = 0
        enrol_lock = threading.Lock()
        barrier = threading.Barrier(2)

        def on_enrol(_order, _avizo, _pairing):
            nonlocal enrol_count
            with enrol_lock:
                enrol_count += 1
            return {"enrolled": True}

        t1 = threading.Thread(target=lambda: (barrier.wait(5), info_posta.pair_cs_payment_avizo(av1, order_store=store, enrol_callback=on_enrol, require_bank_settlement=False)))
        t2 = threading.Thread(target=lambda: (barrier.wait(5), info_posta.pair_cs_payment_avizo(av2, order_store=store, enrol_callback=on_enrol, require_bank_settlement=False)))
        t1.start()
        t2.start()
        t1.join(timeout=10)
        t2.join(timeout=10)

        self.assertEqual(store.orders["ord_two_full"]["paid_total"], 2980.0)
        self.assertEqual(store.orders["ord_two_full"]["remaining_due"], 0.0)
        self.assertEqual(enrol_count, 1)

    def test_pg_store_atomic_transaction_uses_for_update_and_sum_from_evidence(self) -> None:
        executed_sql: list[str] = []

        def fake_psql(sql: str) -> str:
            executed_sql.append(sql)
            if "CREATE TABLE IF NOT EXISTS" in sql:
                return ""
            if "to_regclass" in sql and "SELECT (to_regclass" in sql:
                return "t,t"
            if "FOR UPDATE" in sql:
                return json.dumps({
                    "order_found": True,
                    "order": {
                        "id": "ord_pg_1",
                        "display_id": 96200,
                        "email": "pg@priklad.cz",
                        "currency_code": "czk",
                        "status": "pending",
                        "total": 1490.0,
                        "paid_total": 1490.0,
                        "remaining_due": 0.0,
                        "payment_status": "paid",
                        "enrolled": False,
                        "metadata": {"paid_total": 1490.0, "payment_status": "paid"},
                        "items": [{"variant_sku": "AKAD-POUCENA", "quantity": 1}],
                    },
                    "inserted_new_tx": True,
                    "duplicate_tx": False,
                    "is_canceled": False,
                    "order_total_hellers": 149000,
                    "paid_hellers": 149000,
                    "remaining_hellers": 0,
                    "overpaid_hellers": 0,
                    "is_fully_paid": True,
                    "payment_status": "paid",
                    "enrolled": False,
                    "enrolment_claimed": True,
                })
            return ""

        pg_store = info_posta.PgMedusaOrderPaymentStore(psql_runner=fake_psql)
        _, parsed = _make_cs_avizo_email(amount_text="+990,00 Kč", vs="96200", tx_id="TX-PG-1", message_id="<pg1@csas.cz>", imap_uid=820)
        avizo = info_posta.parse_cs_payment_avizo(parsed)
        assert avizo is not None
        snap = pg_store.record_cs_payment_atomic(order_id="ord_pg_1", avizo=avizo, claim_enrolment=True)
        self.assertTrue(snap["order_found"])
        self.assertEqual(snap["paid_hellers"], 149000)
        self.assertEqual(snap["remaining_hellers"], 0)

        tx_sql = [s for s in executed_sql if "FOR UPDATE" in s]
        self.assertEqual(len(tx_sql), 1)
        sql = tx_sql[0]
        self.assertIn("BEGIN;", sql)
        self.assertIn('FROM public."order" o', sql)
        self.assertIn("FOR UPDATE;", sql)
        self.assertIn("INSERT INTO public.polarita_cs_platby", sql)
        self.assertIn("ON CONFLICT DO NOTHING", sql)
        self.assertIn("SUM(cp.amount_hellers)", sql)
        self.assertIn("COMMIT;", sql)


class TestP104RetryNegativeEnrolEntrypointsAndCanceled(unittest.TestCase):
    """P1-04: Opakování po chybě DB/zápisu, záporné odpovědi zápisu, vstupní body a storno."""

    def test_transient_db_error_does_not_mark_imap_uid_processed_and_retries_cleanly(self) -> None:
        raw_email, _ = _make_cs_avizo_email(
            amount_text="+1 490,00 Kč",
            vs="97001",
            tx_id="TX-DB-RETRY-1",
            message_id="<db-retry-1@csas.cz>",
            imap_uid=901,
        )
        base_store = info_posta.InMemoryOrderPaymentStore([
            {"id": "ord_db_retry", "display_id": 97001, "variable_symbol": "97001", "total": 1490, "email": "db@priklad.cz"}
        ])
        fail_once = {"flag": True}

        class FlakyStore:
            def find_orders_by_vs(self, vs: str):
                if fail_once["flag"]:
                    fail_once["flag"] = False
                    raise RuntimeError("Dočasná chyba připojení k PostgreSQL")
                return base_store.find_orders_by_vs(vs)

            def __getattr__(self, name: str):
                return getattr(base_store, name)

        backend = info_posta.InMemoryInfoPostaBackend()
        cfg = info_posta.ForpsiMailConfig(user="info@polarita.cz", password="dummy-test-password")
        enrol_calls: list[str] = []

        # 1. běh: selhání DB -> UID 901 NESMÍ být uloženo jako zpracované!
        rep1 = info_posta.sync_info_mailbox(
            config=cfg,
            backend=backend,
            enable_ocr=False,
            imap_factory=lambda *_a, **_kw: _FakeImapClient({901: raw_email}),
            payment_store=FlakyStore(),
            enrol_callback=lambda o, a, p: enrol_calls.append(o["id"]) or {"enrolled": True},
            require_bank_settlement=False,
        )
        self.assertFalse(rep1["ok"])
        self.assertNotIn(901, backend.get_existing_uids("info@polarita.cz"))
        self.assertIn(901, rep1["cs_payments"]["deferred_uids"])
        self.assertEqual(len(enrol_calls), 0)

        # 2. běh po obnově DB -> stejný e-mail (UID 901) se znovu stáhne, spáruje, zapíše a uloží!
        rep2 = info_posta.sync_info_mailbox(
            config=cfg,
            backend=backend,
            enable_ocr=False,
            imap_factory=lambda *_a, **_kw: _FakeImapClient({901: raw_email}),
            payment_store=FlakyStore(),
            enrol_callback=lambda o, a, p: enrol_calls.append(o["id"]) or {"enrolled": True},
            require_bank_settlement=False,
        )
        self.assertTrue(rep2["ok"], rep2["errors"])
        self.assertIn(901, backend.get_existing_uids("info@polarita.cz"))
        self.assertEqual(base_store.orders["ord_db_retry"]["paid_total"], 1490.0)
        self.assertTrue(base_store.orders["ord_db_retry"]["enrolled"])
        self.assertEqual(enrol_calls, ["ord_db_retry"])

    def test_enrol_failure_retries_without_double_counting_payment_and_rejects_negative_responses(self) -> None:
        raw_email, parsed = _make_cs_avizo_email(
            amount_text="+1 490,00 Kč",
            vs="97002",
            tx_id="TX-ENROL-RETRY-1",
            message_id="<enrol-retry-1@csas.cz>",
            imap_uid=902,
        )
        avizo = info_posta.parse_cs_payment_avizo(parsed)
        assert avizo is not None
        store = info_posta.InMemoryOrderPaymentStore([
            {"id": "ord_enrol_retry", "display_id": 97002, "variable_symbol": "97002", "total": 1490, "email": "enrol@priklad.cz"}
        ])
        backend = info_posta.InMemoryInfoPostaBackend()
        cfg = info_posta.ForpsiMailConfig(user="info@polarita.cz", password="dummy-test-password")

        # Všechny záporné odpovědi a výjimka nesmí NIKDY nastavit enrolled=True ani uložit UID jako hotové!
        negative_callbacks = [
            lambda _o, _a, _p: False,
            lambda _o, _a, _p: None,
            lambda _o, _a, _p: {},
            lambda _o, _a, _p: {"ok": False},
            lambda _o, _a, _p: {"enrolled": False},
            lambda _o, _a, _p: {"ok": True, "enrolled": False},
            lambda _o, _a, _p: (_ for _ in ()).throw(RuntimeError("Moodle nedostupný")),
        ]
        for idx, neg_cb in enumerate(negative_callbacks):
            rep_fail = info_posta.sync_info_mailbox(
                config=cfg,
                backend=backend,
                enable_ocr=False,
                imap_factory=lambda *_a, **_kw: _FakeImapClient({902: raw_email}),
                payment_store=store,
                enrol_callback=neg_cb,
                require_bank_settlement=False,
            )
            self.assertFalse(rep_fail["ok"], f"Záporná odpověď #{idx} nesmí skončit ok=True")
            self.assertNotIn(902, backend.get_existing_uids("info@polarita.cz"), f"UID 902 nesmí být uloženo po selhání #{idx}")
            self.assertFalse(store.orders["ord_enrol_retry"]["enrolled"], f"Objednávka nesmí být označena jako zapsaná po #{idx}")
            self.assertEqual(store.orders["ord_enrol_retry"]["paid_total"], 1490.0, "Platba se nesmí započítat podruhé!")
            item = rep_fail["cs_payments"]["items"][0]
            self.assertEqual(item["status"], "enrolment_failed")
            self.assertFalse(item["enrolment_triggered"])
            self.assertFalse(item["enrolment_completed"])

        # Následný úspěšný pokus -> platba stále jen 1 490 Kč (žádná duplicita), zápis proběhne přesně 1x a UID se uloží!
        success_calls: list[str] = []
        rep_ok = info_posta.sync_info_mailbox(
            config=cfg,
            backend=backend,
            enable_ocr=False,
            imap_factory=lambda *_a, **_kw: _FakeImapClient({902: raw_email}),
            payment_store=store,
            enrol_callback=lambda o, a, p: success_calls.append(o["id"]) or {"ok": True, "enrolled": True},
            require_bank_settlement=False,
        )
        self.assertTrue(rep_ok["ok"], rep_ok["errors"])
        self.assertIn(902, backend.get_existing_uids("info@polarita.cz"))
        self.assertEqual(store.orders["ord_enrol_retry"]["paid_total"], 1490.0)
        self.assertTrue(store.orders["ord_enrol_retry"]["enrolled"])
        self.assertEqual(success_calls, ["ord_enrol_retry"])

        # Další přímé opakování po úspěšném zápisu už vrátí čistou duplicitu bez druhého zápisu
        rep_dup = info_posta.pair_cs_payment_avizo(
            avizo,
            order_store=store,
            enrol_callback=lambda o, a, p: success_calls.append("DUP") or {"enrolled": True},
            require_bank_settlement=False,
        )
        self.assertEqual(rep_dup["status"], "duplicate")
        self.assertFalse(rep_dup["enrolment_triggered"])
        self.assertEqual(success_calls, ["ord_enrol_retry"])

    def test_canceled_order_never_enrols_and_routes_to_3601_refund(self) -> None:
        store = info_posta.InMemoryOrderPaymentStore([
            {
                "id": "ord_canceled_cs",
                "display_id": 97003,
                "variable_symbol": "97003",
                "status": "canceled",
                "total": 1490,
                "email": "storno@priklad.cz",
            }
        ])
        _, parsed = _make_cs_avizo_email(
            amount_text="+1 490,00 Kč",
            vs="97003",
            tx_id="TX-CANCELED-1",
            message_id="<canceled-1@csas.cz>",
            imap_uid=903,
        )
        avizo = info_posta.parse_cs_payment_avizo(parsed)
        assert avizo is not None
        enrol_calls: list[str] = []
        res = info_posta.pair_cs_payment_avizo(
            avizo,
            order_store=store,
            enrol_callback=lambda o, a, p: enrol_calls.append(o["id"]) or {"enrolled": True},
            require_bank_settlement=False,
        )
        self.assertEqual(res["status"], "canceled_refund_required")
        self.assertTrue(res["canceled"])
        self.assertTrue(res["refund_required"])
        self.assertEqual(res["target_agent_id"], "3601")
        self.assertFalse(res["enrolment_triggered"])
        self.assertFalse(res["enrolment_completed"])
        self.assertEqual(enrol_calls, [], "Pro stornovanou objednávku se nesmí nikdy volat zápis do kurzu!")
        self.assertFalse(store.orders["ord_canceled_cs"]["enrolled"])

    def test_all_sync_entrypoints_wire_default_enrol_callback(self) -> None:
        sync_src = inspect.getsource(info_posta.sync_info_mailbox)
        main_src = inspect.getsource(info_posta.main)
        self.assertIn("enrol_paid_order_in_moodle", sync_src)
        self.assertIn("enrol_paid_order_in_moodle", main_src)

        # Ověř produkční callback `enrol_paid_order_in_moodle` přes stub executoru akademie_zapis
        executed_payloads: list[dict] = []

        def fake_moodle_exec(container: str, payload: dict) -> dict:
            executed_payloads.append({"container": container, "payload": payload})
            return {
                "enrolled": True,
                "course_shortname": payload["course"],
                "course_url": "https://akademie.polarita.cz/course/view.php?id=2",
                "email": payload["email"],
            }

        _, parsed = _make_cs_avizo_email(
            amount_text="+1 490,00 Kč",
            vs="97004",
            tx_id="TX-MOODLE-1",
            message_id="<moodle-1@csas.cz>",
            imap_uid=904,
        )
        avizo = info_posta.parse_cs_payment_avizo(parsed)
        assert avizo is not None
        enrol_out = info_posta.enrol_paid_order_in_moodle(
            {
                "id": "ord_moodle_1",
                "display_id": 97004,
                "status": "pending",
                "email": "elektrikar@priklad.cz",
                "name": "Jan Novák",
                "items": [{"variant_sku": "AKAD-POUCENA", "quantity": 1}],
            },
            avizo,
            {"payment_status": "paid", "remaining_czk": 0.0},
            executor=fake_moodle_exec,
            email_sender=lambda p: {
                "ok": True,
                "sent": True,
                "accepted": True,
                "transport_confirmed": True,
                "transport": "smtp",
                "accepted_recipients": [p["to"]],
                "smtp_code": 250,
                "smtp_response": "250 2.0.0 OK",
                "message_id": "<acc-1@polarita.cz>",
            },
        )
        self.assertTrue(enrol_out["ok"])
        self.assertTrue(enrol_out["enrolled"])
        self.assertEqual(enrol_out["courses"], ["AKAD-POUCENA"])
        self.assertEqual(len(executed_payloads), 1)

        # Stornovaná objednávka musí selhat fail-closed i v samotném callbacku
        canceled_out = info_posta.enrol_paid_order_in_moodle(
            {"id": "ord_moodle_2", "status": "canceled", "email": "x@priklad.cz", "items": [{"variant_sku": "AKAD-POUCENA"}]},
            avizo,
            {"payment_status": "paid", "remaining_czk": 0.0},
            executor=fake_moodle_exec,
        )
        self.assertFalse(canceled_out["ok"])
        self.assertFalse(canceled_out["enrolled"])
        self.assertEqual(len(executed_payloads), 1)


class TestP213CsAmountParser(unittest.TestCase):
    """P2-13: Parser částek avíza ČS (`1.490,00 Kč`, mezery/NBSP, fail-closed pro poškozené/nejednoznačné tvary)."""

    def test_valid_amount_formats_including_dot_thousands(self) -> None:
        cases = [
            ("1.490,00 Kč", 149000, 1490.0),
            ("+1.490,00 CZK", 149000, 1490.0),
            ("12.345,50 Kč", 1234550, 12345.5),
            ("1.234.567,89 CZK", 123456789, 1234567.89),
            ("1 490,00 Kč", 149000, 1490.0),
            ("1\u00a0490,00 CZK", 149000, 1490.0),
            ("1\u202f490,00 Kč", 149000, 1490.0),
            ("1,490.00 CZK", 149000, 1490.0),
            ("500,00 Kč", 50000, 500.0),
            ("990.00 CZK", 99000, 990.0),
            ("1490 Kč", 149000, 1490.0),
        ]
        for idx, (amount_text, expected_hellers, expected_czk) in enumerate(cases):
            _, parsed = _make_cs_avizo_email(
                amount_text=amount_text,
                vs="98001",
                tx_id=f"TX-AMT-{idx}",
                message_id=f"<amt-{idx}@csas.cz>",
                imap_uid=950 + idx,
            )
            avizo = info_posta.parse_cs_payment_avizo(parsed)
            self.assertIsNotNone(avizo, f"Platný tvar {amount_text!r} se měl naparsovat.")
            assert avizo is not None
            self.assertEqual(avizo.amount_hellers, expected_hellers, amount_text)
            self.assertEqual(avizo.amount_czk, expected_czk, amount_text)

    def test_ambiguous_or_malformed_amount_formats_rejected_fail_closed(self) -> None:
        bad_cases = [
            "1.490 Kč",        # Nejednoznačné (tisíce vs 3 desetinná místa)
            "1,490 Kč",        # Nejednoznačné
            "1.49,00 Kč",      # Poškozené seskupení tisíců
            "1 49,00 Kč",      # Poškozené seskupení mezerou
            "1.23.45 Kč",      # Poškozené tečky
            "1.490,000 Kč",    # Více než 2 desetinná místa
            "1..490,00 Kč",    # Zdvojený oddělovač
            "-1.490,00 Kč",    # Debet / záporná částka
            "0,00 Kč",         # Nulová částka
        ]
        for idx, amount_text in enumerate(bad_cases):
            _, parsed = _make_cs_avizo_email(
                amount_text=amount_text,
                vs="98002",
                tx_id=f"TX-BAD-{idx}",
                message_id=f"<bad-{idx}@csas.cz>",
                imap_uid=980 + idx,
            )
            avizo = info_posta.parse_cs_payment_avizo(parsed)
            self.assertIsNone(avizo, f"Nejednoznačný/poškozený tvar {amount_text!r} musí být fail-closed odmítnut!")


class TestCodexRedTeamFindingsH1(unittest.TestCase):
    """Regresní testy pro všech 10 potvrzených nálezů z červené oponentury Codex pro H-1."""

    def test_missing_bank_tx_id_duplicate_envelopes_do_not_sum_to_paid_full(self) -> None:
        store = info_posta.InMemoryOrderPaymentStore([
            {"id": "ord_notx", "display_id": 98100, "variable_symbol": "98100", "total": 1000, "email": "notx@priklad.cz"}
        ])
        # Syntetické bankovní API avízo bez unikátního bankovního tx_id ve dvou obálkách s různými Message-ID
        av1 = info_posta.ParsedCsPaymentAvizo(
            tx_id="cs-msg-aaa111",
            message_id="<dup-env-1@csas.cz>",
            imap_uid=1001,
            account=info_posta.POLARITA_CS_ACCOUNT,
            direction="credit",
            amount_hellers=50000,
            amount_czk=500.0,
            currency="CZK",
            vs="98100",
            ks="",
            ss="",
            payment_date="2026-12-14",
            sender_account="19-123456789/0100",
            sender_name="Jan Test",
            message_for_recipient="",
            raw_subject="Avízo 1",
            has_bank_tx_id=False,
            mail_origin_verified=True,
            bank_settlement_confirmed=True,
            settlement_source="bank_api_confirmed",
        )
        av2 = info_posta.ParsedCsPaymentAvizo(
            tx_id="cs-msg-bbb222",
            message_id="<dup-env-2@csas.cz>",
            imap_uid=1002,
            account=info_posta.POLARITA_CS_ACCOUNT,
            direction="credit",
            amount_hellers=50000,
            amount_czk=500.0,
            currency="CZK",
            vs="98100",
            ks="",
            ss="",
            payment_date="2026-12-14",
            sender_account="19-123456789/0100",
            sender_name="Jan Test",
            message_for_recipient="",
            raw_subject="Avízo 2",
            has_bank_tx_id=False,
            mail_origin_verified=True,
            bank_settlement_confirmed=True,
            settlement_source="bank_api_confirmed",
        )
        enrol_calls: list[str] = []
        r1 = info_posta.pair_cs_payment_avizo(av1, order_store=store, enrol_callback=lambda o, a, p: enrol_calls.append(o["id"]) or {"enrolled": True})
        self.assertEqual(r1["status"], "paired_partial")
        self.assertEqual(store.orders["ord_notx"]["paid_total"], 500.0)

        # Druhá obálka bez bankovního tx_id se stejnou částkou/datem/protiúčtem NESMÍ přičíst dalších 500 Kč!
        r2 = info_posta.pair_cs_payment_avizo(av2, order_store=store, enrol_callback=lambda o, a, p: enrol_calls.append(o["id"]) or {"enrolled": True})
        self.assertEqual(r2["status"], "duplicate_without_tx_id_manual_review")
        self.assertTrue(r2["manual_review_required"])
        self.assertEqual(r2["target_agent_id"], "3601")
        self.assertEqual(store.orders["ord_notx"]["paid_total"], 500.0)
        self.assertEqual(enrol_calls, [])

        # Skutečná druhá splátka s jiným bankovním tx_id (nebo jinou částkou/datem) projde normálně
        av3 = info_posta.ParsedCsPaymentAvizo(
            tx_id="CSAS-20261214-000502",
            message_id="<real-2@csas.cz>",
            imap_uid=1003,
            account=info_posta.POLARITA_CS_ACCOUNT,
            direction="credit",
            amount_hellers=50000,
            amount_czk=500.0,
            currency="CZK",
            vs="98100",
            ks="",
            ss="",
            payment_date="2026-12-14",
            sender_account="19-123456789/0100",
            sender_name="Jan Test",
            message_for_recipient="",
            raw_subject="Avízo 3",
            has_bank_tx_id=True,
            mail_origin_verified=True,
            bank_settlement_confirmed=True,
            settlement_source="bank_api_confirmed",
        )
        r3 = info_posta.pair_cs_payment_avizo(av3, order_store=store, enrol_callback=lambda o, a, p: enrol_calls.append(o["id"]) or {"enrolled": True})
        self.assertEqual(r3["status"], "paired_full")
        self.assertEqual(store.orders["ord_notx"]["paid_total"], 1000.0)
        self.assertEqual(enrol_calls, ["ord_notx"])

    def test_strict_currency_mismatch_czk_vs_eur_rejected(self) -> None:
        store = info_posta.InMemoryOrderPaymentStore([
            {
                "id": "ord_eur_1",
                "display_id": 98101,
                "variable_symbol": "98101",
                "total": 500,
                "currency_code": "eur",
                "email": "eur@priklad.cz",
            }
        ])
        _, parsed = _make_cs_avizo_email(
            amount_text="+500,00 CZK",
            vs="98101",
            tx_id="TX-EUR-MISMATCH",
            message_id="<eur-mismatch@csas.cz>",
            imap_uid=1010,
        )
        avizo = info_posta.parse_cs_payment_avizo(parsed)
        assert avizo is not None
        enrol_calls: list[str] = []
        res = info_posta.pair_cs_payment_avizo(
            avizo,
            order_store=store,
            enrol_callback=lambda o, a, p: enrol_calls.append(o["id"]) or {"enrolled": True},
            require_bank_settlement=False,
        )
        self.assertEqual(res["status"], "currency_mismatch_manual_review")
        self.assertTrue(res["currency_mismatch"])
        self.assertEqual(res["order_currency"], "EUR")
        self.assertEqual(res["avizo_currency"], "CZK")
        self.assertEqual(res["target_agent_id"], "3601")
        self.assertEqual(store.orders["ord_eur_1"]["paid_total"], 0.0)
        self.assertEqual(enrol_calls, [])

    def test_temp_password_never_leaks_and_first_access_email_verified(self) -> None:
        secret_pwd = "VelmiTajneHeslo#2026!"
        _, parsed = _make_cs_avizo_email(
            amount_text="+1 490,00 Kč",
            vs="98102",
            tx_id="TX-SECRET-1",
            message_id="<secret-1@csas.cz>",
            imap_uid=1011,
        )
        avizo = info_posta.parse_cs_payment_avizo(parsed)
        assert avizo is not None

        def fake_moodle_new_user(_container: str, payload: dict) -> dict:
            return {
                "enrolled": True,
                "created_user": True,
                "username": payload["email"],
                "email": payload["email"],
                "course_shortname": payload["course"],
                "course_url": "https://akademie.polarita.cz/course/view.php?id=2",
                "temp_password": secret_pwd,
            }

        order = {
            "id": "ord_new_user_1",
            "display_id": 98102,
            "status": "pending",
            "email": "novy.ucastnik@priklad.cz",
            "name": "Nový Účastník",
            "items": [{"variant_sku": "AKAD-POUCENA", "quantity": 1}],
        }
        pairing = {"payment_status": "paid", "remaining_czk": 0.0}

        # 1. Selhání prvního přístupového e-mailu -> fail-closed a bez úniku hesla!
        fail_out = info_posta.enrol_paid_order_in_moodle(
            order,
            avizo,
            pairing,
            executor=fake_moodle_new_user,
            email_sender=lambda _p: {"ok": False, "sent": False, "smtp_code": 550, "smtp_response": f"550 error {secret_pwd}"},
        )
        self.assertFalse(fail_out["ok"])
        self.assertFalse(fail_out["enrolled"])
        self.assertNotIn(secret_pwd, json.dumps(fail_out, ensure_ascii=False))
        self.assertNotIn("temp_password\"", json.dumps(fail_out, ensure_ascii=False))

        # 2. Potvrzené odeslání prvního přístupového e-mailu -> ok=True, temp_password_generated=True, ale ZERO hesla v JSON!
        sent_mails: list[dict] = []

        def ok_smtp_sender(mail_payload: dict) -> dict:
            sent_mails.append(mail_payload)
            return {
                "ok": True,
                "sent": True,
                "accepted": True,
                "transport_confirmed": True,
                "transport": "smtp",
                "accepted_recipients": [mail_payload["to"]],
                "smtp_code": 250,
                "smtp_response": "250 2.0.0 OK",
                "message_id": "<first-access-1@polarita.cz>",
            }

        ok_out = info_posta.enrol_paid_order_in_moodle(
            order,
            avizo,
            pairing,
            executor=fake_moodle_new_user,
            email_sender=ok_smtp_sender,
        )
        self.assertTrue(ok_out["ok"])
        self.assertTrue(ok_out["enrolled"])
        self.assertTrue(ok_out["temp_password_generated"])
        self.assertTrue(ok_out["access_email_verified"])
        self.assertEqual(len(sent_mails), 1)
        self.assertIn(secret_pwd, sent_mails[0]["body"])  # Heslo šlo jen do e-mailu uživateli
        dumped = json.dumps(ok_out, ensure_ascii=False)
        self.assertNotIn(secret_pwd, dumped, "Hodnota temp_password nesmí nikdy uniknout do JSON reportu!")
        self.assertNotIn('"temp_password"', dumped)

    def test_non_course_goods_order_completes_as_not_applicable_without_enrolment_failure(self) -> None:
        store = info_posta.InMemoryOrderPaymentStore([
            {
                "id": "ord_goods_1",
                "display_id": 98103,
                "variable_symbol": "98103",
                "total": 1200,
                "email": "zbozi@priklad.cz",
                "items": [{"variant_sku": "KABEL-CYKY-3X15", "title": "Kabel CYKY-J 3x1,5", "quantity": 1}],
            }
        ])
        raw_email, parsed = _make_cs_avizo_email(
            amount_text="+1 200,00 Kč",
            vs="98103",
            tx_id="TX-GOODS-1",
            message_id="<goods-1@csas.cz>",
            imap_uid=1012,
        )
        backend = info_posta.InMemoryInfoPostaBackend()
        cfg = info_posta.ForpsiMailConfig(user="info@polarita.cz", password="dummy-test-password")
        enrol_calls: list[str] = []
        rep = info_posta.sync_info_mailbox(
            config=cfg,
            backend=backend,
            enable_ocr=False,
            imap_factory=lambda *_a, **_kw: _FakeImapClient({1012: raw_email}),
            payment_store=store,
            enrol_callback=lambda o, a, p: enrol_calls.append(o["id"]) or {"enrolled": True},
            require_bank_settlement=False,
        )
        self.assertTrue(rep["ok"], rep["errors"])
        self.assertEqual(rep["cs_payments"]["paired_full"], 1)
        self.assertEqual(rep["cs_payments"]["enrolment_failed"], 0)
        self.assertEqual(rep["cs_payments"]["items"][0]["enrolment_status"], "not_applicable")
        self.assertFalse(rep["cs_payments"]["items"][0]["retry_required"])
        self.assertEqual(enrol_calls, [])
        self.assertIn(1012, backend.get_existing_uids("info@polarita.cz"))

    def test_mail_origin_verification_and_bank_settlement_separation(self) -> None:
        store = info_posta.InMemoryOrderPaymentStore([
            {"id": "ord_trust_1", "display_id": 98104, "variable_symbol": "98104", "total": 1490, "email": "trust@priklad.cz"}
        ])
        enrol_calls: list[str] = []
        on_enrol = lambda o, a, p: enrol_calls.append(o["id"]) or {"enrolled": True}

        # 1. Podvržený e-mail bez Authentication-Results -> unverified_sender_manual_review (3601), bez připsání i bez zápisu
        _, spoof_no_hdr = _make_cs_avizo_email(
            amount_text="+1 490,00 Kč",
            vs="98104",
            tx_id="TX-SPOOF-1",
            message_id="<spoof-1@attacker.cz>",
            imap_uid=1020,
            auth_results="",
        )
        av_spoof = info_posta.parse_cs_payment_avizo(spoof_no_hdr)
        assert av_spoof is not None
        self.assertFalse(av_spoof.mail_origin_verified)
        self.assertFalse(av_spoof.bank_settlement_confirmed)
        self.assertEqual(av_spoof.settlement_source, "unverified_email")
        r_spoof = info_posta.pair_cs_payment_avizo(av_spoof, order_store=store, enrol_callback=on_enrol)
        self.assertEqual(r_spoof["status"], "unverified_sender_manual_review")
        self.assertEqual(r_spoof["target_agent_id"], "3601")
        self.assertEqual(store.orders["ord_trust_1"]["paid_total"], 0.0)
        self.assertEqual(enrol_calls, [])

        # 2. Podvržený e-mail s cizí doménou DKIM (header.d=evil.cz) -> odmítnuto!
        _, spoof_dom = _make_cs_avizo_email(
            amount_text="+1 490,00 Kč",
            vs="98104",
            tx_id="TX-SPOOF-2",
            message_id="<spoof-2@evil.cz>",
            imap_uid=1021,
            auth_results="mx.polarita.cz; dkim=pass header.d=evil.cz; spf=pass smtp.mailfrom=info@evil.cz",
        )
        av_spoof_dom = info_posta.parse_cs_payment_avizo(spoof_dom)
        assert av_spoof_dom is not None
        r_spoof_dom = info_posta.pair_cs_payment_avizo(av_spoof_dom, order_store=store, enrol_callback=on_enrol)
        self.assertEqual(r_spoof_dom["status"], "unverified_sender_manual_review")
        self.assertEqual(store.orders["ord_trust_1"]["paid_total"], 0.0)

        # 3. E-mail s DKIM+SPF z csas.cz, ale BEZ bankovního tx_id -> odmítnuto!
        _, mail_no_tx = _make_cs_avizo_email(
            amount_text="+1 490,00 Kč",
            vs="98104",
            tx_id=None,
            message_id="<notx-dkim@csas.cz>",
            imap_uid=1022,
        )
        av_no_tx = info_posta.parse_cs_payment_avizo(mail_no_tx)
        assert av_no_tx is not None
        self.assertFalse(av_no_tx.mail_origin_verified)
        r_no_tx = info_posta.pair_cs_payment_avizo(av_no_tx, order_store=store, enrol_callback=on_enrol)
        self.assertEqual(r_no_tx["status"], "unverified_sender_manual_review")
        self.assertEqual(store.orders["ord_trust_1"]["paid_total"], 0.0)

        # 4. E-mail s DKIM+SPF z csas.cz + tx_id (mail_origin_verified=True, bank_settlement_confirmed=False)
        #    Výchozí volání pair_cs_payment_avizo je fail-closed (require_bank_settlement=True) -> awaiting_bank_settlement_confirmation (3601), NEAKTIVUJE!
        _, valid_mail = _make_cs_avizo_email(
            amount_text="+1 490,00 Kč",
            vs="98104",
            tx_id="TX-DKIM-OK-1",
            message_id="<dkim-ok@csas.cz>",
            imap_uid=1023,
        )
        av_dkim = info_posta.parse_cs_payment_avizo(valid_mail)
        assert av_dkim is not None
        self.assertTrue(av_dkim.mail_origin_verified)
        self.assertFalse(av_dkim.bank_settlement_confirmed)
        self.assertEqual(av_dkim.settlement_source, "email_avizo_dkim_verified")
        r_await = info_posta.pair_cs_payment_avizo(
            av_dkim,
            order_store=store,
            enrol_callback=on_enrol,
        )
        self.assertEqual(r_await["status"], "awaiting_bank_settlement_confirmation")
        self.assertTrue(r_await["mail_origin_verified"])
        self.assertFalse(r_await["bank_settlement_confirmed"])
        self.assertEqual(r_await["settlement_source"], "email_avizo_dkim_verified")
        self.assertEqual(r_await["target_agent_id"], "3601")
        self.assertEqual(store.orders["ord_trust_1"]["paid_total"], 0.0)
        self.assertEqual(enrol_calls, [])

        # 5. Potvrzené bankovní zaúčtování (bank_settlement_confirmed=True) -> v přísném režimu projde a zapíše!
        av_bank = info_posta.ParsedCsPaymentAvizo.from_dict(
            {**av_dkim.to_dict(), "bank_settlement_confirmed": True, "settlement_source": "bank_api_confirmed"}
        )
        r_bank = info_posta.pair_cs_payment_avizo(
            av_bank,
            order_store=store,
            enrol_callback=on_enrol,
            require_bank_settlement=True,
        )
        self.assertEqual(r_bank["status"], "paired_full")
        self.assertTrue(r_bank["bank_settlement_confirmed"])
        self.assertEqual(r_bank["settlement_source"], "bank_api_confirmed")
        self.assertEqual(store.orders["ord_trust_1"]["paid_total"], 1490.0)
        self.assertEqual(enrol_calls, ["ord_trust_1"])

    def test_unmatched_verified_avizo_queued_and_paired_on_next_sync_with_zero_new_emails(self) -> None:
        raw_email, _ = _make_cs_avizo_email(
            amount_text="+500,00 Kč",
            vs="98105",
            tx_id="TX-EARLY-500",
            message_id="<early-500@csas.cz>",
            imap_uid=1030,
        )
        store = info_posta.InMemoryOrderPaymentStore([])  # Objednávka ještě v DB neexistuje!
        backend = info_posta.InMemoryInfoPostaBackend()
        cfg = info_posta.ForpsiMailConfig(user="info@polarita.cz", password="dummy-test-password")

        # 1. běh: avízo 500 Kč dorazí dřív než objednávka -> uloží se do fronty pending_unmatched
        rep1 = info_posta.sync_info_mailbox(
            config=cfg,
            backend=backend,
            enable_ocr=False,
            imap_factory=lambda *_a, **_kw: _FakeImapClient({1030: raw_email}),
            payment_store=store,
            enrol_callback=lambda o, a, p: {"enrolled": True},
            require_bank_settlement=False,
        )
        self.assertTrue(rep1["ok"])
        self.assertEqual(rep1["cs_payments"]["unmatched"], 1)
        self.assertEqual(rep1["cs_payments"]["pending_unmatched_remaining"], 1)
        self.assertEqual(len(store.list_pending_unmatched_aviza()), 1)

        # Objednávka se objeví až později
        store.add_order({"id": "ord_late_98105", "display_id": 98105, "variable_symbol": "98105", "total": 1490, "email": "pozde@priklad.cz"})

        # 2. běh: IMAP vrátí 0 nových zpráv (UID 1030 už existuje), přesto se čekající avízo automaticky spáruje!
        rep2 = info_posta.sync_info_mailbox(
            config=cfg,
            backend=backend,
            enable_ocr=False,
            imap_factory=lambda *_a, **_kw: _FakeImapClient({1030: raw_email}),
            payment_store=store,
            enrol_callback=lambda o, a, p: {"enrolled": True},
            require_bank_settlement=False,
        )
        self.assertTrue(rep2["ok"])
        self.assertEqual(rep2["fetched_new"], 0)
        self.assertEqual(rep2["cs_payments"]["pending_unmatched_resolved"], 1)
        self.assertEqual(rep2["cs_payments"]["pending_unmatched_remaining"], 0)
        self.assertEqual(store.orders["ord_late_98105"]["paid_total"], 500.0)
        self.assertEqual(store.orders["ord_late_98105"]["remaining_due"], 990.0)

        # Také ověř PG úložiště (`polarita_cs_unmatched_aviza`): uložení, výpis a vyřízení čekajícího avíza
        pg_sql_log: list[str] = []
        _, parsed_pg = _make_cs_avizo_email(
            amount_text="+500,00 Kč",
            vs="98106",
            tx_id="TX-PG-EARLY-500",
            message_id="<pg-early-500@csas.cz>",
            imap_uid=1031,
        )
        av_pg = info_posta.parse_cs_payment_avizo(parsed_pg)
        assert av_pg is not None
        pg_pending_rows: list[dict] = []

        def fake_pg_unmatched(sql: str) -> str:
            pg_sql_log.append(sql)
            if "INSERT INTO public.polarita_cs_unmatched_aviza" in sql:
                pg_pending_rows.append({"avizo_json": av_pg.to_dict()})
                return ""
            if "SELECT avizo_json FROM public.polarita_cs_unmatched_aviza" in sql:
                return json.dumps(pg_pending_rows)
            if "UPDATE public.polarita_cs_unmatched_aviza" in sql:
                pg_pending_rows.clear()
                return ""
            return ""

        pg_store = info_posta.PgMedusaOrderPaymentStore(psql_runner=fake_pg_unmatched)
        pg_store.save_unmatched_avizo(av_pg)
        listed = pg_store.list_pending_unmatched_aviza()
        self.assertEqual(len(listed), 1)
        self.assertEqual(listed[0].tx_id, "TX-PG-EARLY-500")
        self.assertEqual(listed[0].amount_hellers, 50000)
        pg_store.mark_unmatched_avizo_resolved("TX-PG-EARLY-500", order_id="ord_pg_late", status="paired_partial")
        self.assertEqual(pg_store.list_pending_unmatched_aviza(), [])
        self.assertTrue(any("CREATE TABLE IF NOT EXISTS public.polarita_cs_unmatched_aviza" in s for s in pg_sql_log))

    @unittest.skipUnless(NODE_BIN is not None, "node runtime není na tomto hostiteli nainstalován")
    def test_node_runtime_codex_web_findings_vs_null_503_meta_partial_complete_409_and_eu_cart(self) -> None:
        harness = r"""
const assert = require("assert");
const fs = require("fs");
const vm = require("vm");

const nakupCode = fs.readFileSync(process.argv[1], "utf8");
const detailAstro = fs.readFileSync(process.argv[2], "utf8");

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
        onclick: null,
        appendChild(child) { this.children.push(child); return child; },
        addEventListener(evt, fn) { (this.listeners[evt] = this.listeners[evt] || []).push(fn); },
        setAttribute(k, v) { this.attrs[k] = String(v); },
        getAttribute(k) { return this.attrs[k] || (k === "href" ? this.href : null); },
        focus() { this.focused = true; },
        scrollIntoView() {},
    };
    if (id && registry) registry.set(id, node);
    return node;
}

function collectText(node) {
    if (!node) return "";
    return (node.textContent || "") + " " + (node.children || []).map(collectText).join(" ");
}

function findNodes(node, pred, acc) {
    acc = acc || [];
    if (!node) return acc;
    if (pred(node)) acc.push(node);
    (node.children || []).forEach((c) => findNodes(c, pred, acc));
    return acc;
}

function createHarness(locObj, fetchImpl, sessionMap, localMap) {
    const elements = new Map();
    [
        "katalog", "katalog-seznam", "kosik", "kosik-polozky", "kosik-vice-mist", "kosik-souhrn",
        "doprava", "celkem", "zakaznik-email", "zakaznik-jmeno",
        "odeslat", "odeslat-chyba", "odeslat-stav", "odeslat-opakovat-box", "odeslat-znovu",
        "potvrzeno", "potvrzeno-stav-platby", "doklad", "potvrzeno-detail",
        "potvrzeno-platba", "potvrzeno-kroky", "znovu-poslat-pristup", "otevrit-kurz-odkaz",
        "znovu-poslat-panel", "dohledani-objednavky", "dohledat-form", "posledni-objednavka-box",
        "dohledat-cislo", "dohledat-email", "dohledat-btn", "dohledat-vysledek",
        "novy", "opakovat", "stav"
    ].forEach((id) => {
        const n = makeDomNode(id, "div", elements);
        if (id === "potvrzeno" || id === "kosik" || id === "posledni-objednavka-box" || id === "odeslat-opakovat-box") {
            n.hidden = true;
        }
    });

    const sMap = sessionMap || new Map();
    const lMap = localMap || new Map();
    const winLocation = Object.assign({ hostname: "www.polarita.cz", pathname: "/obchod/", search: "", hash: "" }, locObj || {});
    const sandbox = {
        console, Intl, URL, URLSearchParams, Set, Map, Error, Number, String, Array, Object, JSON, Math, Date,
        encodeURIComponent, setTimeout,
        performance: { now() { return 100; } },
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
            getItem(k) { return sMap.has(k) ? sMap.get(k) : null; },
            setItem(k, v) { sMap.set(k, String(v)); },
            removeItem(k) { sMap.delete(k); },
        },
        localStorage: {
            getItem(k) { return lMap.has(k) ? lMap.get(k) : null; },
            setItem(k, v) { lMap.set(k, String(v)); },
            removeItem(k) { lMap.delete(k); },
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
    vm.runInContext(nakupCode, sandbox);
    elements.set("odeslat", savedOdeslat);
    vm.runInContext('config = { publishable: "pk_test", region_id: "reg_cz" };', sandbox);
    return { sandbox, elements, sMap, lMap, winLocation };
}

(async () => {
    // === 1. HTTP 503 z /store/polarita-vs i pro KRÁTKÉ display_id 90017 -> skryje QR + #znovu-overit-platbu ===
    const h503Short = createHarness({}, async (url) => {
        if (url === "/store/polarita-vs") return { ok: false, status: 503, json: async () => ({ message: "down" }) };
        throw new Error("Unexpected: " + url);
    });
    const ordShort503 = await h503Short.sandbox.ensureServerAuthoritativeVs({
        id: "ord_short_503",
        display_id: 90017,
        total: 1490,
        currency_code: "czk",
    });
    assert.strictEqual(ordShort503.verification_failed, true, "503 z /store/polarita-vs musí blokovat QR i pro krátké display_id 90017!");
    assert.strictEqual(h503Short.sandbox.buildSpaydString(ordShort503), "");
    h503Short.sandbox.receipt(ordShort503);
    assert.strictEqual(findNodes(h503Short.elements.get("potvrzeno-platba"), (n) => n.tagName === "SVG").length, 0);
    assert.strictEqual(findNodes(h503Short.elements.get("potvrzeno-platba"), (n) => n.id === "znovu-overit-platbu").length, 1);

    // === 2. HTTP 200 s { vs: null } z /store/polarita-vs pro dlouhé i krátké ID -> skryje QR + #znovu-overit-platbu ===
    const h200Null = createHarness({}, async (url) => {
        if (url === "/store/polarita-vs") return { ok: true, status: 200, json: async () => ({ order_id: "ord_null_vs", vs: null }) };
        throw new Error("Unexpected: " + url);
    });
    for (const disp of ["10000000009", 90018]) {
        const ordNull = await h200Null.sandbox.ensureServerAuthoritativeVs({
            id: "ord_null_vs",
            display_id: disp,
            total: 1490,
            currency_code: "czk",
        });
        assert.strictEqual(ordNull.verification_failed, true, "HTTP 200 { vs: null } nesmí vykreslit lokální QR: " + disp);
        assert.strictEqual(h200Null.sandbox.buildSpaydString(ordNull), "");
        h200Null.sandbox.receipt(ordNull);
        assert.strictEqual(findNodes(h200Null.elements.get("potvrzeno-platba"), (n) => n.tagName === "SVG").length, 0);
        assert.strictEqual(findNodes(h200Null.elements.get("potvrzeno-platba"), (n) => n.id === "znovu-overit-platbu").length, 1);
    }

    // === 3. Kombinace payment_status: "not_paid" + metadata.payment_status: "partially_paid" bez paid_total -> skryje QR ===
    const ordMetaPartial = {
        id: "ord_meta_partial",
        display_id: 90019,
        total: 1490,
        currency_code: "czk",
        payment_status: "not_paid",
        metadata: { payment_status: "partially_paid", variable_symbol: "90019" },
    };
    const psMetaPartial = h200Null.sandbox.computeOrderPaymentState(ordMetaPartial);
    assert.strictEqual(psMetaPartial.status, "unverified");
    assert.strictEqual(psMetaPartial.isUnverified, true);
    assert.strictEqual(psMetaPartial.showQr, false);
    assert.strictEqual(h200Null.sandbox.buildSpaydString(ordMetaPartial), "");
    h200Null.sandbox.receipt(ordMetaPartial);
    assert.strictEqual(findNodes(h200Null.elements.get("potvrzeno-platba"), (n) => n.tagName === "SVG").length, 0);
    assert.strictEqual(findNodes(h200Null.elements.get("potvrzeno-platba"), (n) => n.id === "znovu-overit-platbu").length, 1);

    // === 4. /complete bez order.id NEBO bez serverového VS -> NIKDY QR na 1 490 Kč ===
    const sNoId = new Map([["polarita-obchod-v2", JSON.stringify({ cart: "cart_noid" })]]);
    const hNoId = createHarness({}, async (url) => {
        if (url === "/store/carts/cart_noid/complete") {
            return { ok: true, status: 200, json: async () => ({ type: "order", order: { display_id: 90020, total: 1490, currency_code: "czk" } }) };
        }
        throw new Error("Unexpected: " + url);
    }, sNoId);
    hNoId.elements.get("zakaznik-email").value = "bezid@priklad.cz";
    await hNoId.sandbox.confirmCart();
    assert.strictEqual(findNodes(hNoId.elements.get("potvrzeno-platba"), (n) => n.tagName === "SVG").length, 0, "/complete bez order.id nesmí generovat QR!");
    assert.strictEqual(findNodes(hNoId.elements.get("potvrzeno-platba"), (n) => n.id === "znovu-overit-platbu").length, 1);

    // === 5. Ztracená odpověď /complete a následný HTTP 409 -> nabídne dohledání s předvyplněným e-mailem místo slepého retry ===
    const s409 = new Map([["polarita-obchod-v2", JSON.stringify({ cart: "cart_409" })]]);
    const h409 = createHarness({}, async (url) => {
        if (url === "/store/carts/cart_409/complete") {
            return { ok: false, status: 409, json: async () => ({ message: "Cart is already completed" }) };
        }
        throw new Error("Unexpected: " + url);
    }, s409);
    h409.elements.get("zakaznik-email").value = "ztracena@priklad.cz";
    let caught409 = null;
    try {
        await h409.sandbox.confirmCart();
    } catch (e) {
        caught409 = e;
    }
    assert.ok(caught409 && caught409.cartCompletedConflict === true, "409 musí nastavit cartCompletedConflict.");
    assert.strictEqual(caught409.validation, true, "409 nesmí znovu nabídnout slepé opakování téhož košíku.");
    assert.strictEqual(h409.elements.get("dohledat-email").value, "ztracena@priklad.cz", "E-mail zákazníka musí být předvyplněn v dohledání.");
    assert.strictEqual(h409.elements.get("dohledani-objednavky").attrs["data-conflict-highlight"], "true");
    assert.strictEqual(h409.elements.get("dohledat-vysledek").hidden, false);
    assert.ok(collectText(h409.elements.get("dohledat-vysledek")).includes("ztracena@priklad.cz"));
    assert.strictEqual(h409.elements.get("odeslat-opakovat-box").hidden, true);

    // === 6. A2: .eu košík (1 490 Kč) -> detail kurzu (.cz) -> zpět na .eu (+3 900 Kč) = JEDEN košík 5 390 Kč ===
    const euProducts = [
        { id: "p1", title: "Školení osob poučených", metadata: { course_shortname: "AKAD-POUCENA" }, variants: [{ id: "var_poucena", sku: "AKAD-POUCENA", calculated_price: { calculated_amount: 1490, currency_code: "czk" } }] },
        { id: "p2", title: "Elektrotechnik (E2A)", metadata: { course_shortname: "AKAD-E2A-ELEKTRO" }, variants: [{ id: "var_e2a", sku: "AKAD-E2A-ELEKTRO", calculated_price: { calculated_amount: 3900, currency_code: "czk" } }] },
    ];
    const cartItems = [];
    let cartCreates = 0;
    const euFetch = async (url, opts) => {
        const method = (opts && opts.method) || "GET";
        const body = opts && opts.body ? JSON.parse(opts.body) : null;
        if (url === "./katalog.json") return { ok: true, status: 200, json: async () => ({ publishable: "pk_test", region_id: "reg_cz" }) };
        if (url.startsWith("/store/products?")) return { ok: true, status: 200, json: async () => ({ products: euProducts }) };
        if (url === "/store/carts" && method === "POST") {
            cartCreates += 1;
            const vId = body.items[0].variant_id;
            cartItems.push(vId === "var_poucena"
                ? { id: "li_1", variant_id: "var_poucena", variant_sku: "AKAD-POUCENA", quantity: 1, title: "Školení osob poučených", unit_price: 1490, requires_shipping: false }
                : { id: "li_2", variant_id: "var_e2a", variant_sku: "AKAD-E2A-ELEKTRO", quantity: 1, title: "Elektrotechnik (E2A)", unit_price: 3900, requires_shipping: false }
            );
            return { ok: true, status: 200, json: async () => ({ cart: { id: "cart_eu_shared_1" } }) };
        }
        if (url === "/store/carts/cart_eu_shared_1/line-items" && method === "POST") {
            cartItems.push({ id: "li_2", variant_id: "var_e2a", variant_sku: "AKAD-E2A-ELEKTRO", quantity: 1, title: "Elektrotechnik (E2A)", unit_price: 3900, requires_shipping: false });
            return { ok: true, status: 200, json: async () => ({ cart: { id: "cart_eu_shared_1" } }) };
        }
        if (url.startsWith("/store/carts/cart_eu_shared_1?")) {
            const sum = cartItems.reduce((acc, i) => acc + i.unit_price * i.quantity, 0);
            return { ok: true, status: 200, json: async () => ({ cart: { id: "cart_eu_shared_1", currency_code: "czk", total: sum, subtotal: sum, shipping_total: 0, items: cartItems.slice() } }) };
        }
        throw new Error("Unexpected EU fetch: " + method + " " + url);
    };

    const euSession = new Map();
    const hEu1 = createHarness({ hostname: "www.polarita.eu", pathname: "/", search: "" }, euFetch, euSession);
    await hEu1.sandbox.load();
    await hEu1.sandbox.addToCart("var_poucena", "Školení osob poučených", null);
    assert.strictEqual(cartCreates, 1);

    // Odkaz "Detail kurzu" pro E2A na .eu musí nést ?obchod=eu&kosik=cart_eu_shared_1
    const e2aLinks = findNodes(hEu1.elements.get("katalog-seznam"), (n) => n.tagName === "A" && n.dataset.detailSku === "AKAD-E2A-ELEKTRO");
    assert.strictEqual(e2aLinks.length, 1);
    const detailHref = e2aLinks[0].href;
    assert.ok(detailHref.includes("obchod=eu") && detailHref.includes("kosik=cart_eu_shared_1"), "Detail link na .eu musí přenášet obchod=eu a kosik: " + detailHref);

    // Spustíme reálný inline bridge skript z elektrotechnik-e2a.astro nad touto URL
    const scriptMatch = detailAstro.match(/<script is:inline data-polarita-eu-cart-bridge="true">([\s\S]*?)<\/script>/);
    assert.ok(scriptMatch, "elektrotechnik-e2a.astro musí obsahovat data-polarita-eu-cart-bridge skript.");
    const detailUrlObj = new URL(detailHref);
    const ctaLink = makeDomNode("", "a", null);
    ctaLink.href = "/obchod/?kurz=AKAD-E2A-ELEKTRO&pridat=1";
    ctaLink.attrs.href = ctaLink.href;
    const bridgeSandbox = {
        URL, URLSearchParams, String,
        window: { location: { href: detailUrlObj.toString(), origin: detailUrlObj.origin, search: detailUrlObj.search } },
        document: { querySelectorAll() { return [ctaLink]; } },
    };
    vm.createContext(bridgeSandbox);
    vm.runInContext(scriptMatch[1], bridgeSandbox);
    assert.ok(ctaLink.href.startsWith("https://www.polarita.eu/?"), "CTA z detailu musí vrátit zákazníka zpět na .eu: " + ctaLink.href);
    assert.ok(ctaLink.href.includes("kurz=AKAD-E2A-ELEKTRO") && ctaLink.href.includes("pridat=1") && ctaLink.href.includes("kosik=cart_eu_shared_1"), ctaLink.href);

    // Návrat na .eu (dokonce i s prázdnou novou sessionStorage!) převezme kosik=cart_eu_shared_1 a přidá 3 900 Kč -> 5 390 Kč!
    const returnUrlObj = new URL(ctaLink.href);
    const hEu2 = createHarness({ hostname: "www.polarita.eu", pathname: "/", search: returnUrlObj.search }, euFetch, new Map());
    await hEu2.sandbox.load();
    assert.strictEqual(cartCreates, 1, "Nesmí založit druhý košík!");
    const celkemText = hEu2.elements.get("celkem").textContent;
    assert.ok(celkemText.includes("5\u00a0390") || celkemText.includes("5 390"), "Souhrnný košík musí být 5 390 Kč: " + celkemText);

    // === 7. Chybějící / neznámá cena položky -> zobrazí 'Cena nedostupná' místo '0 Kč' a zablokuje odeslání ===
    assert.strictEqual(hEu2.sandbox.money(null, "czk"), "Cena nedostupná");
    assert.strictEqual(hEu2.sandbox.money(undefined, "czk"), "Cena nedostupná");
    assert.strictEqual(hEu2.sandbox.money(Number.NaN, "czk"), "Cena nedostupná");
    assert.ok(hEu2.sandbox.money(0, "czk").includes("0"), "Explicitní nula (např. zůstatek 0 Kč / doprava 0 Kč) zůstává 0 Kč.");
    vm.runInContext('cart = { id: "cart_noprice", currency_code: "czk", total: null, items: [{ id: "li_x", title: "Kurz bez ceny", variant_sku: "AKAD-POUCENA", quantity: 1, unit_price: undefined }] }; renderCart();', hEu2.sandbox);
    assert.strictEqual(hEu2.elements.get("celkem").textContent, "Cena nedostupná");
    assert.strictEqual(hEu2.elements.get("odeslat").disabled, true);
    assert.ok(!collectText(hEu2.elements.get("kosik-polozky")).includes("0\u00a0Kč") && !collectText(hEu2.elements.get("kosik-polozky")).includes("0 Kč"));
})().catch((err) => {
    console.error(err);
    process.exit(1);
});
"""
        proc = subprocess.run(
            [NODE_BIN, "-e", harness, str(NAKUP_JS), str(WEB_DIR / "src" / "pages" / "akademie" / "elektrotechnik-e2a.astro")],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + "\n" + proc.stderr)


if __name__ == "__main__":
    unittest.main()
