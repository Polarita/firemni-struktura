"""Tvrdý kalibrační zámek měřidel, evidence kalibrací a hlavičky revizních zpráv (M-08)."""
from __future__ import annotations

from datetime import date
from html import escape
import re

from zaznamy import Problem, query

EVIDENCNI_CISLO_RE = re.compile(r"^[A-Z0-9][A-Z0-9_-]{2,47}$")
SPIS_RE = re.compile(r"^POL-(?:[0-9]{4}-[0-9]{5}|[0-9]+)$")
SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
SAFE_URL_RE = re.compile(r"^(?:/[A-Za-z0-9._~:/?#\[\]@!$&'()*+,;=%-]*|https://[A-Za-z0-9._~:/?#\[\]@!$&'()*+,;=%-]+)$")

TYPY_PRISTROJU = (
    "multifunkcni_revizni",
    "termokamera",
    "klestovy_ampermetr",
    "mereni_uzemneni",
    "impedancni",
    "jine",
)
STAVY_MERIDLA = ("aktivni", "servis", "vyrazeno")
UCELY_REZERVACE = ("rezervace", "revizni_zprava")
SEMAFORY = ("ok", "t60", "t30", "t14", "expirovano", "servis", "vyrazeno")


def _text(value, field: str, max_len: int, *, required: bool = False) -> str:
    if value is None:
        if required:
            raise Problem(400, f"Chybí povinné pole {field}.")
        return ""
    if not isinstance(value, str) or "\x00" in value:
        raise Problem(400, f"Pole {field} musí být text.")
    cleaned = value.strip()
    if required and not cleaned:
        raise Problem(400, f"Pole {field} nesmí být prázdné.")
    if len(cleaned) > max_len:
        raise Problem(400, f"Pole {field} překračuje délku {max_len} znaků.")
    return cleaned


def _parse_date(value, field: str, *, required: bool = True, default: date | None = None) -> date:
    if isinstance(value, date):
        return value
    if value in (None, ""):
        if not required and default is not None:
            return default
        raise Problem(400, f"Chybí povinné datum v poli {field}.")
    if not isinstance(value, str):
        raise Problem(400, f"Pole {field} musí být datum YYYY-MM-DD.")
    try:
        return date.fromisoformat(value.strip())
    except ValueError:
        raise Problem(400, f"Neplatné datum v poli {field} (očekáváno YYYY-MM-DD).") from None


def _parse_evidencni_cislo(value) -> str:
    kod = _text(value, "evidencni_cislo", 48, required=True).upper()
    if not EVIDENCNI_CISLO_RE.fullmatch(kod):
        raise Problem(400, "Neplatné evidenční číslo měřidla (očekáváno A-Z, 0-9, _ nebo -, délka 3–48).")
    return kod


def _parse_spis(value) -> str:
    spis = _text(value, "spis", 32, required=True).upper()
    if not SPIS_RE.fullmatch(spis):
        raise Problem(400, "Neplatné číslo spisu (očekáváno POL-RRRR-NNNNN nebo POL-N).")
    return spis


def _parse_paperless(body: dict) -> tuple[str, str, str]:
    doc_id = body.get("paperless_doc_id")
    doc_id_s = ""
    if doc_id not in (None, ""):
        if type(doc_id) is not int or doc_id <= 0:
            raise Problem(400, "Pole paperless_doc_id musí být kladné celé číslo.")
        doc_id_s = str(doc_id)

    url = _text(body.get("paperless_url"), "paperless_url", 500)
    if not url and doc_id_s:
        url = f"/archiv/documents/{doc_id_s}/download/"
    if url and not SAFE_URL_RE.fullmatch(url):
        raise Problem(400, "Pole paperless_url smí obsahovat pouze relativní cestu nebo https:// URL.")

    sha = _text(body.get("paperless_sha256"), "paperless_sha256", 64).lower()
    if sha and not SHA256_RE.fullmatch(sha):
        raise Problem(400, "Pole paperless_sha256 musí být 64znakový hexadecimální otisk SHA-256.")
    return doc_id_s, url, sha


def over_kalibracni_zamek(
    meridlo: dict,
    *,
    od_data: date,
    do_data: date,
    dnes: date | None = None,
) -> None:
    """Ověří kalibrační zámek; při neaktivním přístroji nebo propadlé kalibraci vyhodí HTTP 422."""
    if do_data < od_data:
        raise Problem(
            400,
            "Datum konce rezervace nesmí být před datem začátku.",
            details={"error_code": "NEPLATNY_ROZSAH_DAT"},
        )

    ref_dnes = dnes or date.today()
    kod = str(meridlo.get("evidencni_cislo") or "")
    stav = str(meridlo.get("stav") or "")
    kal_cislo = str(meridlo.get("kalibrace_cislo") or "")
    platna_do = _parse_date(meridlo.get("kalibrace_platna_do"), "kalibrace_platna_do")

    if stav != "aktivni":
        raise Problem(
            422,
            f"Měřidlo {kod} je ve stavu '{stav}' a nelze jej rezervovat ani vložit do revizní zprávy.",
            details={
                "error_code": "PRISTROJ_NEAKTIVNI",
                "evidencni_cislo": kod,
                "stav": stav,
            },
        )
    if platna_do < ref_dnes:
        raise Problem(
            422,
            f"Kalibrace měřidla {kod} ({kal_cislo}) expirovala dne {platna_do.isoformat()}.",
            details={
                "error_code": "KALIBRACE_PROPADLA",
                "evidencni_cislo": kod,
                "kalibrace_cislo": kal_cislo,
                "kalibrace_platna_do": platna_do.isoformat(),
            },
        )
    if do_data > platna_do:
        raise Problem(
            422,
            f"Kalibrace měřidla {kod} platí pouze do {platna_do.isoformat()}, požadavek končí {do_data.isoformat()}.",
            details={
                "error_code": "KALIBRACE_VYPRSI_BEHEM_REZERVACE",
                "evidencni_cislo": kod,
                "kalibrace_cislo": kal_cislo,
                "kalibrace_platna_do": platna_do.isoformat(),
                "do_data": do_data.isoformat(),
            },
        )


def sestav_revizni_hlavicku(
    meridlo: dict,
    *,
    spis: str,
    rezervace_id: str = "",
    dnes: date | None = None,
) -> dict:
    """Sestaví předvyplněný blok údajů měřidla do hlavičky revizní zprávy."""
    ref_dnes = (dnes or date.today()).isoformat()
    kal_cislo = meridlo.get("kalibrace_cislo_snapshot") or meridlo.get("kalibrace_cislo") or ""
    platna_do = meridlo.get("kalibrace_platna_do_snapshot") or meridlo.get("kalibrace_platna_do") or ""
    doc_id = (
        meridlo.get("paperless_doc_id_snapshot")
        if meridlo.get("paperless_doc_id_snapshot") is not None
        else meridlo.get("paperless_doc_id")
    )
    pdf_url = meridlo.get("paperless_url_snapshot") or meridlo.get("paperless_url") or ""
    return {
        "meridlo_evidencni_cislo": str(meridlo.get("evidencni_cislo") or ""),
        "meridlo_nazev": str(meridlo.get("nazev") or ""),
        "vyrobce": str(meridlo.get("vyrobce") or ""),
        "vyrobni_cislo": str(meridlo.get("vyrobni_cislo") or ""),
        "kalibracni_list_cislo": str(kal_cislo),
        "kalibrace_laborator": str(meridlo.get("kalibrace_laborator") or ""),
        "kalibrace_provedena": str(meridlo.get("kalibrace_provedena") or ""),
        "kalibrace_platna_do": str(platna_do),
        "paperless_doc_id": doc_id,
        "paperless_pdf_url": str(pdf_url),
        "paperless_sha256": str(meridlo.get("paperless_sha256") or ""),
        "spis": spis,
        "rezervace_id": str(rezervace_id or ""),
        "overeno_k_datu": ref_dnes,
    }


def seznam_meridel(data, semafor: str = "") -> dict:
    sem = str(semafor or "").strip().lower()
    if sem and sem not in SEMAFORY:
        raise Problem(400, f"Neplatný filtr semafor ({', '.join(SEMAFORY)}).")

    if sem:
        rows = query(
            data,
            """
            SELECT coalesce(jsonb_agg(r ORDER BY r.kalibrace_platna_do, r.evidencni_cislo), '[]'::jsonb)
            FROM polarita_test_lhutnik.prehled_meridel r
            WHERE r.semafor = :'semafor';
            """,
            semafor=sem,
        ) or []
    else:
        rows = query(
            data,
            """
            SELECT coalesce(jsonb_agg(r ORDER BY r.kalibrace_platna_do, r.evidencni_cislo), '[]'::jsonb)
            FROM polarita_test_lhutnik.prehled_meridel r;
            """,
        ) or []

    souhrn = {
        "platne": sum(1 for row in rows if row.get("kalibrace_platna")),
        "expirovano": sum(1 for row in rows if row.get("semafor") == "expirovano"),
        "t14": sum(1 for row in rows if row.get("semafor") == "t14"),
        "t30": sum(1 for row in rows if row.get("semafor") == "t30"),
        "t60": sum(1 for row in rows if row.get("semafor") == "t60"),
        "neaktivni": sum(1 for row in rows if row.get("semafor") in ("servis", "vyrazeno")),
    }
    return {"meridla": rows, "pocet": len(rows), "souhrn": souhrn}


def uloz_meridlo(data, body: dict) -> dict:
    if not isinstance(body, dict):
        raise Problem(400, "Očekáván objekt JSON.")
    kod = _parse_evidencni_cislo(body.get("evidencni_cislo"))
    nazev = _text(body.get("nazev"), "nazev", 200, required=True)
    vyrobce = _text(body.get("vyrobce"), "vyrobce", 120)
    typ = _text(body.get("typ_pristroje", "multifunkcni_revizni"), "typ_pristroje", 40, required=True).lower()
    if typ not in TYPY_PRISTROJU:
        raise Problem(400, f"Neplatný typ přístroje ({', '.join(TYPY_PRISTROJU)}).")
    vc = _text(body.get("vyrobni_cislo"), "vyrobni_cislo", 120, required=True)
    pobocka = _text(body.get("pobocka", "CZ-101"), "pobocka", 32, required=True).upper()
    stav = _text(body.get("stav", "aktivni"), "stav", 24, required=True).lower()
    if stav not in STAVY_MERIDLA:
        raise Problem(400, f"Neplatný stav měřidla ({', '.join(STAVY_MERIDLA)}).")
    kal_cislo = _text(body.get("kalibrace_cislo"), "kalibrace_cislo", 120, required=True)
    kal_lab = _text(body.get("kalibrace_laborator"), "kalibrace_laborator", 200)
    provedena = _parse_date(body.get("kalibrace_provedena"), "kalibrace_provedena")
    platna_do = _parse_date(body.get("kalibrace_platna_do"), "kalibrace_platna_do")
    if platna_do <= provedena:
        raise Problem(400, "Datum platnosti kalibrace musí být po datu provedení kalibrace.")
    doc_id_s, url, sha = _parse_paperless(body)

    konflikt = query(
        data,
        """
        SELECT to_jsonb(m.evidencni_cislo)
        FROM polarita_test_lhutnik.meridla m
        WHERE m.vyrobni_cislo = :'vc' AND m.evidencni_cislo <> :'kod'
        LIMIT 1;
        """,
        vc=vc,
        kod=kod,
    )
    if konflikt:
        raise Problem(
            409,
            f"Výrobní číslo {vc} je již evidováno u měřidla {konflikt}.",
            details={"error_code": "DUPLICITNI_VYROBNI_CISLO", "evidencni_cislo": konflikt},
        )

    return query(
        data,
        """
        SELECT polarita_test_lhutnik.uloz_meridlo(
            :'kod', :'nazev', :'vyrobce', :'typ', :'vc', :'pobocka', :'stav',
            :'kal_cislo', :'kal_lab', :'provedena'::date, :'platna_do'::date,
            nullif(:'doc_id', '')::integer, :'url', :'sha'
        );
        """,
        kod=kod,
        nazev=nazev,
        vyrobce=vyrobce,
        typ=typ,
        vc=vc,
        pobocka=pobocka,
        stav=stav,
        kal_cislo=kal_cislo,
        kal_lab=kal_lab,
        provedena=provedena.isoformat(),
        platna_do=platna_do.isoformat(),
        doc_id=doc_id_s,
        url=url,
        sha=sha,
    )


def pripoj_kalibracni_list(data, evidencni_cislo: str, body: dict) -> dict:
    if not isinstance(body, dict):
        raise Problem(400, "Očekáván objekt JSON.")
    kod = _parse_evidencni_cislo(evidencni_cislo)
    kal_cislo = _text(body.get("kalibrace_cislo"), "kalibrace_cislo", 120, required=True)
    provedena = _parse_date(body.get("kalibrace_provedena"), "kalibrace_provedena")
    platna_do = _parse_date(body.get("kalibrace_platna_do"), "kalibrace_platna_do")
    if platna_do <= provedena:
        raise Problem(400, "Datum platnosti kalibrace musí být po datu provedení kalibrace.")
    lab_raw = body.get("kalibrace_laborator")
    if lab_raw is None:
        lab_raw = body.get("laborator")
    kal_lab = _text(lab_raw, "kalibrace_laborator", 200)
    doc_id_s, url, sha = _parse_paperless(body)

    row = query(
        data,
        """
        SELECT polarita_test_lhutnik.pripoj_kalibracni_list(
            :'kod', :'kal_cislo', :'provedena'::date, :'platna_do'::date,
            :'kal_lab', nullif(:'doc_id', '')::integer, :'url', :'sha'
        );
        """,
        kod=kod,
        kal_cislo=kal_cislo,
        provedena=provedena.isoformat(),
        platna_do=platna_do.isoformat(),
        kal_lab=kal_lab,
        doc_id=doc_id_s,
        url=url,
        sha=sha,
    )
    if row is None:
        raise Problem(
            404,
            f"Měřidlo {kod} nebylo nalezeno.",
            details={"error_code": "MERIDLO_NENALEZENO", "evidencni_cislo": kod},
        )
    return row


def rezervuj_meridlo(
    data,
    body: dict,
    *,
    vynuceny_ucel: str | None = None,
    vynuceny_spis: str | None = None,
) -> dict:
    if not isinstance(body, dict):
        raise Problem(400, "Očekáván objekt JSON.")
    kod = _parse_evidencni_cislo(body.get("evidencni_cislo") or body.get("meridlo_evidencni_cislo"))
    spis = _parse_spis(vynuceny_spis if vynuceny_spis is not None else body.get("spis"))
    ucel = _text(
        vynuceny_ucel if vynuceny_ucel is not None else body.get("ucel", "rezervace"),
        "ucel",
        32,
        required=True,
    ).lower()
    if ucel not in UCELY_REZERVACE:
        raise Problem(400, f"Neplatný účel rezervace ({', '.join(UCELY_REZERVACE)}).")

    dnes = date.today()
    od_dt = _parse_date(body.get("od_data"), "od_data", required=False, default=dnes)
    do_dt = _parse_date(body.get("do_data"), "do_data", required=False, default=od_dt)
    technik = _text(body.get("technik_kod", "STAT-1001"), "technik_kod", 48, required=True)

    meridlo = query(
        data,
        """
        SELECT to_jsonb(pm)
        FROM polarita_test_lhutnik.prehled_meridel pm
        WHERE pm.evidencni_cislo = :'kod'
        LIMIT 1;
        """,
        kod=kod,
    )
    if meridlo is None:
        raise Problem(
            404,
            f"Měřidlo {kod} nebylo nalezeno.",
            details={"error_code": "MERIDLO_NENALEZENO", "evidencni_cislo": kod},
        )

    # První vrstva tvrdého kalibračního zámku (HTTP 422); druhou vrstvu vynucuje PostgreSQL trigger.
    over_kalibracni_zamek(meridlo, od_data=od_dt, do_data=do_dt, dnes=dnes)

    return query(
        data,
        """
        SELECT polarita_test_lhutnik.rezervuj_meridlo(
            :'kod', :'spis', :'ucel', :'od'::date, :'do'::date, :'technik'
        );
        """,
        kod=kod,
        spis=spis,
        ucel=ucel,
        od=od_dt.isoformat(),
        do=do_dt.isoformat(),
        technik=technik,
    )


def seznam_rezervaci(data, spis: str = "") -> dict:
    spis_clean = _parse_spis(spis) if str(spis or "").strip() else ""
    if spis_clean:
        rows = query(
            data,
            """
            SELECT coalesce(jsonb_agg(r ORDER BY r.vytvoreno DESC, r.od_data DESC), '[]'::jsonb)
            FROM (
                SELECT
                    rez.id, rez.meridlo_id, m.evidencni_cislo, m.nazev, m.vyrobce, m.vyrobni_cislo,
                    rez.spis, rez.ucel, rez.od_data, rez.do_data, rez.technik_kod, rez.stav,
                    rez.kalibrace_cislo_snapshot, rez.kalibrace_platna_do_snapshot,
                    rez.paperless_doc_id_snapshot, rez.paperless_url_snapshot, rez.vytvoreno
                FROM polarita_test_lhutnik.rezervace_meridel rez
                JOIN polarita_test_lhutnik.meridla m ON m.id = rez.meridlo_id
                WHERE rez.spis = :'spis'
            ) r;
            """,
            spis=spis_clean,
        ) or []
    else:
        rows = query(
            data,
            """
            SELECT coalesce(jsonb_agg(r ORDER BY r.vytvoreno DESC, r.od_data DESC), '[]'::jsonb)
            FROM (
                SELECT
                    rez.id, rez.meridlo_id, m.evidencni_cislo, m.nazev, m.vyrobce, m.vyrobni_cislo,
                    rez.spis, rez.ucel, rez.od_data, rez.do_data, rez.technik_kod, rez.stav,
                    rez.kalibrace_cislo_snapshot, rez.kalibrace_platna_do_snapshot,
                    rez.paperless_doc_id_snapshot, rez.paperless_url_snapshot, rez.vytvoreno
                FROM polarita_test_lhutnik.rezervace_meridel rez
                JOIN polarita_test_lhutnik.meridla m ON m.id = rez.meridlo_id
            ) r;
            """,
        ) or []
    return {"rezervace": rows, "pocet": len(rows)}


def hlavicka_revize(data, spis: str) -> dict:
    spis_clean = _parse_spis(spis)
    rows = query(
        data,
        """
        SELECT coalesce(
            jsonb_agg(r ORDER BY (r.ucel = 'revizni_zprava') DESC, r.vytvoreno, r.evidencni_cislo),
            '[]'::jsonb
        )
        FROM (
            SELECT
                rez.id AS rezervace_id,
                rez.spis,
                rez.ucel,
                rez.kalibrace_cislo_snapshot,
                rez.kalibrace_platna_do_snapshot,
                rez.paperless_doc_id_snapshot,
                rez.paperless_url_snapshot,
                rez.vytvoreno,
                pm.evidencni_cislo,
                pm.nazev,
                pm.vyrobce,
                pm.vyrobni_cislo,
                pm.stav,
                pm.kalibrace_cislo,
                pm.kalibrace_laborator,
                pm.kalibrace_provedena,
                pm.kalibrace_platna_do,
                pm.paperless_doc_id,
                pm.paperless_url,
                pm.paperless_sha256,
                pm.kalibrace_platna
            FROM polarita_test_lhutnik.rezervace_meridel rez
            JOIN polarita_test_lhutnik.prehled_meridel pm ON pm.id = rez.meridlo_id
            WHERE rez.spis = :'spis' AND rez.stav = 'aktivni'
        ) r;
        """,
        spis=spis_clean,
    ) or []

    dnes = date.today()
    hlavicky = [
        sestav_revizni_hlavicku(
            row,
            spis=spis_clean,
            rezervace_id=str(row.get("rezervace_id") or ""),
            dnes=dnes,
        )
        for row in rows
    ]
    vse_platne = bool(rows) and all(bool(row.get("kalibrace_platna")) for row in rows)
    return {
        "spis": spis_clean,
        "pristroje": hlavicky,
        "pocet": len(hlavicky),
        "vse_platne": vse_platne,
    }


def _fmt_cz_date(raw) -> str:
    txt = str(raw or "")
    if len(txt) >= 10 and txt[4] == "-" and txt[7] == "-":
        return f"{txt[8:10]}.{txt[5:7]}.{txt[:4]}"
    return txt or "—"


def render_meridla_html(data) -> str:
    """Vykreslí přehledovou HTML stránku měřidel se semaforem a odkazy na Paperless-ngx."""
    prehled = seznam_meridel(data)
    rows = prehled["meridla"]
    souhrn = prehled["souhrn"]

    badge_css = {
        "ok": "background:#e6f4ea;color:#137333",
        "t60": "background:#e8f0fe;color:#1967d2",
        "t30": "background:#fef7e0;color:#b06000",
        "t14": "background:#fce8e6;color:#c5221f;font-weight:700",
        "expirovano": "background:#b31412;color:#fff;font-weight:700",
        "servis": "background:#eaeef2;color:#57606a;font-weight:700",
        "vyrazeno": "background:#eaeef2;color:#57606a;font-weight:700",
    }
    badge_lbl = {
        "ok": "PLATNÉ",
        "t60": "≤ 60 dnů",
        "t30": "≤ 30 dnů",
        "t14": "≤ 14 dnů",
        "expirovano": "EXPIROVÁNO — ZAMČENO",
        "servis": "SERVIS — ZAMČENO",
        "vyrazeno": "VYŘAZENO — ZAMČENO",
    }

    trs = []
    for row in rows:
        sem = str(row.get("semafor") or "ok")
        kod = escape(str(row.get("evidencni_cislo") or ""))
        nazev = escape(str(row.get("nazev") or ""))
        vyrobce = escape(str(row.get("vyrobce") or ""))
        vc = escape(str(row.get("vyrobni_cislo") or "—"))
        kal_cislo = escape(str(row.get("kalibrace_cislo") or "—"))
        kal_lab = escape(str(row.get("kalibrace_laborator") or ""))
        pd = str(row.get("kalibrace_platna_do") or "")
        pd_cz = _fmt_cz_date(pd)
        zbyva = row.get("zbyva_dnu")
        zbyva_txt = f"{zbyva} d" if zbyva is not None else "—"
        raw_url = str(row.get("paperless_url") or "")
        doc_id = row.get("paperless_doc_id")
        if raw_url and SAFE_URL_RE.fullmatch(raw_url):
            lbl_pdf = f"PDF kalibrační list (#{doc_id})" if doc_id is not None else "PDF kalibrační list"
            pdf_cell = f'<a href="{escape(raw_url)}" target="_blank" rel="noopener">{escape(lbl_pdf)}</a>'
        else:
            pdf_cell = "—"

        trs.append(
            f"<tr>"
            f"<td><strong>{kod}</strong></td>"
            f"<td>{nazev}"
            + (f'<div style="font-size:12px;color:#57606a">{vyrobce}</div>' if vyrobce else "")
            + f"</td>"
            f"<td><code>{vc}</code></td>"
            f"<td>{kal_cislo}"
            + (f'<div style="font-size:12px;color:#57606a">{kal_lab}</div>' if kal_lab else "")
            + f"</td>"
            f'<td><time datetime="{escape(pd)}">{escape(pd_cz)}</time> ({escape(zbyva_txt)})</td>'
            f'<td><span style="padding:3px 9px;border-radius:10px;font-size:12px;white-space:nowrap;{badge_css.get(sem, "")}">'
            f'{escape(badge_lbl.get(sem, sem))}</span></td>'
            f"<td>{pdf_cell}</td>"
            f"</tr>"
        )

    body_html = (
        '<table style="width:100%;border-collapse:collapse;font-size:14px">'
        '<thead><tr style="text-align:left;border-bottom:2px solid #d0d7de">'
        "<th>Evidenční č.</th><th>Přístroj</th><th>Výrobní č.</th>"
        "<th>Kalibrační list</th><th>Platnost do</th><th>Stav / Semafor</th><th>Paperless-ngx</th>"
        "</tr></thead><tbody>" + "".join(trs) + "</tbody></table>"
        if trs
        else "<p>Dosud není evidováno žádné měřidlo.</p>"
    )

    stats = (
        f'<p style="color:#57606a;margin:8px 0 18px">'
        f"Evidováno: <strong>{prehled['pocet']}</strong> · "
        f"Platné: <strong>{souhrn['platne']}</strong> · "
        f"Expirováno (tvrdý zámek): <strong>{souhrn['expirovano']}</strong> · "
        f"Servis/vyřazeno: <strong>{souhrn['neaktivni']}</strong>"
        f"</p>"
    )

    return (
        '<!doctype html><html lang="cs"><head><meta charset="utf-8"><meta name="viewport" '
        'content="width=device-width,initial-scale=1"><title>Měřidla a kalibrační zámek | Polarita</title>'
        "<style>body{font-family:system-ui,sans-serif;max-width:1160px;margin:24px auto;padding:0 16px;color:#1f2328}"
        "td,th{padding:8px 10px;border-bottom:1px solid #eaeef2;vertical-align:top}a{color:#0969da;text-decoration:none}</style></head>"
        '<body><main><p><a href="./">← Lhůtník</a> · <a href="./zkousky">Zkoušky</a> · <a href="/spisy">Spisy</a></p>'
        "<h1>Měřidla, kalibrace a tvrdý kalibrační zámek</h1>"
        '<p style="color:#57606a">Hlídání expirací: 60 / 30 / 14 dnů předem. Přístroj s propadlou kalibrací je automaticky zablokován pro rezervaci i revizní zprávy (HTTP 422 + PostgreSQL trigger).</p>'
        + stats
        + body_html
        + "</main></body></html>"
    )
