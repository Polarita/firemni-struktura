"""Globální Cmd+K vyhledávání a obchodní KPI nad db_erp_lhutnik (M-02)."""
from __future__ import annotations

import re
import time
from datetime import date

from zaznamy import Problem, identifier, query

OFFICE_RE = re.compile(r"^(1[1-8])$")
CODE_RE = re.compile(r"^[A-Z0-9][A-Z0-9_-]{1,47}$")


def _parse_offices(raw: str | None) -> list[str]:
    if not raw:
        return []
    out = []
    for part in str(raw).split(","):
        p = part.strip()
        if OFFICE_RE.fullmatch(p) and p not in out:
            out.append(p)
    return out


def obnovit_index(data) -> dict:
    t0 = time.perf_counter()
    pocet = query(data, "SELECT polarita_test_spisy.obnov_vyhledavani();")
    return {"zaznamu": int(pocet or 0), "ms": round((time.perf_counter() - t0) * 1000.0, 2)}


def synchronizovat_vault(data, items: list[dict]) -> dict:
    if not isinstance(items, list) or len(items) > 500:
        raise Problem(400, "Očekáván seznam maximálně 500 stránek Vaultu.")
    count = 0
    for item in items:
        if not isinstance(item, dict):
            continue
        cesta = str(item.get("cesta", "")).strip()
        if not cesta or len(cesta) > 240 or ".." in cesta:
            continue
        titulek = str(item.get("titulek", "")).strip()[:200]
        obsah = str(item.get("obsah", "")).strip()[:4000]
        query(
            data,
            "SELECT polarita_test_spisy.uloz_vault_index(:'cesta', :'titulek', :'obsah');",
            cesta=cesta,
            titulek=titulek,
            obsah=obsah,
        )
        count += 1
    return {"synchronizovano": count}


def hledat(data, dotaz: str, *, offices_raw: str = "", is_exec: bool = False, limit: int = 20) -> dict:
    t0 = time.perf_counter()
    q = (dotaz or "").strip()
    if not q or len(q) > 120 or "\x00" in q:
        return {"dotaz": q, "vysledky": [], "celkem": 0, "query_ms": 0.0, "engine": "pg18-unaccent-trgm-gin"}
    offices = _parse_offices(offices_raw)
    arr_literal = "{" + ",".join(offices) + "}"
    lim = max(1, min(int(limit), 50))
    rows = query(
        data,
        "SELECT polarita_test_spisy.hledat_globalne(:'q', :'offs'::text[], :'exec'::boolean, :'lim'::integer);",
        q=q,
        offs=arr_literal,
        exec="true" if is_exec else "false",
        lim=str(lim),
    ) or []
    return {
        "dotaz": q,
        "vysledky": rows,
        "celkem": len(rows),
        "query_ms": round((time.perf_counter() - t0) * 1000.0, 2),
        "engine": "pg18-unaccent-trgm-gin",
    }


def obchodni_kpi(data, *, offices_raw: str = "", is_exec: bool = False) -> dict:
    offices = _parse_offices(offices_raw)
    can_finance = is_exec or "11" in offices or "16" in offices
    can_ops = can_finance or "14" in offices
    if not can_ops:
        raise Problem(403, "Přístup k obchodním KPI je omezen na vedení (11), finance (16) a zakázky (14).")
    t0 = time.perf_counter()
    row = query(data, "SELECT to_jsonb(k) FROM polarita_test_spisy.obchodni_kpi k;") or {}
    result = {
        "revize_do_30_dnu": row.get("revize_do_30_dnu", 0),
        "revize_po_lhute": row.get("revize_po_lhute", 0),
        "klienti_pocet": row.get("klienti_pocet", 0),
        "objekty_pocet": row.get("objekty_pocet", 0),
        "spisy_celkem": row.get("spisy_celkem", 0),
        "rozsah_opravneni": "plny" if can_finance else "provozni",
        "query_ms": round((time.perf_counter() - t0) * 1000.0, 2),
    }
    if can_finance:
        result.update(
            {
                "aktivni_mrr_czk": row.get("aktivni_mrr_czk", 0),
                "aktivni_mrr_pocet": row.get("aktivni_mrr_pocet", 0),
                "po_splatnosti_pocet": row.get("po_splatnosti_pocet", 0),
                "po_splatnosti_czk": row.get("po_splatnosti_czk", 0),
            }
        )
    return result


def vytvor_pausal_mrr(data, body: dict) -> dict:
    if not isinstance(body, dict):
        raise Problem(400, "Očekáván objekt JSON.")
    kid = identifier(body.get("klient_id"))
    oid = identifier(body["objekt_id"]) if body.get("objekt_id") else ""
    kod = str(body.get("kod_smlouvy", "")).strip().upper()
    if not CODE_RE.fullmatch(kod):
        raise Problem(400, "Neplatný kód smlouvy.")
    nazev = str(body.get("nazev", "")).strip()
    if not (2 <= len(nazev) <= 200):
        raise Problem(400, "Název paušálu musí mít 2–200 znaků.")
    castka = body.get("mesicni_castka_czk")
    if type(castka) is not int or not (1 <= castka <= 10_000_000):
        raise Problem(400, "Měsíční částka musí být celé kladné číslo v Kč.")
    aktivni = bool(body.get("aktivni", True))
    res = query(
        data,
        """
        SELECT polarita_test_spisy.zaloz_pausal_mrr(
            :'kid'::uuid, nullif(:'oid', '')::uuid, :'kod', :'nazev', :'castka'::integer, :'akt'::boolean
        );
        """,
        kid=kid,
        oid=oid,
        kod=kod,
        nazev=nazev,
        castka=str(castka),
        akt="true" if aktivni else "false",
    )
    obnovit_index(data)
    return res


def vytvor_fakturu(data, body: dict) -> dict:
    if not isinstance(body, dict):
        raise Problem(400, "Očekáván objekt JSON.")
    cislo = str(body.get("cislo", "")).strip().upper()
    if not CODE_RE.fullmatch(cislo):
        raise Problem(400, "Neplatné číslo faktury.")
    case_id = str(body.get("case_id", "")).strip()
    kid = identifier(body["klient_id"]) if body.get("klient_id") else ""
    popis = str(body.get("popis", "")).strip()[:240]
    castka = body.get("castka_czk")
    if type(castka) is not int or not (0 <= castka <= 100_000_000):
        raise Problem(400, "Částka faktury musí být celé číslo v Kč.")
    try:
        splatnost = date.fromisoformat(str(body.get("datum_splatnosti", "")).strip()).isoformat()
    except ValueError:
        raise Problem(400, "Neplatné datum splatnosti (YYYY-MM-DD).") from None
    uhrazeno = bool(body.get("uhrazeno", False))
    res = query(
        data,
        """
        SELECT polarita_test_spisy.zaloz_obchodni_fakturu(
            :'cislo', :'kod', nullif(:'kid', '')::uuid, :'popis', :'castka'::integer, :'spl'::date, :'uhr'::boolean
        );
        """,
        cislo=cislo,
        kod=case_id,
        kid=kid,
        popis=popis,
        castka=str(castka),
        spl=splatnost,
        uhr="true" if uhrazeno else "false",
    )
    obnovit_index(data)
    return res
