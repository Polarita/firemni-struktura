#!/usr/bin/env python3
"""Ověří nákup kurzu Akademie Polarita v Chromiu proti aktuálnímu e-shopu (N34 / N09).

Kontroluje živý 4kurzový katalog Akademie Polarita dle `akademie-kurzy-data.json`:
- ověří zobrazení všech 4 kurzů (`AKAD-POUCENA`, `AKAD-E2A-ELEKTRO`,
  `AKAD-E2A-VEDOUCI`, `AKAD-TRENAZER-RT`) včetně názvů a cen v Kč,
- přidá vybraný kurz do košíku a atomicky uloží `cart_...` ID pro obnovení,
- ověří ochranu e-mailu kupujícího dle N09 (pole `#zakaznik-email` je prázdné,
  prázdný i firemní e-mail blokuje dokončení objednávky),
- zadá explicitní e-mail a jméno kupujícího, dokončí objednávku a ověří doklad,
- ověří idempotentní opakované zobrazení potvrzení po obnovení stránky,
- volitelně ověří zápis konkrétního účastníka proti exportu zápisů Akademie.
"""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import re
import sys
from typing import Any, Mapping, Sequence

CART_STORAGE_KEY = "polarita-obchod-v2"
CART_ID_RE = re.compile(r"^cart_[A-Za-z0-9_]{8,}$")
HOST_RE = re.compile(r"^[a-z0-9-]+(?:[.][a-z0-9-]+)+[.]ts[.]net$")

EXPECTED_COURSE_ORDER: tuple[str, ...] = (
    "AKAD-POUCENA",
    "AKAD-E2A-ELEKTRO",
    "AKAD-E2A-VEDOUCI",
    "AKAD-TRENAZER-RT",
)

EXPECTED_HANDLES: dict[str, str] = {
    "AKAD-POUCENA": "kurz-akad-poucena",
    "AKAD-E2A-ELEKTRO": "kurz-akad-e2a-elektro",
    "AKAD-E2A-VEDOUCI": "kurz-akad-e2a-vedouci",
    "AKAD-TRENAZER-RT": "kurz-akad-trenazer-rt",
}

FORBIDDEN_DEFAULT_EMAILS: tuple[str, ...] = (
    "objednavka@polarita.cz",
    "info@polarita.cz",
    "servis@polarita.cz",
    "noreply@polarita.cz",
)

BUYER_EMAIL_RE = re.compile(r"^[^\s@]+@[^\s@]+\.[^\s@]{2,}$")

DEFAULT_TARGET_COURSE_SKU = "AKAD-POUCENA"
DEFAULT_TEST_BUYER_EMAIL = "ucastnik.e2e@priklad.cz"
DEFAULT_TEST_BUYER_NAME = "Jan Testovací"

ADD_TO_CART_BUTTON_LABEL = "Přidat do košíku"
CHECKOUT_BUTTON_LABEL = "Dokončit objednávku"
ONLINE_DELIVERY_TEXT = "Online doručení — přístup do Akademie Polarita e-mailem"
ORDER_CONFIRMED_HEADING = "Objednávka přijata"

REPO_COURSES_DATA_FILE = Path(__file__).resolve().parents[2] / "produkce" / "akademie-kurzy-data.json"
PROD_COURSES_DATA_FILE = Path("/srv/polarita/infra/produkce/akademie-kurzy-data.json")


def resolve_courses_data_file(data_file: Path | str | None = None) -> Path:
    """Vrátí cestu k `akademie-kurzy-data.json` z argumentu, repozitáře nebo nasazení."""
    if data_file is not None:
        return Path(data_file)
    if REPO_COURSES_DATA_FILE.is_file():
        return REPO_COURSES_DATA_FILE
    return PROD_COURSES_DATA_FILE


def is_forbidden_default_email(raw: str) -> bool:
    """Shodná kontrola s `nakup.js` (N09): zakázané firemní a `.test` adresy."""
    normalized = str(raw or "").strip().lower()
    if not normalized:
        return False
    if normalized in FORBIDDEN_DEFAULT_EMAILS:
        return True
    return normalized.endswith("@polarita.test")


def is_valid_buyer_email(raw: str) -> bool:
    """Shodná kontrola s `nakup.js` (N09): platný vlastní e-mail kupujícího."""
    normalized = str(raw or "").strip().lower()
    if not normalized or is_forbidden_default_email(normalized):
        return False
    return bool(BUYER_EMAIL_RE.fullmatch(normalized))


def load_expected_courses(data_file: Path | str | None = None) -> list[dict[str, Any]]:
    """Načte kanonické 4 kurzy Akademie Polarita z `akademie-kurzy-data.json`."""
    path = resolve_courses_data_file(data_file)
    if not path.is_file():
        raise FileNotFoundError(f"Chybí kanonický katalog kurzů: {path}")
    raw = json.loads(path.read_text(encoding="utf-8"))
    raw_courses = raw.get("courses") if isinstance(raw, dict) else None
    if not isinstance(raw_courses, list) or not raw_courses:
        raise ValueError(f"Soubor {path} neobsahuje neprázdný seznam 'courses'.")

    courses: list[dict[str, Any]] = []
    for item in raw_courses:
        if not isinstance(item, dict):
            continue
        sku = str(item.get("shortname") or item.get("code") or "").strip()
        title = str(item.get("fullname") or item.get("name") or "").strip()
        price_raw = item.get("price_czk")
        qualification_type = str(item.get("qualification_type") or "").strip()
        if not sku or not title or isinstance(price_raw, bool) or not isinstance(price_raw, (int, float)):
            raise ValueError(f"Neplatný záznam kurzu v {path}: {item!r}")
        price_czk = int(price_raw)
        if price_czk <= 0:
            raise ValueError(f"Kurz {sku} musí mít kladnou cenu v Kč, obdrženo: {price_czk}")
        courses.append(
            {
                "sku": sku,
                "title": title,
                "price_czk": price_czk,
                "qualification_type": qualification_type,
                "handle": EXPECTED_HANDLES.get(sku, f"kurz-{re.sub(r'[^a-z0-9]+', '-', sku.lower()).strip('-')}"),
            }
        )

    order_index = {sku: idx for idx, sku in enumerate(EXPECTED_COURSE_ORDER)}
    courses.sort(key=lambda c: (order_index.get(c["sku"], 99), c["title"]))

    skus = tuple(c["sku"] for c in courses)
    if skus != EXPECTED_COURSE_ORDER:
        raise ValueError(f"Očekávány 4 kurzy {EXPECTED_COURSE_ORDER}, v {path} nalezeno {skus}.")
    return courses


def format_czk_pattern(amount: int) -> str:
    """Sestaví regex pro formát částky z `Intl.NumberFormat('cs-CZ', {currency: 'CZK'})`."""
    grouped = f"{int(amount):,}".split(",")
    digits_pattern = r"[\s\u00a0\u202f]?".join(grouped)
    return rf"{digits_pattern}(?:,00)?[\s\u00a0\u202f]*Kč"


def format_czk_regex(amount: int) -> re.Pattern[str]:
    """Vrátí zkompilovaný regex pro přesnou shodu formátované ceny v Kč."""
    return re.compile(rf"^{format_czk_pattern(amount)}$")


def build_receipt_regex(expected_price_czk: int) -> re.Pattern[str]:
    """Vrátí regex odpovídající dokladu z `nakup.js` (`receipt(order)`)."""
    price_pat = format_czk_pattern(expected_price_czk)
    return re.compile(
        rf"^Číslo objednávky #(?P<display_id>[0-9]+) · Celkem {price_pat} · "
        r"Přístupové údaje k vybraným kurzům Akademie Polarita zašleme na uvedený e-mail po úhradě\.$"
    )


def parse_receipt_order_id(receipt_text: str, expected_price_czk: int) -> str:
    """Ověří text dokladu objednávky a vrátí číslo objednávky `display_id`."""
    match = build_receipt_regex(expected_price_czk).fullmatch(receipt_text.strip())
    if not match:
        raise ValueError(
            f"Potvrzení objednávky neodpovídá očekávanému formátu ani ceně {expected_price_czk} Kč: {receipt_text!r}"
        )
    return match.group("display_id")


def verify_participant_enrolment(
    enrolment_records: Sequence[Mapping[str, Any]],
    *,
    buyer_email: str,
    course_sku: str,
    expected_price_czk: int | None = None,
    order_display_id: str | None = None,
) -> Mapping[str, Any]:
    """Ověří, že konkrétní účastník je zapsán přesně jednou se shodným e-mailem a kurzem."""
    normalized_email = buyer_email.strip().lower()
    if not is_valid_buyer_email(normalized_email):
        raise ValueError(f"Neplatný e-mail kupujícího pro kontrolu zápisu: {buyer_email!r}")

    matches: list[Mapping[str, Any]] = []
    for rec in enrolment_records:
        rec_email = str(rec.get("email") or rec.get("buyer_email") or "").strip().lower()
        rec_sku = str(
            rec.get("course_shortname") or rec.get("course_sku") or rec.get("sku") or ""
        ).strip()
        if rec_email != normalized_email or rec_sku != course_sku:
            continue
        if order_display_id is not None and rec.get("order_display_id") is not None:
            if str(rec["order_display_id"]).strip() != str(order_display_id).strip():
                continue
        if expected_price_czk is not None and rec.get("price_czk") is not None:
            if int(rec["price_czk"]) != int(expected_price_czk):
                raise ValueError(
                    f"Cena v zápisu účastníka ({rec['price_czk']} Kč) neodpovídá katalogu ({expected_price_czk} Kč)."
                )
        matches.append(rec)

    if len(matches) == 0:
        raise ValueError(
            f"Účastník {normalized_email} nebyl nalezen v záznamech zápisu pro kurz {course_sku}."
        )
    if len(matches) > 1:
        raise ValueError(
            f"Duplicitní zápis účastníka {normalized_email} do kurzu {course_sku} ({len(matches)} záznamy)."
        )
    return matches[0]


def _atomic_write_cart_state(state_file: Path, cart_id: str) -> None:
    tmp = state_file.with_suffix(".next")
    with tmp.open("w", encoding="utf-8") as fh:
        fh.write(cart_id + "\n")
        fh.flush()
        os.fsync(fh.fileno())
    tmp.replace(state_file)


def run_browser_e2e(
    *,
    host: str | None,
    state_file: Path,
    password: str | None = None,
    shop_url: str | None = None,
    target_sku: str = DEFAULT_TARGET_COURSE_SKU,
    buyer_email: str = DEFAULT_TEST_BUYER_EMAIL,
    buyer_name: str = DEFAULT_TEST_BUYER_NAME,
    data_file: Path | str | None = None,
    enrolment_json: Path | None = None,
    timeout_ms: int = 90000,
) -> dict[str, Any]:
    """Spustí kompletní prohlížečovou regresi 4kurzového e-shopu Akademie Polarita."""
    if not is_valid_buyer_email(buyer_email):
        raise ValueError(f"Neplatný nebo zakázaný e-mail kupujícího: {buyer_email!r}")

    courses = load_expected_courses(data_file)
    courses_by_sku = {c["sku"]: c for c in courses}
    if target_sku not in courses_by_sku:
        raise ValueError(f"Neznámý kód kurzu {target_sku!r}; povolené: {sorted(courses_by_sku)}")
    target_course = courses_by_sku[target_sku]

    if shop_url is None:
        if not host or not HOST_RE.fullmatch(host):
            raise ValueError("Neplatné jméno testovacího serveru.")
        origin = "https://" + host
        shop_origin = origin + ":8450"
        target_shop_url = shop_origin + "/obchod/"
        if not password:
            raise ValueError("Chybí heslo testovacího správce.")
    else:
        origin = None
        target_shop_url = shop_url.rstrip("/") + "/" if not shop_url.endswith("/") else shop_url
        parsed_origin = re.match(r"^(https?://[^/]+)", target_shop_url)
        if not parsed_origin:
            raise ValueError(f"Neplatná adresa obchodu: {shop_url!r}")
        shop_origin = parsed_origin.group(1)

    saved_cart = state_file.read_text(encoding="utf-8").strip() if state_file.exists() else ""
    if saved_cart and not CART_ID_RE.fullmatch(saved_cart):
        raise ValueError("Neočekávaný identifikátor uloženého košíku.")

    from playwright.sync_api import expect, sync_playwright

    expect.set_options(timeout=timeout_ms)
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch()
        try:
            context = browser.new_context(locale="cs-CZ")
            if saved_cart:
                initial = json.dumps({"cart": saved_cart})
                context.add_init_script(
                    f"if (location.origin === {json.dumps(shop_origin)}) "
                    f"sessionStorage.setItem({json.dumps(CART_STORAGE_KEY)}, {json.dumps(initial)});"
                )
            page = context.new_page()
            page.set_default_timeout(timeout_ms)

            if origin is not None:
                page.goto(origin, wait_until="domcontentloaded")
                page.locator("#u").fill("spravce")
                page.locator("#p").fill(password or "")
                page.locator("form button").click()
                link = page.get_by_role("link", name="Vyzkoušet nákup v e-shopu")
                expect(link).to_have_attribute("href", target_shop_url)
                link.click()
            else:
                page.goto(target_shop_url, wait_until="domcontentloaded")

            # 1. Ověření všech 4 publikovaných kurzů Akademie Polarita a jejich cen.
            expect(page.locator("#katalog")).to_be_visible()
            expect(page.locator("#katalog-seznam .kurz-karta")).to_have_count(len(courses))
            for course in courses:
                card = page.locator(f'.kurz-karta[data-sku="{course["sku"]}"]')
                expect(card).to_be_visible()
                expect(card.locator(".kurz-nazev")).to_have_text(course["title"])
                expect(card.locator(".kurz-cena")).to_have_text(format_czk_regex(course["price_czk"]))
                expect(card.get_by_role("button", name=ADD_TO_CART_BUTTON_LABEL)).to_be_visible()

            cart_id = saved_cart
            if not cart_id:
                target_card = page.locator(f'.kurz-karta[data-sku="{target_course["sku"]}"]')
                target_card.get_by_role("button", name=ADD_TO_CART_BUTTON_LABEL).click()
                expect(page.locator("#kosik")).to_be_visible()
                cart_id = page.evaluate(
                    f"(JSON.parse(sessionStorage.getItem({json.dumps(CART_STORAGE_KEY)}) || '{{}}')).cart || ''"
                )
                if not CART_ID_RE.fullmatch(str(cart_id)):
                    raise ValueError("Prohlížeč nezískal skutečný košík Medusy.")
                _atomic_write_cart_state(state_file, str(cart_id))

            expect(page.locator("#kosik:visible,#potvrzeno:visible")).to_have_count(1)
            if page.locator("#kosik").is_visible():
                expect(page.locator("#kosik-polozky")).to_contain_text(target_course["title"])
                expect(page.locator("#kosik-polozky")).to_contain_text(target_course["sku"])
                expect(page.locator("#doprava")).to_contain_text(ONLINE_DELIVERY_TEXT)
                expect(page.locator("#doprava")).to_contain_text(re.compile(format_czk_pattern(0)))
                expect(page.locator("#celkem")).to_have_text(format_czk_regex(target_course["price_czk"]))

                # 2. Kontrola N09: prázdné pole e-mailu a odmítnutí prázdné i firemní adresy.
                email_input = page.locator("#zakaznik-email")
                expect(email_input).to_have_value("")

                checkout_btn = page.locator("#odeslat")
                expect(checkout_btn).to_have_text(CHECKOUT_BUTTON_LABEL)
                checkout_btn.click()
                expect(page.locator("#odeslat-chyba")).to_be_visible()
                expect(page.locator("#odeslat-chyba")).to_contain_text("Vyplňte prosím svůj e-mail")
                expect(page.locator("#potvrzeno")).to_be_hidden()

                email_input.fill(FORBIDDEN_DEFAULT_EMAILS[0])
                checkout_btn.click()
                expect(page.locator("#odeslat-chyba")).to_be_visible()
                expect(page.locator("#odeslat-chyba")).to_contain_text("vlastní e-mail kupujícího")
                expect(page.locator("#potvrzeno")).to_be_hidden()

                # 3. Zadání vlastního jména a e-mailu kupujícího a dokončení objednávky.
                page.locator("#zakaznik-jmeno").fill(buyer_name)
                email_input.fill(buyer_email)
                checkout_btn.click()

            expect(page.get_by_role("heading", name=ORDER_CONFIRMED_HEADING)).to_be_visible()
            expect(page.locator("#potvrzeno")).to_be_visible()
            expect(page.locator("#kosik")).to_be_hidden()

            receipt_text = page.locator("#doklad").inner_text().strip()
            order_display_id = parse_receipt_order_id(receipt_text, target_course["price_czk"])

            # 4. Opakované načtení stránky musí zachovat stejné potvrzení bez duplicitní objednávky.
            page.reload(wait_until="domcontentloaded")
            expect(page.locator("#potvrzeno")).to_be_visible()
            reloaded_receipt = page.locator("#doklad").inner_text().strip()
            reloaded_order_id = parse_receipt_order_id(reloaded_receipt, target_course["price_czk"])
            if reloaded_order_id != order_display_id:
                raise ValueError(
                    f"Opakované potvrzení změnilo číslo objednávky: {order_display_id} -> {reloaded_order_id}"
                )

            enrolment_verified = False
            if enrolment_json is not None:
                enrolment_data = json.loads(enrolment_json.read_text(encoding="utf-8"))
                rows = enrolment_data.get("enrolments", enrolment_data) if isinstance(enrolment_data, dict) else enrolment_data
                verify_participant_enrolment(
                    rows,
                    buyer_email=buyer_email,
                    course_sku=target_course["sku"],
                    expected_price_czk=target_course["price_czk"],
                    order_display_id=order_display_id,
                )
                enrolment_verified = True

            return {
                "ok": True,
                "courses_verified": [c["sku"] for c in courses],
                "target_sku": target_course["sku"],
                "price_czk": target_course["price_czk"],
                "buyer_email": buyer_email,
                "cart_id": cart_id,
                "order_display_id": order_display_id,
                "receipt": receipt_text,
                "enrolment_verified": enrolment_verified,
            }
        finally:
            browser.close()


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Prohlížečový E2E test 4kurzového e-shopu Akademie Polarita (N34 / N09)."
    )
    parser.add_argument("host", nargs="?", help="Testovací VPN hostitel (*.ts.net); volitelný při --shop-url.")
    parser.add_argument("state_file", help="Soubor pro uložení ID košíku mezi pokusy.")
    parser.add_argument("--shop-url", default=None, help="Přímá URL obchodu (např. izolovaná Medusa).")
    parser.add_argument("--course", default=DEFAULT_TARGET_COURSE_SKU, help="SKU kurzu pro testovací nákup.")
    parser.add_argument("--buyer-email", default=DEFAULT_TEST_BUYER_EMAIL, help="Vlastní e-mail kupujícího (N09).")
    parser.add_argument("--buyer-name", default=DEFAULT_TEST_BUYER_NAME, help="Jméno kupujícího.")
    parser.add_argument("--data-file", default=None, help="Cesta k akademie-kurzy-data.json.")
    parser.add_argument("--enrolment-json", default=None, help="Volitelný JSON zápisů účastníků k ověření.")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)
    password: str | None = None
    if args.shop_url is None:
        if not args.host:
            parser.error("Zadejte buď testovacího hostitele, nebo --shop-url.")
        password = sys.stdin.readline().rstrip("\r\n")
        if not password:
            sys.exit("Chybí heslo testovacího správce.")

    try:
        result = run_browser_e2e(
            host=args.host,
            state_file=Path(args.state_file),
            password=password,
            shop_url=args.shop_url,
            target_sku=args.course,
            buyer_email=args.buyer_email,
            buyer_name=args.buyer_name,
            data_file=args.data_file,
            enrolment_json=Path(args.enrolment_json) if args.enrolment_json else None,
        )
    except Exception as exc:
        sys.exit(str(exc))

    print(
        f"Chromium ověřil 4 kurzy Akademie Polarita ({', '.join(result['courses_verified'])}) "
        f"a potvrdil objednávku kurzu {result['target_sku']} ({result['price_czk']} Kč) "
        f"na e-mail {result['buyer_email']}. {result['receipt']}"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
