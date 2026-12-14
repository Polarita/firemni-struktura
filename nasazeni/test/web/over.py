"""Ověří výstup Astro před přepnutím vydání ve firemní VM."""
from html.parser import HTMLParser
import json
import os
from pathlib import Path
import posixpath
import sys
from urllib.parse import urlsplit

HTML_PAGES = (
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
    "obchod/index.html",
)

WEB_LAYOUT_PAGES = tuple(p for p in HTML_PAGES if p != "obchod/index.html")

ALLOWED_RUNTIME_ENDPOINTS = frozenset({
    "/obchod/katalog.json",
    "/packs/js/sdk.js",
})
ALLOWED_RUNTIME_PREFIXES = ("/store/",)
ALLOWED_PREVIEW_ENDPOINTS = frozenset({
    "/konfigurator",
    "/lhutnik-test/spisy",
})
EXTERNAL_SCHEMES = ("http:", "https:", "mailto:", "tel:", "data:", "javascript:")


class Stranka(HTMLParser):
    def __init__(self, page_rel=""):
        super().__init__()
        self.page_rel = page_rel
        self.links = set()
        self.refs = []
        self.cmp = 0
        self.cmp_src = None
        self.robots = None
        self.text = []
        self.in_schema = False
        self.schema = []

    def handle_starttag(self, tag, attrs):
        attr = dict(attrs)
        if tag == "a" and "href" in attr:
            href = attr.get("href") or ""
            self.links.add(href)
            self.refs.append(("a", "href", href))
        elif tag == "img" and "src" in attr:
            self.refs.append(("img", "src", attr.get("src") or ""))
        elif tag == "form" and "action" in attr:
            self.refs.append(("form", "action", attr.get("action") or ""))
        elif tag == "link" and "href" in attr:
            self.refs.append(("link", "href", attr.get("href") or ""))
        if tag == "meta" and attr.get("name") == "robots":
            self.robots = attr.get("content")
        if tag == "script":
            if "src" in attr:
                src = attr.get("src") or ""
                self.refs.append(("script", "src", src))
                if src in {"/web-test/souhlas.js", "/souhlas.js"} and "defer" in attr and set(attr) == {"src", "defer"}:
                    self.cmp += 1
                    self.cmp_src = src
                    return
                if self.page_rel == "obchod/index.html" and urlsplit(src).path in {"./nakup.js", "nakup.js", "/obchod/nakup.js", "/web-test/obchod/nakup.js"}:
                    return
                raise ValueError(f"{self.page_rel}: Neočekávaný externí skript ve statické stránce ({src!r}).")
            if attr.get("data-polarita-widget") == "chatwoot-ce":
                return
            if self.page_rel == "kalkulacka-svj/index.html" and attr.get("data-polarita-calculator") == "svj":
                return
            if self.page_rel.startswith("akademie/") and attr.get("data-polarita-eu-cart-bridge") == "true":
                return
            if attr.get("type") != "application/ld+json":
                raise ValueError(f"{self.page_rel}: Neočekávaný spustitelný skript ve statické stránce.")
            self.in_schema = True

    def handle_endtag(self, tag):
        if tag == "script":
            self.in_schema = False

    def handle_data(self, value):
        if self.in_schema:
            self.schema.extend(json.loads(value)["@graph"])
        else:
            self.text.append(value)


def _normalize_web_base(raw_base=None):
    if raw_base is None:
        raw_base = os.environ.get("POLARITA_WEB_BASE", "")
    cleaned = str(raw_base or "").strip()
    if not cleaned or cleaned == "/":
        return "/", True
    if not cleaned.startswith("/"):
        cleaned = "/" + cleaned
    if not cleaned.endswith("/"):
        cleaned = cleaned + "/"
    return cleaned, False


def _audit_rendered_refs(root, page_rel, refs, expected_base, is_public):
    parent_dir = posixpath.dirname(page_rel)
    root_resolved = root.resolve()

    for tag, attr_name, raw_val in refs:
        val = (raw_val or "").strip()
        if not val or val.startswith("#"):
            continue
        lower = val.lower()
        if lower.startswith(EXTERNAL_SCHEMES) or val.startswith("//"):
            continue

        if is_public and (val == "/web-test" or val.startswith("/web-test/")):
            raise ValueError(
                f"{page_rel}: zakázaný odkaz náhledu /web-test ve veřejném sestavení: <{tag} {attr_name}={val!r}>"
            )

        parsed = urlsplit(val)
        path = parsed.path
        if not path:
            continue

        if path in ALLOWED_RUNTIME_ENDPOINTS or any(path.startswith(pfx) for pfx in ALLOWED_RUNTIME_PREFIXES):
            continue
        if not is_public and path in ALLOWED_PREVIEW_ENDPOINTS:
            continue

        if path.startswith("/"):
            if not is_public and (path == expected_base.rstrip("/") or path.startswith(expected_base)):
                stripped = path[len(expected_base):] if path.startswith(expected_base) else ""
            else:
                stripped = path.lstrip("/")
            rel_norm = posixpath.normpath(stripped) if stripped else ""
        else:
            joined = posixpath.join(parent_dir, path) if parent_dir else path
            rel_norm = posixpath.normpath(joined)

        if rel_norm == ".":
            rel_norm = ""
        if rel_norm == ".." or rel_norm.startswith("../"):
            raise ValueError(
                f"{page_rel}: cesta uniká mimo dist/: <{tag} {attr_name}={val!r}>"
            )

        if rel_norm == "" or path.endswith("/"):
            candidates = [root / rel_norm / "index.html"] if rel_norm else [root / "index.html"]
        else:
            candidates = [root / rel_norm, root / rel_norm / "index.html"]

        matched = False
        for candidate in candidates:
            try:
                resolved = candidate.resolve()
            except OSError:
                continue
            if (resolved == root_resolved or root_resolved in resolved.parents) and resolved.is_file():
                matched = True
                break

        if not matched:
            raise ValueError(
                f"{page_rel}: nefunkční interní odkaz nebo soubor <{tag} {attr_name}={val!r}> (nenalezeno v dist/)"
            )


def over(root, ceny, web_base=None):
    expected_base, is_public = _normalize_web_base(web_base)
    files = {
        *HTML_PAGES,
        "llms.txt",
        "llms-full.txt",
        "sitemap.xml",
        "robots.txt",
        "souhlas.js",
        "reklama-test.js",
        "obchod/nakup.js",
        "obchod/katalog.json",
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

    shop = (root / "obchod/index.html").read_text(encoding="utf-8")
    if 'src="./nakup.js' not in shop or 'id="odeslat"' not in shop:
        raise ValueError("V sestavení chybí ovládání nákupu v e-shopu.")
    if "Objednat s povinností platby" not in shop:
        raise ValueError("Tlačítko objednávky musí dle výkladu ČOI obsahovat 'Objednat s povinností platby'.")
    if "Dokončit objednávku" in shop:
        raise ValueError("Tlačítko objednávky nesmí používat nejednoznačný popisek 'Dokončit objednávku'.")

    katalog_path = root / "obchod/katalog.json"
    if not katalog_path.is_file():
        raise ValueError("V sestavení chybí /obchod/katalog.json.")
    try:
        katalog_data = json.loads(katalog_path.read_text(encoding="utf-8"))
    except Exception as exc:
        raise ValueError(f"/obchod/katalog.json není platný JSON: {exc}") from exc
    if not isinstance(katalog_data, dict):
        raise ValueError("/obchod/katalog.json musí být JSON objekt.")
    for req_key in ("academy_url", "publishable", "region_id"):
        if not isinstance(katalog_data.get(req_key), str) or not katalog_data[req_key].strip():
            raise ValueError(f"/obchod/katalog.json postrádá povinný klíč {req_key!r}.")
    courses = katalog_data.get("courses")
    if not isinstance(courses, list):
        raise ValueError("/obchod/katalog.json musí obsahovat seznam 'courses' se všemi 4 kurzy Akademie.")
    expected_courses = {
        "AKAD-POUCENA": 1490,
        "AKAD-E2A-ELEKTRO": 3900,
        "AKAD-E2A-VEDOUCI": 4900,
        "AKAD-TRENAZER-RT": 2490,
    }
    found_courses = {}
    for item in courses:
        if isinstance(item, dict) and isinstance(item.get("sku"), str):
            found_courses[item["sku"]] = item.get("price_czk")
    if found_courses != expected_courses:
        raise ValueError(
            f"/obchod/katalog.json musí obsahovat přesně 4 kurzy Akademie {expected_courses!r}, nalezeno {found_courses!r}."
        )

    pages = {}
    for page_rel in HTML_PAGES:
        page = Stranka(page_rel)
        page.feed((root / page_rel).read_text(encoding="utf-8"))
        _audit_rendered_refs(root, page_rel, page.refs, expected_base, is_public)
        pages[page_rel] = page

    expected_cmp_src = f"{expected_base}souhlas.js"
    for page_rel in WEB_LAYOUT_PAGES:
        page = pages[page_rel]
        if page.cmp != 1 or page.cmp_src != expected_cmp_src:
            raise ValueError(
                f"{page_rel}: očekáván právě 1 skript souhlasu {expected_cmp_src!r}, nalezeno cmp={page.cmp}, src={page.cmp_src!r}."
            )

    home = pages["index.html"]
    transfer = pages["prevzeti-sanonu/index.html"]
    calculator = pages["kalkulacka-svj/index.html"]
    faq_page = pages["faq/index.html"]
    article_dlm = pages["clanky/wallboxy-svj-dlm/index.html"]
    article_rev = pages["clanky/revize-svj-odpovednost/index.html"]

    assert home.robots == "index,follow"
    base = expected_base
    assert "Model roční úspory" in calculator.text
    for link in (
        f"{base}kalkulacka-svj/",
        f"{base}sluzby/#pausaly",
        f"{base}prevzeti-sanonu/",
        f"{base}sluzby/",
        f"{base}faq/",
        f"{base}clanky/",
        f"{base}akademie/",
    ):
        assert link in home.links, link
    assert f"{base}obchod/?kurz=AKAD-E2A-ELEKTRO&pridat=1" in pages["akademie/elektrotechnik-e2a/index.html"].links
    assert f"{base}obchod/?kurz=AKAD-E2A-VEDOUCI&pridat=1" in pages["akademie/vedouci-elektrotechnik/index.html"].links
    assert f"{base}obchod/?kurz=AKAD-POUCENA&pridat=1" in pages["akademie/poucena/index.html"].links
    assert f"{base}obchod/?kurz=AKAD-TRENAZER-RT&pridat=1" in pages["akademie/trenazer-rt/index.html"].links
    assert "/lhutnik-test/spisy" in transfer.links or "https://firma.polarita.cz/spisy" in transfer.links
    assert "/prevzeti-sanonu/" in (root / "llms.txt").read_text(encoding="utf-8")
    assert "14180324" in (root / "llms-full.txt").read_text(encoding="utf-8")
    assert "https://www.polarita.cz/sitemap.xml" in (root / "robots.txt").read_text(encoding="utf-8")
    assert "https://www.polarita.cz/clanky/wallboxy-svj-dlm/" in (root / "sitemap.xml").read_text(encoding="utf-8")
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
    over(Path(sys.argv[1]), json.loads(Path(sys.argv[2]).read_text(encoding="utf-8")))
