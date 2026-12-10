"""Ověří výstup Astro před přepnutím vydání ve firemní VM."""
from html.parser import HTMLParser
import json
from pathlib import Path
import sys


class Stranka(HTMLParser):
    def __init__(self):
        super().__init__()
        self.links = set()
        self.cmp = 0
        self.cmp_src = None
        self.robots = None
        self.text = []
        self.in_schema = False
        self.schema = []

    def handle_starttag(self, tag, attrs):
        attr = dict(attrs)
        if tag == "a":
            self.links.add(attr.get("href"))
        if tag == "meta" and attr.get("name") == "robots":
            self.robots = attr.get("content")
        if tag == "script":
            if attr.get("src") in {"/web-test/souhlas.js", "/souhlas.js"} and "defer" in attr and set(attr) == {"src", "defer"}:
                self.cmp += 1
                self.cmp_src = attr.get("src")
                return
            if attr.get("data-polarita-widget") == "chatwoot-ce" and "src" not in attr:
                return
            if "src" in attr or attr.get("type") != "application/ld+json":
                raise ValueError("Neočekávaný spustitelný skript ve statické stránce.")
            self.in_schema = True

    def handle_endtag(self, tag):
        if tag == "script":
            self.in_schema = False

    def handle_data(self, value):
        if self.in_schema:
            self.schema.extend(json.loads(value)["@graph"])
        else:
            self.text.append(value)


def over(root, ceny):
    files = {
        "index.html",
        "sluzby/index.html",
        "projekce-a-revize/index.html",
        "rozvadece/index.html",
        "elektromobilita-dlm/index.html",
        "akademie/index.html",
        "akademie/poucena/index.html",
        "akademie/elektrotechnik-e2a/index.html",
        "akademie/vedouci-elektrotechnik/index.html",
        "akademie/trenazer-rt/index.html",
        "o-nas/index.html",
        "faq/index.html",
        "clanky/index.html",
        "clanky/wallboxy-svj-dlm/index.html",
        "clanky/revize-svj-odpovednost/index.html",
        "prevzeti-sanonu/index.html",
        "kalkulacka-svj/index.html",
        "llms.txt",
        "llms-full.txt",
        "sitemap.xml",
        "robots.txt",
        "souhlas.js",
        "reklama-test.js",
        "obchod/index.html",
        "obchod/nakup.js",
        "brand/polarita-logo.jpg",
        "brand/polarita-logo-stinovane.jpg",
        "brand/polarita-logo-bw.jpg",
        "brand/polarita-logo-bw-stinovane.jpg",
        "brand/polarita-logo-ohen.jpg",
    }
    found = {p.relative_to(root).as_posix() for p in root.rglob("*") if p.is_file()}
    if found != files or any(p.is_symlink() for p in root.rglob("*")):
        diff_missing = sorted(files - found)
        diff_extra = sorted(found - files)
        raise ValueError(f"Sada veřejných souborů se liší od očekávaného výstupu Astro (chybí: {diff_missing}, navíc: {diff_extra}).")
    shop = (root / "obchod/index.html").read_text()
    if 'src="./nakup.js' not in shop or 'id="odeslat"' not in shop:
        raise ValueError("V sestavení chybí ovládání nákupu v e-shopu.")
    home, transfer, calculator = Stranka(), Stranka(), Stranka()
    home.feed((root / "index.html").read_text())
    transfer.feed((root / "prevzeti-sanonu/index.html").read_text())
    calculator.feed((root / "kalkulacka-svj/index.html").read_text())
    faq_page, article_dlm, article_rev = Stranka(), Stranka(), Stranka()
    faq_page.feed((root / "faq/index.html").read_text())
    article_dlm.feed((root / "clanky/wallboxy-svj-dlm/index.html").read_text())
    article_rev.feed((root / "clanky/revize-svj-odpovednost/index.html").read_text())
    academy_pages = {}
    for slug in (
        "akademie/index.html",
        "akademie/poucena/index.html",
        "akademie/elektrotechnik-e2a/index.html",
        "akademie/vedouci-elektrotechnik/index.html",
        "akademie/trenazer-rt/index.html",
    ):
        page = Stranka()
        page.feed((root / slug).read_text())
        academy_pages[slug] = page
    assert home.cmp == transfer.cmp == calculator.cmp == faq_page.cmp == 1
    for slug, page in academy_pages.items():
        assert page.cmp == 1, slug
    assert home.robots == "index,follow"
    base = "/web-test/" if home.cmp_src == "/web-test/souhlas.js" else "/"
    assert "Model roční úspory" in calculator.text
    for link in (f"{base}kalkulacka-svj/", "/konfigurator", f"{base}prevzeti-sanonu/", f"{base}sluzby/", f"{base}faq/", f"{base}clanky/", f"{base}akademie/"):
        assert link in home.links, link
    assert f"{base}obchod/?kurz=AKAD-E2A-ELEKTRO&pridat=1" in academy_pages["akademie/elektrotechnik-e2a/index.html"].links
    assert f"{base}obchod/?kurz=AKAD-E2A-VEDOUCI&pridat=1" in academy_pages["akademie/vedouci-elektrotechnik/index.html"].links
    assert f"{base}obchod/?kurz=AKAD-POUCENA&pridat=1" in academy_pages["akademie/poucena/index.html"].links
    assert f"{base}obchod/?kurz=AKAD-TRENAZER-RT&pridat=1" in academy_pages["akademie/trenazer-rt/index.html"].links
    assert "/lhutnik-test/spisy" in transfer.links or "https://firma.polarita.cz/spisy" in transfer.links
    assert "/prevzeti-sanonu/" in (root / "llms.txt").read_text()
    assert "14180324" in (root / "llms-full.txt").read_text()
    assert "https://www.polarita.cz/sitemap.xml" in (root / "robots.txt").read_text()
    assert "https://www.polarita.cz/clanky/wallboxy-svj-dlm/" in (root / "sitemap.xml").read_text()
    published = {v["name"]: v["offers"]["price"] for v in home.schema if v["@type"] == "Service"}
    assert published == {v["label"]: v["base_monthly_per_object_hellers"] / 100 for v in ceny["mrr_tariffs"]}
    visible = " ".join(" ".join(home.text).split())
    for name, price in published.items():
        assert name in visible and format(price, ",.0f").replace(",", " ") + " Kč" in visible
    assert {"Organization", "LocalBusiness"} <= {v["@type"] for v in home.schema}
    assert any(v["@type"] == "FAQPage" and len(v["mainEntity"]) == 2 for v in transfer.schema)
    assert any(v["@type"] == "FAQPage" and len(v["mainEntity"]) >= 10 for v in faq_page.schema)
    assert any(v["@type"] == "Article" for v in article_dlm.schema)
    assert any(v["@type"] == "Article" for v in article_rev.schema)
    print(f"Astro zveřejnilo {len(published)} tarify podle schváleného ceníku, všechny podstránky, FAQ, články a GEO soubory.")


if __name__ == "__main__":
    over(Path(sys.argv[1]), json.loads(Path(sys.argv[2]).read_text()))
