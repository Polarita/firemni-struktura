"""Hierarchie Klient / SVJ -> Objekt -> Zařízení -> Spis a 360° Stream (M-01)."""
from __future__ import annotations

import json
import re
import time
from datetime import date

from zaznamy import Problem, identifier, query

KLIENT_TYPY = ("svj", "firma", "osvc", "fo", "obec")
ZARIZENI_KATEGORIE = ("instalace", "rozvadec", "hromosvod", "spotrebice", "ev", "fve", "jine")
TYPY_ZAKAZKY = ("revize", "servis", "montaz", "rozvadec", "projekce", "havarie", "skoleni", "jine")
STAVY_SPISU = ("novy", "v_reseni", "ceka_klient", "ceka_decisions", "dokonceny", "archivovany")
ZDROJE_STREAMU = ("email", "hovor", "ukol", "dokument", "lhutnik", "decisions", "poznamka", "spis")

CODE_RE = re.compile(r"^[A-Z0-9][A-Z0-9_-]{0,47}$")
CASE_RE = re.compile(r"^POL-[0-9]{4}-[0-9]{5}$")
ICO_RE = re.compile(r"^[0-9]{8}$")
DIC_RE = re.compile(r"^[A-Z]{2}[0-9]{8,10}$")
PSC_RE = re.compile(r"^[0-9]{3} ?[0-9]{2}$")
SAFE_URL_RE = re.compile(r"^(?:/[A-Za-z0-9._~:/?#\[\]@!$&'()*+,;=%-]*|https://[A-Za-z0-9._~:/?#\[\]@!$&'()*+,;=%-]+)$")


def _text(value, field: str, max_len: int, required: bool = False) -> str:
    if value is None:
        if required:
            raise Problem(400, f"Chybí povinné pole {field}.")
        return ""
    if not isinstance(value, str) or "\x00" in value:
        raise Problem(400, f"Pole {field} musí být text.")
    cleaned = value.strip()
    if required and len(cleaned) < 1:
        raise Problem(400, f"Pole {field} nesmí být prázdné.")
    if len(cleaned) > max_len:
        raise Problem(400, f"Pole {field} překračuje délku {max_len} znaků.")
    return cleaned


def _over_ico(raw: str) -> str:
    ico = re.sub(r"\s+", "", raw or "")
    if not ico:
        return ""
    if not ICO_RE.fullmatch(ico):
        raise Problem(400, "IČO musí mít přesně 8 číslic.")
    weights = (8, 7, 6, 5, 4, 3, 2)
    rem = sum(int(d) * w for d, w in zip(ico[:7], weights)) % 11
    check = 1 if rem == 0 else (0 if rem == 1 else 11 - rem)
    if int(ico[7]) != check:
        raise Problem(400, "IČO neprošlo kontrolním součtem (modulo 11).")
    return ico


def _datum(value, field: str) -> str:
    if value in (None, ""):
        return ""
    if not isinstance(value, str):
        raise Problem(400, f"Pole {field} musí být datum YYYY-MM-DD.")
    try:
        return date.fromisoformat(value.strip()).isoformat()
    except ValueError:
        raise Problem(400, f"Neplatné datum v poli {field} (očekáváno YYYY-MM-DD).") from None


def _float_opt(value, field: str, lo: float, hi: float) -> str:
    if value in (None, ""):
        return ""
    try:
        num = float(value)
    except (TypeError, ValueError):
        raise Problem(400, f"Pole {field} musí být číslo.") from None
    if not (lo <= num <= hi):
        raise Problem(400, f"Pole {field} je mimo rozsah [{lo}, {hi}].")
    return repr(num)


def seznam_klientu(data) -> list[dict]:
    return query(
        data,
        """
        SELECT coalesce(jsonb_agg(r ORDER BY r.nazev), '[]'::jsonb) FROM (
            SELECT
                k.*,
                (SELECT count(*)::int FROM polarita_test_spisy.objekt o WHERE o.klient_id = k.id) AS pocet_objektu,
                (SELECT count(*)::int FROM polarita_test_spisy.spis_vazba v WHERE v.klient_id = k.id) AS pocet_spisu,
                coalesce((
                    SELECT jsonb_agg(
                        jsonb_build_object(
                            'id', o.id, 'kod', o.kod, 'nazev', o.nazev,
                            'ulice', o.ulice, 'mesto', o.mesto, 'psc', o.psc,
                            'gps_lat', o.gps_lat, 'gps_lon', o.gps_lon,
                            'zarizeni', coalesce((
                                SELECT jsonb_agg(
                                    jsonb_build_object(
                                        'id', z.id, 'kod', z.kod, 'nazev', z.nazev,
                                        'kategorie', z.kategorie, 'vyrobni_cislo', z.vyrobni_cislo,
                                        'dalsi_revize', z.dalsi_revize
                                    ) ORDER BY z.kod
                                ) FROM polarita_test_spisy.zarizeni z WHERE z.objekt_id = o.id
                            ), '[]'::jsonb)
                        ) ORDER BY o.kod
                    ) FROM polarita_test_spisy.objekt o WHERE o.klient_id = k.id
                ), '[]'::jsonb) AS objekty
            FROM polarita_test_spisy.klient k
        ) r;
        """,
    ) or []


def detail_klienta(data, klient_id: str) -> dict:
    kid = identifier(klient_id)
    row = query(
        data,
        """
        SELECT to_jsonb(r) FROM (
            SELECT
                k.*,
                coalesce((
                    SELECT jsonb_agg(
                        jsonb_build_object(
                            'id', o.id, 'kod', o.kod, 'nazev', o.nazev,
                            'ulice', o.ulice, 'mesto', o.mesto, 'psc', o.psc,
                            'gps_lat', o.gps_lat, 'gps_lon', o.gps_lon,
                            'poznamka', o.poznamka,
                            'zarizeni', coalesce((
                                SELECT jsonb_agg(to_jsonb(z) ORDER BY z.kod)
                                FROM polarita_test_spisy.zarizeni z WHERE z.objekt_id = o.id
                            ), '[]'::jsonb)
                        ) ORDER BY o.kod
                    ) FROM polarita_test_spisy.objekt o WHERE o.klient_id = k.id
                ), '[]'::jsonb) AS objekty,
                coalesce((
                    SELECT jsonb_agg(to_jsonb(p) ORDER BY p.zalozeno DESC)
                    FROM polarita_test_spisy.prehled_spisu p WHERE p.klient_id = k.id
                ), '[]'::jsonb) AS spisy
            FROM polarita_test_spisy.klient k
            WHERE k.id = :'kid'::uuid
        ) r;
        """,
        kid=kid,
    )
    if row is None:
        raise Problem(404, "Klient nebyl nalezen.")
    return row


def vytvor_klienta(data, body: dict) -> dict:
    if not isinstance(body, dict):
        raise Problem(400, "Očekáván objekt JSON.")
    typ = _text(body.get("typ", "svj"), "typ", 20, required=True).lower()
    if typ not in KLIENT_TYPY:
        raise Problem(400, f"Neplatný typ klienta ({', '.join(KLIENT_TYPY)}).")
    nazev = _text(body.get("nazev"), "nazev", 200, required=True)
    if len(nazev) < 2:
        raise Problem(400, "Název klienta musí mít alespoň 2 znaky.")
    ico = _over_ico(_text(body.get("ico"), "ico", 16))
    dic = _text(body.get("dic"), "dic", 16).upper()
    if dic and not DIC_RE.fullmatch(dic):
        raise Problem(400, "DIČ musí mít formát např. CZ14180324.")
    branch = body.get("branch_id", 101)
    if type(branch) is not int or not (101 <= branch <= 999):
        raise Problem(400, "Neplatné číslo pobočky (101–999).")
    return query(
        data,
        """
        SELECT polarita_test_spisy.zaloz_klienta(
            :'typ', :'nazev', :'ico', :'dic', :'sidlo',
            :'kj', :'ke', :'kt', :'branch'::integer, :'poz'
        );
        """,
        typ=typ,
        nazev=nazev,
        ico=ico,
        dic=dic,
        sidlo=_text(body.get("sidlo"), "sidlo", 300),
        kj=_text(body.get("kontakt_jmeno"), "kontakt_jmeno", 160),
        ke=_text(body.get("kontakt_email"), "kontakt_email", 160),
        kt=_text(body.get("kontakt_telefon"), "kontakt_telefon", 40),
        branch=str(branch),
        poz=_text(body.get("poznamka"), "poznamka", 1000),
    )


def vytvor_objekt(data, body: dict) -> dict:
    if not isinstance(body, dict):
        raise Problem(400, "Očekáván objekt JSON.")
    kid = identifier(body.get("klient_id"))
    kod = _text(body.get("kod"), "kod", 48, required=True).upper()
    if not CODE_RE.fullmatch(kod):
        raise Problem(400, "Kód objektu musí obsahovat jen A-Z, 0-9, _ nebo -.")
    nazev = _text(body.get("nazev"), "nazev", 200, required=True)
    if len(nazev) < 2:
        raise Problem(400, "Název objektu musí mít alespoň 2 znaky.")
    psc = _text(body.get("psc"), "psc", 8)
    if psc and not PSC_RE.fullmatch(psc):
        raise Problem(400, "PSČ musí mít formát např. 301 00 nebo 30100.")
    lat = _float_opt(body.get("gps_lat"), "gps_lat", -90.0, 90.0)
    lon = _float_opt(body.get("gps_lon"), "gps_lon", -180.0, 180.0)
    return query(
        data,
        """
        SELECT polarita_test_spisy.zaloz_objekt(
            :'kid'::uuid, :'kod', :'nazev', :'ulice', :'mesto', :'psc',
            nullif(:'lat', '')::double precision, nullif(:'lon', '')::double precision, :'poz'
        );
        """,
        kid=kid,
        kod=kod,
        nazev=nazev,
        ulice=_text(body.get("ulice"), "ulice", 200),
        mesto=_text(body.get("mesto"), "mesto", 120),
        psc=psc,
        lat=lat,
        lon=lon,
        poz=_text(body.get("poznamka"), "poznamka", 1000),
    )


def vytvor_zarizeni(data, body: dict) -> dict:
    if not isinstance(body, dict):
        raise Problem(400, "Očekáván objekt JSON.")
    oid = identifier(body.get("objekt_id"))
    kod = _text(body.get("kod"), "kod", 48, required=True).upper()
    if not CODE_RE.fullmatch(kod):
        raise Problem(400, "Kód zařízení musí obsahovat jen A-Z, 0-9, _ nebo -.")
    nazev = _text(body.get("nazev"), "nazev", 200, required=True)
    if len(nazev) < 2:
        raise Problem(400, "Název zařízení musí mít alespoň 2 znaky.")
    kategorie = _text(body.get("kategorie", "instalace"), "kategorie", 32, required=True).lower()
    if kategorie not in ZARIZENI_KATEGORIE:
        raise Problem(400, f"Neplatná kategorie zařízení ({', '.join(ZARIZENI_KATEGORIE)}).")
    interval = body.get("interval_revize_mesice")
    interval_s = ""
    if interval not in (None, ""):
        if type(interval) is not int or not (1 <= interval <= 120):
            raise Problem(400, "Interval revize musí být celé číslo 1–120 měsíců.")
        interval_s = str(interval)
    dalsi = _datum(body.get("dalsi_revize"), "dalsi_revize")
    return query(
        data,
        """
        SELECT polarita_test_spisy.zaloz_zarizeni(
            :'oid'::uuid, :'kod', :'nazev', :'kat', :'vc',
            nullif(:'intv', '')::integer, nullif(:'dalsi', '')::date
        );
        """,
        oid=oid,
        kod=kod,
        nazev=nazev,
        kat=kategorie,
        vc=_text(body.get("vyrobni_cislo"), "vyrobni_cislo", 80),
        intv=interval_s,
        dalsi=dalsi,
    )


def uloz_vazbu(data, case_id: str, body: dict) -> dict:
    if not CASE_RE.fullmatch(case_id or ""):
        raise Problem(400, "Neplatné hlavní číslo spisu.")
    if not isinstance(body, dict):
        raise Problem(400, "Očekáván objekt JSON.")
    kid = identifier(body["klient_id"]) if body.get("klient_id") else ""
    oid = identifier(body["objekt_id"]) if body.get("objekt_id") else ""
    zid = identifier(body["zarizeni_id"]) if body.get("zarizeni_id") else ""
    typ = _text(body.get("typ_zakazky", "revize"), "typ_zakazky", 32, required=True).lower()
    if typ not in TYPY_ZAKAZKY:
        raise Problem(400, f"Neplatný typ zakázky ({', '.join(TYPY_ZAKAZKY)}).")
    stav = _text(body.get("stav", "novy"), "stav", 32, required=True).lower()
    if stav not in STAVY_SPISU:
        raise Problem(400, f"Neplatný stav spisu ({', '.join(STAVY_SPISU)}).")
    osoba = _text(body.get("odpovedna_osoba", "3405"), "odpovedna_osoba", 80, required=True)
    termin = _datum(body.get("termin_revize"), "termin_revize")
    res = query(
        data,
        """
        SELECT polarita_test_spisy.uloz_vazbu_spisu(
            :'kod',
            nullif(:'kid', '')::uuid,
            nullif(:'oid', '')::uuid,
            nullif(:'zid', '')::uuid,
            :'predmet', :'typ', :'stav', :'osoba',
            nullif(:'termin', '')::date
        );
        """,
        kod=case_id,
        kid=kid,
        oid=oid,
        zid=zid,
        predmet=_text(body.get("predmet"), "predmet", 240),
        typ=typ,
        stav=stav,
        osoba=osoba,
        termin=termin,
    )
    if isinstance(res, dict) and "chyba" in res:
        chyba = res["chyba"]
        if chyba == "spis_nenalezen":
            raise Problem(404, "Spis nebyl nalezen.")
        raise Problem(400, f"Neplatná vazba hierarchie ({chyba}).")
    return res


def vazba_spisu(data, case_id: str) -> dict | None:
    if not CASE_RE.fullmatch(case_id or ""):
        return None
    row = query(
        data,
        """
        SELECT to_jsonb(p)
        FROM polarita_test_spisy.prehled_spisu p
        WHERE p.case_id = :'kod'
          AND EXISTS (SELECT 1 FROM polarita_test_spisy.spis_vazba v WHERE v.spis = p.pozadavek);
        """,
        kod=case_id,
    )
    return row


def prehled_spisu(data, filtry: dict | None = None) -> dict:
    t0 = time.perf_counter()
    f = filtry or {}
    stav = _text(f.get("stav"), "stav", 32).lower()
    if stav and stav not in STAVY_SPISU:
        raise Problem(400, "Neplatný filtr stavu.")
    typ = _text(f.get("typ_zakazky"), "typ_zakazky", 32).lower()
    if typ and typ not in TYPY_ZAKAZKY:
        raise Problem(400, "Neplatný filtr typu zakázky.")
    branch_raw = f.get("branch_id")
    branch_s = ""
    if branch_raw not in (None, ""):
        b_str = str(branch_raw).strip().upper().removeprefix("CZ-")
        if not b_str.isdigit() or not (101 <= int(b_str) <= 999):
            raise Problem(400, "Neplatný filtr pobočky.")
        branch_s = b_str
    osoba = _text(f.get("odpovedna_osoba"), "odpovedna_osoba", 80)
    kid = identifier(f["klient_id"]) if f.get("klient_id") else ""
    oid = identifier(f["objekt_id"]) if f.get("objekt_id") else ""
    blizi_raw = f.get("blizi_se_revize")
    blizi = "1" if str(blizi_raw).lower() in ("1", "true", "ano", "yes") else ""
    q = _text(f.get("q"), "q", 120)

    payload = query(
        data,
        """
        WITH filtrovane AS (
            SELECT *
            FROM polarita_test_spisy.prehled_spisu p
            WHERE (:'stav' = '' OR p.stav = :'stav')
              AND (:'typ' = '' OR p.typ_zakazky = :'typ')
              AND (:'branch' = '' OR p.branch_id = nullif(:'branch', '')::integer)
              AND (:'osoba' = '' OR lower(p.odpovedna_osoba) = lower(:'osoba'))
              AND (:'kid' = '' OR p.klient_id = nullif(:'kid', '')::uuid)
              AND (:'oid' = '' OR p.objekt_id = nullif(:'oid', '')::uuid)
              AND (:'blizi' = '' OR p.blizi_se_revize = true)
              AND (
                  :'q' = ''
                  OR p.case_id ILIKE '%' || :'q' || '%'
                  OR p.alias ILIKE '%' || :'q' || '%'
                  OR coalesce(p.predmet, '') ILIKE '%' || :'q' || '%'
                  OR coalesce(p.klient_nazev, '') ILIKE '%' || :'q' || '%'
                  OR coalesce(p.klient_ico, '') ILIKE '%' || :'q' || '%'
                  OR coalesce(p.objekt_nazev, '') ILIKE '%' || :'q' || '%'
                  OR coalesce(p.objekt_ulice, '') ILIKE '%' || :'q' || '%'
                  OR coalesce(p.objekt_mesto, '') ILIKE '%' || :'q' || '%'
                  OR coalesce(p.zarizeni_nazev, '') ILIKE '%' || :'q' || '%'
              )
        )
        SELECT jsonb_build_object(
            'celkem', (SELECT count(*)::int FROM filtrovane),
            'spisy', coalesce((
                SELECT jsonb_agg(to_jsonb(r) ORDER BY r.blizi_se_revize DESC, r.nejblizsi_revize ASC NULLS LAST, r.zalozeno DESC)
                FROM (SELECT * FROM filtrovane LIMIT 100) r
            ), '[]'::jsonb),
            'facety', jsonb_build_object(
                'pobocky', coalesce((SELECT jsonb_agg(DISTINCT branch_id ORDER BY branch_id) FROM polarita_test_spisy.prehled_spisu), '[]'::jsonb),
                'odpovedni', coalesce((SELECT jsonb_agg(DISTINCT odpovedna_osoba ORDER BY odpovedna_osoba) FROM polarita_test_spisy.prehled_spisu), '[]'::jsonb),
                'blizi_se_pocet', (SELECT count(*)::int FROM polarita_test_spisy.prehled_spisu WHERE blizi_se_revize = true)
            )
        );
        """,
        stav=stav,
        typ=typ,
        branch=branch_s,
        osoba=osoba,
        kid=kid,
        oid=oid,
        blizi=blizi,
        q=q,
    )
    elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
    payload["query_ms"] = elapsed_ms
    return payload


def stream_spisu(data, case_id: str, zdroj: str = "") -> dict:
    if not CASE_RE.fullmatch(case_id or ""):
        raise Problem(400, "Neplatné hlavní číslo spisu.")
    z_clean = _text(zdroj, "zdroj", 24).lower()
    if z_clean and z_clean not in ZDROJE_STREAMU:
        raise Problem(400, f"Neplatný zdroj Streamu ({', '.join(ZDROJE_STREAMU)}).")
    res = query(
        data,
        """
        SELECT CASE WHEN NOT EXISTS (SELECT 1 FROM polarita_test_spisy.karty WHERE case_id = :'kod')
            THEN NULL
            ELSE jsonb_build_object(
                'case_id', :'kod',
                'udalosti', coalesce((
                    SELECT jsonb_agg(to_jsonb(s) ORDER BY s.pozice DESC)
                    FROM (
                        SELECT cas, zdroj, titulek, popis, autor, odkaz_url, dokument, meta, pozice
                        FROM polarita_test_spisy.stream_360
                        WHERE case_id = :'kod' AND (:'zdroj' = '' OR zdroj = :'zdroj')
                        ORDER BY pozice DESC
                        LIMIT 100
                    ) s
                ), '[]'::jsonb),
                'pocty_zdroju', coalesce((
                    SELECT jsonb_object_agg(zdroj, cnt)
                    FROM (
                        SELECT zdroj, count(*)::int AS cnt
                        FROM polarita_test_spisy.stream_360
                        WHERE case_id = :'kod'
                        GROUP BY zdroj
                    ) c
                ), '{}'::jsonb)
            )
        END;
        """,
        kod=case_id,
        zdroj=z_clean,
    )
    if res is None:
        raise Problem(404, "Spis nebyl nalezen.")
    return res


def pridej_do_streamu(data, case_id: str, body: dict) -> dict:
    if not CASE_RE.fullmatch(case_id or ""):
        raise Problem(400, "Neplatné hlavní číslo spisu.")
    if not isinstance(body, dict):
        raise Problem(400, "Očekáván objekt JSON.")
    zdroj = _text(body.get("zdroj"), "zdroj", 24, required=True).lower()
    if zdroj not in ZDROJE_STREAMU:
        raise Problem(400, f"Neplatný zdroj události ({', '.join(ZDROJE_STREAMU)}).")
    titulek = _text(body.get("titulek"), "titulek", 240, required=True)
    popis = _text(body.get("popis"), "popis", 4000)
    autor = _text(body.get("autor"), "autor", 120)
    odkaz = _text(body.get("odkaz_url"), "odkaz_url", 500)
    if odkaz and not SAFE_URL_RE.fullmatch(odkaz):
        raise Problem(400, "Odkaz musí začínat '/' nebo 'https://'.")
    ext_id = _text(body.get("externi_id"), "externi_id", 160)
    meta = body.get("meta", {})
    if not isinstance(meta, dict):
        raise Problem(400, "Pole meta musí být objekt JSON.")
    cas = _text(body.get("cas"), "cas", 40)
    res = query(
        data,
        """
        SELECT polarita_test_spisy.pridej_stream_udalost(
            :'kod', :'zdroj', :'titulek', :'popis', :'autor', :'odkaz',
            :'ext', :'meta'::jsonb, nullif(:'cas', '')::timestamptz
        );
        """,
        kod=case_id,
        zdroj=zdroj,
        titulek=titulek,
        popis=popis,
        autor=autor,
        odkaz=odkaz,
        ext=ext_id,
        meta=json.dumps(meta, ensure_ascii=False),
        cas=cas,
    )
    if isinstance(res, dict) and res.get("chyba") == "spis_nenalezen":
        raise Problem(404, "Spis nebyl nalezen.")
    return res
