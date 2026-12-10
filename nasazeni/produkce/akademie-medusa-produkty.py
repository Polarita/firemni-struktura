#!/usr/bin/env python3
"""Idempotentní založení a publikace 4 kurzů Elektro Akademie v MedusaJS v2 (krok A-03).

Čistý Python 3 (pouze standardní knihovna):
- načte definici 4 kurzů ze souboru ``akademie-kurzy-data.json``,
- dešifruje tajemství pro podpis Medusa Admin HS256 JWT z ``systemd-creds``
  (nebo z ``--medusa-jwt-file`` / proměnné prostředí ``MEDUSA_JWT_SECRET``),
- najde nebo vytvoří produktovou kolekci ``Elektro Akademie Polarita``
  (handle ``elektro-akademie``) přes ``/admin/collections``,
- najde výchozí aktivní Sales Channel přes ``/admin/sales-channels``,
- pro každý kurz idempotentně založí nebo aktualizuje produkt na ``status: "published"``
  bez duplikace (cena v celých CZK dle MedusaJS v2, ``manage_inventory: false``,
  SKU = kód kurzu, bez jakýchkoli registračních klíčů v metadatech — zápis probíhá přes enrol_manual).
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import hmac
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time
from typing import Any
import urllib.error
import urllib.parse
import urllib.request

DEFAULT_DATA_FILE = Path("/srv/polarita/infra/produkce/akademie-kurzy-data.json")
DEFAULT_MEDUSA_ADMIN_URL = "http://10.239.31.1:18450/admin"
DEFAULT_JWT_CRED_FILE = Path("/etc/polarita/iam-proxy/medusa-jwt.cred")
DEFAULT_JWT_CRED_NAME = "medusa-jwt"
DEFAULT_ACTOR_ID = os.environ.get("MEDUSA_ACTOR_ID", "user_01M899W942E8ZJSHE1JHSS6KT3")
DEFAULT_AUTH_ID = os.environ.get("MEDUSA_AUTH_ID", "authid_01M899WA2CW0H55MPCQFX4TN9D")

COLLECTION_TITLE = "Elektro Akademie Polarita"
COLLECTION_HANDLE = "elektro-akademie"
ENROL_KEY_HINT = "Vydáno po uhrazení objednávky"

EXPECTED_HANDLES: dict[str, str] = {
    "AKAD-POUCENA": "kurz-akad-poucena",
    "AKAD-E2A-ELEKTRO": "kurz-akad-e2a-elektro",
    "AKAD-E2A-VEDOUCI": "kurz-akad-e2a-vedouci",
    "AKAD-TRENAZER-RT": "kurz-akad-trenazer-rt",
}


class MedusaSyncError(RuntimeError):
    """Chyba konfigurace nebo komunikace s MedusaJS Admin API."""


def course_handle(shortname: str) -> str:
    """Vrátí kanonický Medusa handle pro kód kurzu Akademie."""
    if shortname in EXPECTED_HANDLES:
        return EXPECTED_HANDLES[shortname]
    slug = re.sub(r"[^a-z0-9]+", "-", shortname.lower()).strip("-")
    if not slug:
        raise MedusaSyncError(f"Neplatný kód kurzu pro tvorbu handle: {shortname!r}")
    return f"kurz-{slug}"


def load_courses(data_file: Path) -> list[dict[str, Any]]:
    """Načte a deterministicky ověří kurzy ze souboru akademie-kurzy-data.json."""
    if not data_file.is_file():
        raise MedusaSyncError(f"Chybí datový soubor kurzů: {data_file}")
    try:
        raw = json.loads(data_file.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise MedusaSyncError(f"Nelze načíst JSON {data_file}: {exc}") from exc

    raw_courses = raw.get("courses") if isinstance(raw, dict) else None
    if not isinstance(raw_courses, list) or not raw_courses:
        raise MedusaSyncError(f"Soubor {data_file} neobsahuje neprázdné pole 'courses'.")

    courses: list[dict[str, Any]] = []
    seen_shortnames: set[str] = set()
    for idx, item in enumerate(raw_courses):
        if not isinstance(item, dict):
            raise MedusaSyncError(f"Položka courses[{idx}] není objekt.")
        shortname = str(item.get("shortname") or item.get("code") or "").strip()
        fullname = str(item.get("fullname") or item.get("name") or "").strip()
        summary = str(item.get("summary") or fullname).strip()
        qualification_type = str(item.get("qualification_type") or "").strip()
        price_raw = item.get("price_czk")

        if not shortname or not fullname or not qualification_type:
            raise MedusaSyncError(f"Kurz courses[{idx}] postrádá kód, název nebo qualification_type.")
        if shortname in seen_shortnames:
            raise MedusaSyncError(f"Duplicitní kód kurzu v podkladech: {shortname}")
        seen_shortnames.add(shortname)

        if isinstance(price_raw, bool) or not isinstance(price_raw, (int, float)) or int(price_raw) <= 0:
            raise MedusaSyncError(f"Kurz {shortname} má neplatnou cenu price_czk: {price_raw!r}")

        requires_in_person_exam = bool(item.get("requires_in_person_exam", bool(item.get("offline_quiz"))))

        courses.append(
            {
                "shortname": shortname,
                "fullname": fullname,
                "summary": summary,
                "qualification_type": qualification_type,
                "requires_in_person_exam": requires_in_person_exam,
                "price_czk": int(price_raw),
                "handle": course_handle(shortname),
            }
        )
    return courses


def _decrypt_systemd_cred(cred_path: Path, cred_name: str) -> str:
    """Dešifruje tajemství uložené přes systemd-creds bez zápisu na disk."""
    try:
        proc = subprocess.run(
            ["systemd-creds", "decrypt", f"--name={cred_name}", str(cred_path), "-"],
            capture_output=True,
            check=False,
            timeout=15,
        )
    except FileNotFoundError as exc:
        raise MedusaSyncError("Nástroj 'systemd-creds' není v systému dostupný.") from exc
    except subprocess.SubprocessError as exc:
        raise MedusaSyncError(f"Selhalo volání systemd-creds pro {cred_path}: {exc}") from exc

    if proc.returncode != 0:
        err = proc.stderr.decode("utf-8", errors="replace").strip()
        raise MedusaSyncError(f"systemd-creds decrypt selhal ({proc.returncode}): {err}")
    secret = proc.stdout.decode("utf-8", errors="strict").strip()
    if not secret:
        raise MedusaSyncError(f"Dešifrované tajemství {cred_path} je prázdné.")
    return secret


def load_jwt_secret(medusa_jwt_file: Path | None) -> str:
    """Načte tajemství pro podpis Medusa Admin JWT."""
    if medusa_jwt_file is not None:
        if not medusa_jwt_file.is_file():
            raise MedusaSyncError(f"Soubor s tajemstvím JWT neexistuje: {medusa_jwt_file}")
        if medusa_jwt_file.suffix == ".cred":
            return _decrypt_systemd_cred(medusa_jwt_file, DEFAULT_JWT_CRED_NAME)
        raw_bytes = medusa_jwt_file.read_bytes()
        try:
            text = raw_bytes.decode("utf-8").strip()
        except UnicodeDecodeError:
            return _decrypt_systemd_cred(medusa_jwt_file, DEFAULT_JWT_CRED_NAME)
        if not text:
            raise MedusaSyncError(f"Soubor s tajemstvím JWT je prázdný: {medusa_jwt_file}")
        return text

    env_secret = os.environ.get("MEDUSA_JWT_SECRET", "").strip()
    if env_secret:
        return env_secret

    if not DEFAULT_JWT_CRED_FILE.is_file():
        raise MedusaSyncError(
            f"Chybí {DEFAULT_JWT_CRED_FILE} (ani není nastavena proměnná MEDUSA_JWT_SECRET)."
        )
    return _decrypt_systemd_cred(DEFAULT_JWT_CRED_FILE, DEFAULT_JWT_CRED_NAME)


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def sign_hs256_jwt(payload: dict[str, Any], secret: str) -> str:
    """Podepíše krátkodobý HS256 JWT token pro MedusaJS Admin API."""
    header_b64 = _b64url(json.dumps({"alg": "HS256", "typ": "JWT"}, separators=(",", ":")).encode("utf-8"))
    payload_b64 = _b64url(json.dumps(payload, separators=(",", ":")).encode("utf-8"))
    signing_input = f"{header_b64}.{payload_b64}".encode("ascii")
    sig = hmac.new(secret.encode("utf-8"), signing_input, hashlib.sha256).digest()
    return f"{header_b64}.{payload_b64}.{_b64url(sig)}"


def mint_admin_jwt(secret: str, ttl_seconds: int = 180) -> str:
    now = int(time.time())
    payload = {
        "actor_id": DEFAULT_ACTOR_ID,
        "actor_type": "user",
        "auth_identity_id": DEFAULT_AUTH_ID,
        "app_metadata": {"user_id": DEFAULT_ACTOR_ID},
        "user_metadata": {},
        "iat": now,
        "exp": now + ttl_seconds,
    }
    return sign_hs256_jwt(payload, secret)


class MedusaAdminClient:
    """Lehký stdlib klient pro MedusaJS v2 Admin API."""

    def __init__(self, admin_url: str, jwt_secret: str, timeout: int = 20) -> None:
        base = admin_url.rstrip("/")
        if not base.endswith("/admin"):
            base = f"{base}/admin"
        self.base_url = base
        self.jwt_secret = jwt_secret
        self.timeout = timeout

    def request(
        self,
        method: str,
        path: str,
        body: dict[str, Any] | None = None,
        query: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        clean_path = path.lstrip("/")
        url = f"{self.base_url}/{clean_path}"
        if query:
            url = f"{url}?{urllib.parse.urlencode(query, doseq=True)}"

        headers = {
            "Authorization": f"Bearer {mint_admin_jwt(self.jwt_secret)}",
            "Accept": "application/json",
            "X-Forwarded-Proto": "https",
        }
        raw_body: bytes | None = None
        if body is not None:
            raw_body = json.dumps(body, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json"

        req = urllib.request.Request(url, data=raw_body, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                text = resp.read().decode("utf-8", errors="replace")
                return json.loads(text) if text.strip() else {}
        except urllib.error.HTTPError as exc:
            err_body = exc.read().decode("utf-8", errors="replace").strip()
            raise MedusaSyncError(f"HTTP {exc.code} {method} /{clean_path}: {err_body}") from exc
        except urllib.error.URLError as exc:
            raise MedusaSyncError(f"Chyba spojení {method} {url}: {exc.reason}") from exc

    def paginate(self, path: str, key: str, **query: Any) -> list[dict[str, Any]]:
        results: list[dict[str, Any]] = []
        offset = 0
        while True:
            page = self.request("GET", path, query={"limit": 100, "offset": offset, **query})
            rows = page.get(key) or []
            if not isinstance(rows, list):
                raise MedusaSyncError(f"Neočekávaný formát odpovědi z /{path}: chybí seznam '{key}'.")
            results.extend(rows)
            offset += len(rows)
            total = page.get("count")
            if not rows or (isinstance(total, int) and offset >= total):
                break
        return results


def ensure_collection(client: MedusaAdminClient, dry_run: bool) -> dict[str, Any]:
    """Najde nebo vytvoří kolekci Elektro Akademie Polarita (handle elektro-akademie)."""
    collections = client.paginate("collections", "collections", handle=COLLECTION_HANDLE)
    matches = [c for c in collections if c.get("handle") == COLLECTION_HANDLE]
    if len(matches) > 1:
        raise MedusaSyncError(f"V MedusaJS existuje více kolekcí s handle '{COLLECTION_HANDLE}'.")
    if matches:
        col = matches[0]
        return {
            "id": col["id"],
            "title": col.get("title", COLLECTION_TITLE),
            "handle": col.get("handle", COLLECTION_HANDLE),
            "action": "existing",
        }
    if dry_run:
        return {
            "id": None,
            "title": COLLECTION_TITLE,
            "handle": COLLECTION_HANDLE,
            "action": "would_create",
        }
    created = client.request(
        "POST",
        "collections",
        body={"title": COLLECTION_TITLE, "handle": COLLECTION_HANDLE},
    )
    col = created.get("collection") or created
    if not isinstance(col, dict) or not col.get("id"):
        raise MedusaSyncError(f"MedusaJS nevrátila ID nové kolekce: {created}")
    return {
        "id": col["id"],
        "title": col.get("title", COLLECTION_TITLE),
        "handle": col.get("handle", COLLECTION_HANDLE),
        "action": "created",
    }


def find_default_sales_channel(client: MedusaAdminClient) -> dict[str, Any]:
    """Najde výchozí aktivní Sales Channel v MedusaJS."""
    channels = client.paginate("sales-channels", "sales_channels")
    if not channels:
        raise MedusaSyncError("V MedusaJS neexistuje žádný Sales Channel (/admin/sales-channels).")

    default_id: str | None = None
    try:
        stores = client.request("GET", "stores").get("stores") or []
        if stores and isinstance(stores[0], dict):
            default_id = stores[0].get("default_sales_channel_id")
    except MedusaSyncError:
        default_id = None

    by_id = {c["id"]: c for c in channels if c.get("id")}
    if default_id and default_id in by_id and not by_id[default_id].get("is_disabled"):
        ch = by_id[default_id]
        return {"id": ch["id"], "name": ch.get("name", "")}

    active = [c for c in channels if not c.get("is_disabled")]
    pool = active or channels
    for ch in pool:
        if "default" in str(ch.get("name", "")).lower():
            return {"id": ch["id"], "name": ch.get("name", "")}
    ch = pool[0]
    return {"id": ch["id"], "name": ch.get("name", "")}


def build_product_create_payload(
    course: dict[str, Any],
    collection_id: str | None,
    sales_channel_id: str | None,
) -> dict[str, Any]:
    """Sestaví payload pro založení produktu kurzu v MedusaJS v2 (ceny v celých CZK)."""
    payload: dict[str, Any] = {
        "title": course["fullname"],
        "handle": course["handle"],
        "description": course["summary"],
        "status": "published",
        "is_giftcard": False,
        "discountable": True,
        "options": [{"title": "Typ", "values": ["Online kurz"]}],
        "variants": [
            {
                "title": course["fullname"],
                "sku": course["shortname"],
                "manage_inventory": False,
                "options": {"Typ": "Online kurz"},
                "prices": [
                    {
                        "currency_code": "czk",
                        "amount": course["price_czk"],
                    }
                ],
            }
        ],
        "metadata": {
            "course_shortname": course["shortname"],
            "qualification_type": course["qualification_type"],
            "requires_in_person_exam": bool(course.get("requires_in_person_exam", False)),
            "enrol_key_hint": ENROL_KEY_HINT,
        },
    }
    if collection_id:
        payload["collection_id"] = collection_id
    if sales_channel_id:
        payload["sales_channels"] = [{"id": sales_channel_id}]
    return payload


def _normalize_price_amount(raw: Any) -> int | float | None:
    """Normalizuje číselnou částku ceny z MedusaJS (int/float/numeric str) pro přesné porovnání."""
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, int):
        return raw
    if isinstance(raw, float):
        return int(raw) if raw.is_integer() else raw
    if isinstance(raw, str):
        text = raw.strip()
        if not text:
            return None
        try:
            num = float(text)
        except ValueError:
            return None
        return int(num) if num.is_integer() else num
    return None


def _select_course_variant(existing: dict[str, Any], sku: str) -> dict[str, Any] | None:
    """Vybere primární variantu kurzu (přednostně dle SKU, jinak první variantu)."""
    variants = [v for v in (existing.get("variants") or []) if isinstance(v, dict)]
    if not variants:
        return None
    for variant in variants:
        if variant.get("sku") == sku:
            return variant
    return variants[0]


def _is_unconditional_price(price: dict[str, Any]) -> bool:
    """Vrátí True pouze pro nepodmíněnou základní cenu (bez rules/price_rules a bez min/max_quantity)."""
    rules = price.get("rules")
    if rules:
        return False
    price_rules = price.get("price_rules")
    if price_rules:
        return False
    if price.get("min_quantity") is not None or price.get("max_quantity") is not None:
        return False
    return True


def _extract_base_currency_price(
    prices: list[dict[str, Any]],
    currency_code: str = "czk",
) -> tuple[dict[str, Any] | None, int | float | None]:
    """Najde výhradně nepodmíněnou základní cenu varianty pro danou měnu (nikdy nevrací podmíněnou cenu)."""
    target_currency = currency_code.strip().lower()
    matching = [
        p
        for p in prices
        if isinstance(p, dict) and str(p.get("currency_code") or "").strip().lower() == target_currency
    ]
    if not matching:
        return None, None
    base_candidates = [p for p in matching if _is_unconditional_price(p)]
    if not base_candidates:
        return None, None
    chosen = base_candidates[0]
    return chosen, _normalize_price_amount(chosen.get("amount"))


def _build_updated_variant_prices(
    existing_prices: list[dict[str, Any]],
    desired_amount: int,
    currency_code: str = "czk",
) -> list[dict[str, Any]]:
    """Sestaví seznam cen varianty pro MedusaJS v2 se zachováním ostatních měn i podmíněných cen."""
    target_currency = currency_code.strip().lower()
    base_match, _ = _extract_base_currency_price(existing_prices, target_currency)
    updated: list[dict[str, Any]] = []
    replaced = False

    for price in existing_prices:
        if not isinstance(price, dict):
            continue
        if base_match is not None and price is base_match:
            entry: dict[str, Any] = {
                "currency_code": target_currency,
                "amount": int(desired_amount),
            }
            if price.get("id"):
                entry["id"] = price["id"]
            updated.append(entry)
            replaced = True
        else:
            p_currency = str(price.get("currency_code") or "").strip().lower()
            p_amount = _normalize_price_amount(price.get("amount"))
            if not p_currency or p_amount is None:
                continue
            preserved: dict[str, Any] = {
                "currency_code": p_currency,
                "amount": p_amount,
            }
            if price.get("id"):
                preserved["id"] = price["id"]
            if price.get("rules"):
                preserved["rules"] = price["rules"]
            if price.get("price_rules"):
                preserved["price_rules"] = price["price_rules"]
            if price.get("min_quantity") is not None:
                preserved["min_quantity"] = price["min_quantity"]
            if price.get("max_quantity") is not None:
                preserved["max_quantity"] = price["max_quantity"]
            updated.append(preserved)

    if not replaced:
        updated.append({"currency_code": target_currency, "amount": int(desired_amount)})

    return updated


def sync_course_product(
    client: MedusaAdminClient,
    course: dict[str, Any],
    collection_id: str | None,
    sales_channel_id: str,
    dry_run: bool,
) -> dict[str, Any]:
    """Idempotentně založí nebo aktualizuje jeden produkt kurzu včetně ceny varianty v MedusaJS."""
    handle = course["handle"]
    candidates = client.paginate("products", "products", handle=handle)
    matches = [p for p in candidates if p.get("handle") == handle]
    if len(matches) > 1:
        raise MedusaSyncError(f"V MedusaJS existuje více produktů s handle '{handle}'.")

    expected_metadata = {
        "course_shortname": course["shortname"],
        "qualification_type": course["qualification_type"],
        "requires_in_person_exam": bool(course.get("requires_in_person_exam", False)),
        "enrol_key_hint": ENROL_KEY_HINT,
    }

    if not matches:
        create_body = build_product_create_payload(course, collection_id, sales_channel_id)
        if dry_run:
            return {
                "shortname": course["shortname"],
                "handle": handle,
                "sku": course["shortname"],
                "price_czk": course["price_czk"],
                "qualification_type": course["qualification_type"],
                "status": "published",
                "product_id": None,
                "action": "would_create",
            }
        res = client.request("POST", "products", body=create_body)
        prod = res.get("product") or res
        return {
            "shortname": course["shortname"],
            "handle": handle,
            "sku": course["shortname"],
            "price_czk": course["price_czk"],
            "qualification_type": course["qualification_type"],
            "status": prod.get("status", "published"),
            "product_id": prod.get("id"),
            "action": "created",
        }

    existing_summary = matches[0]
    product_id = existing_summary["id"]
    detail = client.request(
        "GET",
        f"products/{product_id}",
        query={
            "fields": (
                "id,title,handle,description,status,collection_id,metadata,"
                "sales_channels.id,variants.id,variants.sku,variants.title,"
                "variants.manage_inventory,*variants.prices"
            )
        },
    )
    existing = detail.get("product") or existing_summary

    update_body: dict[str, Any] = {}
    if existing.get("title") != course["fullname"]:
        update_body["title"] = course["fullname"]
    if (existing.get("description") or "") != course["summary"]:
        update_body["description"] = course["summary"]
    if existing.get("status") != "published":
        update_body["status"] = "published"
    if collection_id and existing.get("collection_id") != collection_id:
        update_body["collection_id"] = collection_id

    existing_sc_ids = [sc["id"] for sc in (existing.get("sales_channels") or []) if isinstance(sc, dict) and sc.get("id")]
    if sales_channel_id not in existing_sc_ids:
        update_body["sales_channels"] = [{"id": sc_id} for sc_id in existing_sc_ids] + [{"id": sales_channel_id}]

    current_meta = dict(existing.get("metadata") or {})
    if any(current_meta.get(k) != v for k, v in expected_metadata.items()):
        update_body["metadata"] = {**current_meta, **expected_metadata}

    variant = _select_course_variant(existing, course["shortname"])
    variant_id: str | None = variant.get("id") if isinstance(variant, dict) else None
    variant_create_body: dict[str, Any] | None = None
    variant_update_body: dict[str, Any] = {}
    price_changed = False
    current_price_czk: int | float | None = None
    price_diff: dict[str, Any] | None = None
    changes: list[str] = list(update_body.keys())

    if variant is None or not variant_id:
        price_changed = True
        variant_create_body = {
            "title": course["fullname"],
            "sku": course["shortname"],
            "manage_inventory": False,
            "options": {"Typ": "Online kurz"},
            "prices": [{"currency_code": "czk", "amount": course["price_czk"]}],
        }
        price_diff = {
            "currency_code": "czk",
            "old_amount": None,
            "new_amount": course["price_czk"],
            "variant_id": None,
        }
        changes.extend(["variant_create", "variant_price_czk"])
    else:
        raw_prices = variant.get("prices")
        if raw_prices is None:
            v_detail = client.request(
                "GET",
                f"products/{product_id}/variants/{variant_id}",
                query={"fields": "id,sku,title,manage_inventory,*prices"},
            )
            v_obj = v_detail.get("variant") or v_detail
            if isinstance(v_obj, dict):
                variant = {**variant, **v_obj}
            raw_prices = variant.get("prices")
        existing_prices = raw_prices if isinstance(raw_prices, list) else []
        _, current_price_czk = _extract_base_currency_price(existing_prices, "czk")
        if current_price_czk != course["price_czk"]:
            price_changed = True
            variant_update_body["prices"] = _build_updated_variant_prices(
                existing_prices,
                course["price_czk"],
                "czk",
            )
            price_diff = {
                "currency_code": "czk",
                "old_amount": current_price_czk,
                "new_amount": course["price_czk"],
                "variant_id": variant_id,
            }
            changes.append("variant_price_czk")
        if variant.get("title") != course["fullname"]:
            variant_update_body["title"] = course["fullname"]
            changes.append("variant_title")
        if variant.get("sku") != course["shortname"]:
            variant_update_body["sku"] = course["shortname"]
            changes.append("variant_sku")
        if variant.get("manage_inventory") is True:
            variant_update_body["manage_inventory"] = False
            changes.append("variant_manage_inventory")

    sorted_changes = sorted(set(changes))

    if not sorted_changes:
        return {
            "shortname": course["shortname"],
            "handle": handle,
            "sku": course["shortname"],
            "price_czk": course["price_czk"],
            "qualification_type": course["qualification_type"],
            "status": existing.get("status", "published"),
            "product_id": product_id,
            "variant_id": variant_id,
            "action": "unchanged",
        }

    if dry_run:
        result: dict[str, Any] = {
            "shortname": course["shortname"],
            "handle": handle,
            "sku": course["shortname"],
            "price_czk": course["price_czk"],
            "qualification_type": course["qualification_type"],
            "status": "published",
            "product_id": product_id,
            "variant_id": variant_id,
            "action": "would_update",
            "changes": sorted_changes,
        }
        if price_changed and price_diff is not None:
            result["old_price_czk"] = current_price_czk
            result["price_diff"] = price_diff
        return result

    updated = existing
    if update_body:
        res = client.request("POST", f"products/{product_id}", body=update_body)
        updated = res.get("product") or res

    if variant_create_body is not None:
        v_res = client.request("POST", f"products/{product_id}/variants", body=variant_create_body)
        created_v = v_res.get("variant") or v_res
        if isinstance(created_v, dict) and created_v.get("id"):
            variant_id = created_v["id"]
            if price_diff is not None:
                price_diff["variant_id"] = variant_id
    elif variant_update_body and variant_id:
        client.request("POST", f"products/{product_id}/variants/{variant_id}", body=variant_update_body)

    result = {
        "shortname": course["shortname"],
        "handle": handle,
        "sku": course["shortname"],
        "price_czk": course["price_czk"],
        "qualification_type": course["qualification_type"],
        "status": updated.get("status", "published"),
        "product_id": product_id,
        "variant_id": variant_id,
        "action": "updated",
        "changes": sorted_changes,
    }
    if price_changed and price_diff is not None:
        result["old_price_czk"] = current_price_czk
        result["price_diff"] = price_diff
    return result


def offline_dry_run_plan(courses: list[dict[str, Any]], reason: str) -> dict[str, Any]:
    """Vytvoří plán nasazení bez připojení k MedusaJS při offline --dry-run."""
    return {
        "ok": True,
        "dry_run": True,
        "medusa_reachable": False,
        "note": reason,
        "collection": {
            "id": None,
            "title": COLLECTION_TITLE,
            "handle": COLLECTION_HANDLE,
            "action": "would_create",
        },
        "sales_channel": None,
        "products": [
            {
                "shortname": c["shortname"],
                "handle": c["handle"],
                "sku": c["shortname"],
                "price_czk": c["price_czk"],
                "qualification_type": c["qualification_type"],
                "status": "published",
                "product_id": None,
                "action": "would_create",
            }
            for c in courses
        ],
    }


def run_sync(args: argparse.Namespace) -> dict[str, Any]:
    """Provede synchronizaci nebo dry-run plánování nad MedusaJS Admin API."""
    courses = load_courses(Path(args.data_file))
    jwt_file = Path(args.medusa_jwt_file) if args.medusa_jwt_file else None

    try:
        secret = load_jwt_secret(jwt_file)
    except MedusaSyncError as exc:
        if args.dry_run and jwt_file is None:
            return offline_dry_run_plan(courses, f"Offline dry-run: {exc}")
        raise

    client = MedusaAdminClient(args.medusa_url, secret)
    try:
        collection = ensure_collection(client, dry_run=args.dry_run)
        sales_channel = find_default_sales_channel(client)
        products = [
            sync_course_product(
                client=client,
                course=course,
                collection_id=collection["id"],
                sales_channel_id=sales_channel["id"],
                dry_run=args.dry_run,
            )
            for course in courses
        ]
    except MedusaSyncError as exc:
        if args.dry_run and jwt_file is None and not os.environ.get("MEDUSA_JWT_SECRET", "").strip():
            return offline_dry_run_plan(courses, f"Offline dry-run: {exc}")
        raise

    return {
        "ok": True,
        "dry_run": bool(args.dry_run),
        "medusa_reachable": True,
        "collection": collection,
        "sales_channel": sales_channel,
        "products": products,
    }


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Idempotentní registrace a publikace kurzů Elektro Akademie v MedusaJS v2."
    )
    parser.add_argument(
        "--data-file",
        default=str(DEFAULT_DATA_FILE),
        help=f"Cesta k JSON podkladům kurzů (výchozí: {DEFAULT_DATA_FILE}).",
    )
    parser.add_argument(
        "--medusa-url",
        default=os.environ.get("MEDUSA_ADMIN_URL", DEFAULT_MEDUSA_ADMIN_URL),
        help=f"Základní URL Medusa Admin API (výchozí: {DEFAULT_MEDUSA_ADMIN_URL}).",
    )
    parser.add_argument(
        "--medusa-jwt-file",
        default=None,
        help="Cesta k souboru s tajemstvím JWT (.cred pro systemd-creds nebo prostý text pro testy).",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Vypíše plán změn jako JSON bez jakéhokoli zápisu do MedusaJS.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        summary = run_sync(args)
    except MedusaSyncError as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 1
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
