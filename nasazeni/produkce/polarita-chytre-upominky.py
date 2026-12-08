#!/usr/bin/env python3
"""Chytré platební upomínky nad fakturami a nespárovanými bankovními platbami (krok M-09).

Čistý Python 3.10+ (pouze standardní knihovna), běží mimo jazykové modely.
Před návrhem jakékoli platební upomínky provede deterministickou detekci
podezřelých nespárovaných příchozích plateb (překlep ve variabilním symbolu
pomocí Damerauovy–Levenshteinovy vzdálenosti, částečná úhrada, jiný účet plátce,
shoda částky a plátce bez VS).

Při jakékoli podezřelé shodě je upomínka ZADRŽENA (`ZADRZET_K_RUCNIMU_SPAROVANI`)
a vzniká strukturovaný úkol pro `3601` (Eva Kučerová) k ručnímu ověření a
předávce účetní firmě `ORG-UOL`.

Skutečný neplatič bez podezřelé platby vytváří výhradně návrh (`NAVRH_DO_DECISIONS`)
do schvalovací fronty `Decisions` (`mutation_confirm = True`, `odeslano = False`).
Backend nikdy neodesílá upomínku přímo zákazníkovi bez schválení v `Decisions`.
"""

from __future__ import annotations

import argparse
from collections.abc import Callable, Mapping, Sequence
from datetime import date, datetime, timedelta
import json
import os
from pathlib import Path
import re
import socket
import sys
from typing import Any
import unicodedata
from zoneinfo import ZoneInfo

PRAGUE_TZ = ZoneInfo("Europe/Prague")
DEFAULT_BRANA_SOCK = Path(os.environ.get("POLARITA_BRANA_SOCK", "/run/pol-agent-brana/brana.sock"))
DEFAULT_TOLERANCE_DAYS = 3
FINANCE_CHANNEL = "#16-finance-a-kancelar"
FINANCE_STREAM = "16-finance-a-kancelar"
FINANCE_TOPIC = "provoz"
OWNER_UCETNI_PID = "3601"
OWNER_UCETNI_NAME = "Eva Kučerová"
OWNER_TAJEMNIK_PID = "3602"
OWNER_TAJEMNIK_NAME = "Anna Sedláčková"
ACCOUNTING_PARTNER = "ORG-UOL"

_LEGAL_STOPWORDS = frozenset(
    {
        "sro",
        "s",
        "r",
        "o",
        "as",
        "a",
        "vos",
        "ks",
        "spol",
        "cz",
        "svj",
        "druzstvo",
        "bytove",
        "spolecenstvi",
        "vlastniku",
        "jednotek",
        "v",
        "ve",
        "na",
        "pro",
        "za",
    }
)


def prague_today() -> date:
    """Vrátí dnešní datum v časové zóně Europe/Prague."""
    return datetime.now(PRAGUE_TZ).date()


def _parse_date(value: date | datetime | str | None) -> date | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    raw = str(value).strip()
    if not raw:
        return None
    if len(raw) >= 10 and re.match(r"^\d{4}-\d{2}-\d{2}", raw):
        return date.fromisoformat(raw[:10])
    return date.fromisoformat(raw)


def damerau_levenshtein(a: str, b: str) -> int:
    """Spočítá přesnou Damerauovu–Levenshteinovu editační vzdálenost včetně prohození sousedních znaků."""
    s1 = str(a or "")
    s2 = str(b or "")
    len1 = len(s1)
    len2 = len(s2)
    if len1 == 0:
        return len2
    if len2 == 0:
        return len1

    max_dist = len1 + len2
    da: dict[str, int] = {}
    d = [[0] * (len2 + 2) for _ in range(len1 + 2)]
    d[0][0] = max_dist

    for i in range(len1 + 1):
        d[i + 1][0] = max_dist
        d[i + 1][1] = i
    for j in range(len2 + 1):
        d[0][j + 1] = max_dist
        d[1][j + 1] = j

    for i in range(1, len1 + 1):
        db = 0
        for j in range(1, len2 + 1):
            k = da.get(s2[j - 1], 0)
            l_idx = db
            cost = 0 if s1[i - 1] == s2[j - 1] else 1
            if cost == 0:
                db = j
            d[i + 1][j + 1] = min(
                d[i][j] + cost,
                d[i + 1][j] + 1,
                d[i][j + 1] + 1,
                d[k][l_idx] + (i - k - 1) + 1 + (j - l_idx - 1),
            )
        da[s1[i - 1]] = i

    return d[len1 + 1][len2 + 1]


def _strip_diacritics(text: str) -> str:
    norm = unicodedata.normalize("NFKD", text)
    return "".join(ch for ch in norm if not unicodedata.combining(ch))


def _norm_vs(value: Any) -> str:
    digits = re.sub(r"\D+", "", str(value or ""))
    if not digits:
        return ""
    stripped = digits.lstrip("0")
    return stripped if stripped else "0"


def _norm_digits(value: Any) -> str:
    return re.sub(r"\D+", "", str(value or ""))


def _norm_ucet(value: Any) -> str:
    cleaned = re.sub(r"\s+", "", str(value or "")).lower()
    if "/" in cleaned:
        num, bank = cleaned.split("/", 1)
        num_norm = num.lstrip("0") or "0"
        return f"{num_norm}/{bank}"
    return cleaned


def _norm_tokens(text: Any) -> list[str]:
    plain = _strip_diacritics(str(text or "")).lower()
    raw_tokens = re.findall(r"[a-z0-9]+", plain)
    core = [tok for tok in raw_tokens if tok not in _LEGAL_STOPWORDS and len(tok) >= 2]
    return core


def _client_match_reason(faktura: Mapping[str, Any], platba: Mapping[str, Any]) -> str | None:
    ico_f = _norm_digits(faktura.get("klient_ico"))
    nazev_platce = str(platba.get("nazev_platce") or "")
    zprava = str(platba.get("zprava_pro_prijemce") or "")
    platce_ico = _norm_digits(platba.get("platce_ico") or platba.get("ico") or "")
    haystack_digits = f"{platce_ico} {_norm_digits(nazev_platce)} {_norm_digits(zprava)}"

    if len(ico_f) >= 6 and ico_f in haystack_digits:
        return f"shoda identifikátoru klienta ({ico_f})"

    tokens_f = _norm_tokens(faktura.get("klient_nazev"))
    tokens_p = _norm_tokens(nazev_platce)
    if not tokens_f or not tokens_p:
        return None

    joined_f = " ".join(tokens_f)
    joined_p = " ".join(tokens_p)
    if len(joined_f) >= 4 and (joined_f in joined_p or joined_p in joined_f):
        return f"shoda názvu plátce ({nazev_platce.strip()})"

    set_f = set(tokens_f)
    set_p = set(tokens_p)
    common = set_f & set_p
    meaningful_common = [tok for tok in common if len(tok) >= 4 or tok.isdigit()]
    if not meaningful_common:
        return None
    overlap_ratio = len(common) / min(len(set_f), len(set_p))
    if overlap_ratio >= 0.6 or len(common) >= 2:
        return f"shoda názvu plátce ({nazev_platce.strip()})"
    return None


def _extract_zprava_digit_tokens(zprava: Any) -> list[str]:
    return [_norm_vs(m.group(0)) for m in re.finditer(r"\d{4,16}", str(zprava or ""))]


def najdi_podezrele_platby(
    faktura: Mapping[str, Any],
    nesparovane_platby: Sequence[Mapping[str, Any]],
) -> list[dict[str, Any]]:
    """Vyhledá v nespárovaných bankovních platbách podezřelé shody pro danou fakturu."""
    try:
        castka_f = float(faktura.get("castka_czk") or 0.0)
    except (TypeError, ValueError):
        return []
    if castka_f <= 0:
        return []

    vs_f = _norm_vs(faktura.get("vs"))
    klient_ucet = _norm_ucet(faktura.get("klient_ucet"))
    findings: list[dict[str, Any]] = []

    for platba in nesparovane_platby:
        if not isinstance(platba, Mapping):
            continue
        try:
            castka_p = float(platba.get("castka_czk") or 0.0)
        except (TypeError, ValueError):
            continue
        if castka_p <= 0:
            continue

        platba_id = str(platba.get("platba_id") or "")
        vs_p = _norm_vs(platba.get("vs"))
        protiucet = _norm_ucet(platba.get("protiucet"))
        zprava = str(platba.get("zprava_pro_prijemce") or "")

        amount_diff = abs(castka_p - castka_f)
        exact_amount = amount_diff <= 1.0
        partial_ok_ratio = (0 < castka_p < castka_f) and (castka_p >= 0.20 * castka_f)
        partial_strict = (0 < castka_p < castka_f) and ((castka_f - castka_p) > 1.0)

        exact_vs = bool(vs_f and vs_p and vs_f == vs_p)
        same_account = bool(klient_ucet and protiucet and klient_ucet == protiucet)
        other_account = bool(klient_ucet and protiucet and klient_ucet != protiucet)
        client_reason = _client_match_reason(faktura, platba)
        client_match = client_reason is not None

        # 1. Překlep ve variabilním symbolu (VS_PREKLEP) nebo VS skrytý ve zprávě pro příjemce
        if vs_f and not exact_vs and (exact_amount or partial_ok_ratio):
            if vs_p:
                dist = damerau_levenshtein(vs_f, vs_p)
                if dist in (1, 2):
                    skore = 96 - (dist - 1) * 8 - (0 if exact_amount else 10)
                    findings.append(
                        {
                            "platba_id": platba_id,
                            "duvod": "VS_PREKLEP",
                            "skore": max(0, min(100, skore)),
                            "detail": (
                                f"Překlep ve VS (faktura {vs_f}, platba {vs_p}, Damerau-Levenshtein={dist}), "
                                f"částka {castka_p:.2f} / {castka_f:.2f} CZK."
                            ),
                        }
                    )
                    continue

            best_zprava_dist: int | None = None
            best_zprava_tok = ""
            for tok in _extract_zprava_digit_tokens(zprava):
                dist = damerau_levenshtein(vs_f, tok)
                if dist in (0, 1, 2) and (best_zprava_dist is None or dist < best_zprava_dist):
                    best_zprava_dist = dist
                    best_zprava_tok = tok
            if best_zprava_dist is not None:
                skore = (90 if best_zprava_dist == 0 else 84 - (best_zprava_dist - 1) * 8) - (
                    0 if exact_amount else 10
                )
                findings.append(
                    {
                        "platba_id": platba_id,
                        "duvod": "VS_PREKLEP",
                        "skore": max(0, min(100, skore)),
                        "detail": (
                            f"VS {vs_f} nalezen ve zprávě pro příjemce ('{best_zprava_tok}', "
                            f"vzdálenost={best_zprava_dist}), částka {castka_p:.2f} / {castka_f:.2f} CZK."
                        ),
                    }
                )
                continue

        # 2. Částečná platba (CASTECNA_PLATBA)
        if partial_strict and (exact_vs or client_match or same_account):
            skore = 90 if exact_vs else (82 if same_account else 76)
            reasons = []
            if exact_vs:
                reasons.append(f"shodný VS {vs_f}")
            if same_account:
                reasons.append(f"shodný protiúčet {platba.get('protiucet')}")
            if client_reason:
                reasons.append(client_reason)
            findings.append(
                {
                    "platba_id": platba_id,
                    "duvod": "CASTECNA_PLATBA",
                    "skore": skore,
                    "detail": (
                        f"Částečná úhrada {castka_p:.2f} CZK z {castka_f:.2f} CZK "
                        f"({', '.join(reasons)}) — nelze poslat plnou upomínku bez korekce."
                    ),
                }
            )
            continue

        # 3. Jiný / neznámý účet plátce (JINY_UCET_PLATCE)
        if exact_amount and exact_vs and (other_account or (not klient_ucet and bool(protiucet))):
            skore = 92 if other_account else 86
            ucet_popis = (
                f"cizí/jiný protiúčet {platba.get('protiucet')} místo evidovaného {faktura.get('klient_ucet')}"
                if other_account
                else f"neevidovaný protiúčet {platba.get('protiucet')}"
            )
            findings.append(
                {
                    "platba_id": platba_id,
                    "duvod": "JINY_UCET_PLATCE",
                    "skore": skore,
                    "detail": (
                        f"Přesná částka {castka_p:.2f} CZK a VS {vs_f}, ale platba přišla z účtu: {ucet_popis}."
                    ),
                }
            )
            continue

        # 4. Shoda částky a plátce / IČO / protiúčtu při chybějícím nebo zcela jiném VS (SHODA_CASTKY_A_PLATCE)
        if exact_amount and (client_match or same_account or exact_vs):
            reasons = [f"přesná částka {castka_p:.2f} CZK"]
            skore = 75
            if client_reason:
                reasons.append(client_reason)
                skore += 10
            if same_account:
                reasons.append(f"shodný protiúčet {platba.get('protiucet')}")
                skore += 10
            if exact_vs:
                reasons.append(f"shodný VS {vs_f}")
                skore += 10
            else:
                reasons.append(f"VS platby '{vs_p or 'chybí'}' != '{vs_f}'")
            if other_account:
                reasons.append(f"jiný protiúčet {platba.get('protiucet')}")
            findings.append(
                {
                    "platba_id": platba_id,
                    "duvod": "SHODA_CASTKY_A_PLATCE",
                    "skore": min(100, skore),
                    "detail": "; ".join(reasons) + ".",
                }
            )

    findings.sort(key=lambda item: (-int(item.get("skore", 0)), str(item.get("platba_id", ""))))
    return findings


def vyhodnot_upominku(
    faktura: Mapping[str, Any],
    nesparovane_platby: Sequence[Mapping[str, Any]],
    *,
    dnes: date | None = None,
    tolerance_dnu: int = DEFAULT_TOLERANCE_DAYS,
) -> dict[str, Any]:
    """Vyhodnotí jednu fakturu a rozhodne mezi lhůtou, zadržením a návrhem do Decisions."""
    ref_date = _parse_date(dnes) if dnes is not None else prague_today()
    assert ref_date is not None

    splatnost = _parse_date(faktura.get("datum_splatnosti"))
    if splatnost is None:
        raise ValueError(f"Faktura '{faktura.get('cislo')}' nemá platné datum_splatnosti.")

    cislo = str(faktura.get("cislo") or "").strip()
    vs = str(faktura.get("vs") or "").strip()
    castka_czk = float(faktura.get("castka_czk") or 0.0)
    klient_nazev = str(faktura.get("klient_nazev") or "").strip()
    klient_ico = str(faktura.get("klient_ico") or "").strip()
    spis = str(faktura.get("spis") or "").strip()
    dny_po_splatnosti = (ref_date - splatnost).days

    if dny_po_splatnosti <= int(tolerance_dnu):
        return {
            "faktura_cislo": cislo,
            "vs": vs,
            "castka_czk": castka_czk,
            "datum_splatnosti": splatnost.isoformat(),
            "dny_po_splatnosti": dny_po_splatnosti,
            "klient_nazev": klient_nazev,
            "spis": spis,
            "rozhodnuti": "NEPOSILAT_V_LHUTE",
            "podezrele_platby": [],
            "vyzaduje_decisions": False,
            "odeslano": False,
            "ukol_3601": None,
            "decisions_navrh": None,
        }

    podezrele = najdi_podezrele_platby(faktura, nesparovane_platby)
    if podezrele:
        radky_plateb = [
            f"- Platba `{p['platba_id']}` [{p['duvod']}, skóre {p['skore']}]: {p['detail']}"
            for p in podezrele
        ]
        popis = "\n".join(
            [
                f"Upomínka pro fakturu `{cislo}` (VS `{vs}`, částka `{castka_czk:.2f} CZK`, spis `{spis}`) byla ZADRŽENA.",
                f"Klient: {klient_nazev} (reg. č. {klient_ico or 'neuvedeno'}), po splatnosti {dny_po_splatnosti} dnů.",
                "Nalezené podezřelé nespárované bankovní platby:",
                *radky_plateb,
                (
                    f"Akce pro {OWNER_UCETNI_PID} ({OWNER_UCETNI_NAME}) a {OWNER_TAJEMNIK_PID} ({OWNER_TAJEMNIK_NAME}): "
                    f"ověřit výpis, případně opravit párování a předat podklad účetní firmě {ACCOUNTING_PARTNER}."
                ),
            ]
        )
        ukol_3601 = {
            "assignee_pid": OWNER_UCETNI_PID,
            "assignee_name": OWNER_UCETNI_NAME,
            "co_owner_pid": OWNER_TAJEMNIK_PID,
            "co_owner_name": OWNER_TAJEMNIK_NAME,
            "predavka_pro": ACCOUNTING_PARTNER,
            "spis": spis,
            "faktura_cislo": cislo,
            "vs": vs,
            "castka_czk": castka_czk,
            "titulek": f"Ruční spárování platby před upomínkou: {cislo} (VS {vs})",
            "popis": popis,
            "podezrele_platby": podezrele,
        }
        return {
            "faktura_cislo": cislo,
            "vs": vs,
            "castka_czk": castka_czk,
            "datum_splatnosti": splatnost.isoformat(),
            "dny_po_splatnosti": dny_po_splatnosti,
            "klient_nazev": klient_nazev,
            "spis": spis,
            "rozhodnuti": "ZADRZET_K_RUCNIMU_SPAROVANI",
            "podezrele_platby": podezrele,
            "vyzaduje_decisions": False,
            "odeslano": False,
            "ukol_3601": ukol_3601,
            "decisions_navrh": None,
        }

    draft_text = (
        f"Vážený kliente ({klient_nazev}),\n"
        f"evidujeme neuhrazenou fakturu {cislo} (VS {vs}) ve výši {castka_czk:.2f} CZK "
        f"se splatností {splatnost.isoformat()} ({dny_po_splatnosti} dnů po splatnosti, spis {spis}). "
        "Prosíme o kontrolu a úhradu, případně o zaslání potvrzení platby."
    )
    decisions_navrh = {
        "title": f"Platební upomínka · {cislo} ({klient_nazev})",
        "summary": (
            f"Návrh upomínky po splatnosti ({dny_po_splatnosti} d) na {castka_czk:.2f} CZK "
            f"(VS {vs}, spis {spis}). Vlastníci: {OWNER_UCETNI_PID}, {OWNER_TAJEMNIK_PID}; "
            f"předávka {ACCOUNTING_PARTNER}. Vyžaduje schválení v Decisions (mutation_confirm)."
        ),
        "requested_by_pid": OWNER_TAJEMNIK_PID,
        "owner_pids": [OWNER_UCETNI_PID, OWNER_TAJEMNIK_PID],
        "predavka_pro": ACCOUNTING_PARTNER,
        "mutation_confirm": True,
        "odeslano": False,
        "proposal": {
            "target": "finance_upominky",
            "operation": "PROPOSE_PAYMENT_REMINDER",
            "spis": spis,
            "faktura_cislo": cislo,
            "vs": vs,
            "castka_czk": castka_czk,
            "datum_splatnosti": splatnost.isoformat(),
            "dny_po_splatnosti": dny_po_splatnosti,
            "klient_nazev": klient_nazev,
            "klient_ico": klient_ico,
            "draft_text": draft_text,
        },
    }
    return {
        "faktura_cislo": cislo,
        "vs": vs,
        "castka_czk": castka_czk,
        "datum_splatnosti": splatnost.isoformat(),
        "dny_po_splatnosti": dny_po_splatnosti,
        "klient_nazev": klient_nazev,
        "spis": spis,
        "rozhodnuti": "NAVRH_DO_DECISIONS",
        "podezrele_platby": [],
        "vyzaduje_decisions": True,
        "odeslano": False,
        "ukol_3601": None,
        "decisions_navrh": decisions_navrh,
    }


def _call_brana(
    app: str,
    action: str,
    args: dict[str, Any],
    *,
    agent_id: str = OWNER_TAJEMNIK_PID,
    sock_path: Path | str = DEFAULT_BRANA_SOCK,
    timeout: float = 35.0,
) -> Any:
    payload = {
        "app": app,
        "action": action,
        "args": args,
        "agent_id": agent_id,
    }
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
        s.settimeout(timeout)
        s.connect(str(sock_path))
        s.sendall((json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8"))
        chunks: list[bytes] = []
        while True:
            buf = s.recv(65536)
            if not buf:
                break
            chunks.append(buf)
            if b"\n" in buf:
                break
    raw = b"".join(chunks).decode("utf-8", errors="replace").strip()
    if not raw:
        raise RuntimeError(f"Prázdná odpověď z brana.sock pro {app}.{action}.")
    resp = json.loads(raw)
    if not isinstance(resp, dict) or not resp.get("ok"):
        err = resp.get("error") if isinstance(resp, dict) else raw
        raise RuntimeError(f"Volání brana.sock {app}.{action} selhalo: {err}")
    return resp.get("data")


def _default_create_task(ukol: Mapping[str, Any], *, brana_sock: Path | str = DEFAULT_BRANA_SOCK) -> dict[str, Any]:
    """Založí úkol pro 3601 přes brana.sock (Vikunja + hlášení do #16-finance-a-kancelar)."""
    # Pozn.: 3601 je v brana.sock v režimu Read-Only, zápis provádí 3602 (kancelář 16) pro 3601.
    vikunja_res = _call_brana(
        "vikunja",
        "create_task",
        {
            "title": str(ukol.get("titulek") or "Ruční spárování platby"),
            "description": str(ukol.get("popis") or ""),
            "priority": 3,
        },
        agent_id=OWNER_TAJEMNIK_PID,
        sock_path=brana_sock,
    )
    zulip_res = _call_brana(
        "zulip",
        "send_message",
        {
            "stream": FINANCE_STREAM,
            "topic": FINANCE_TOPIC,
            "content": f"**[ZADRŽENÁ UPOMÍNKA · {ACCOUNTING_PARTNER}]** {ukol.get('titulek')}\n{ukol.get('popis')}",
        },
        agent_id=OWNER_TAJEMNIK_PID,
        sock_path=brana_sock,
    )
    return {
        "transport": "brana.sock",
        "channel": FINANCE_CHANNEL,
        "vikunja": vikunja_res,
        "zulip": zulip_res,
    }


def _default_submit_decisions(navrh: Mapping[str, Any], *, brana_sock: Path | str = DEFAULT_BRANA_SOCK) -> dict[str, Any]:
    """Předá návrh platební upomínky výhradně do schvalovací fronty `Decisions` přes `brana.sock`."""
    res = _call_brana(
        "decisions",
        "propose",
        dict(navrh),
        agent_id=OWNER_TAJEMNIK_PID,
        sock_path=brana_sock,
    )
    return {"transport": "brana.sock", "action": "decisions.propose", "response": res}


def zpracuj_davku_upominek(
    faktury: Sequence[Mapping[str, Any]],
    nesparovane_platby: Sequence[Mapping[str, Any]],
    *,
    dnes: date | None = None,
    dry_run: bool = True,
    submit_decisions_fn: Callable[[Mapping[str, Any]], Any] | None = None,
    create_task_fn: Callable[[Mapping[str, Any]], Any] | None = None,
    tolerance_dnu: int = DEFAULT_TOLERANCE_DAYS,
    brana_sock: Path | str = DEFAULT_BRANA_SOCK,
) -> dict[str, Any]:
    """Zpracuje dávku faktur proti nespárovaným platbám a rozdělí je na zadržené, do Decisions a ve lhůtě."""
    ref_date = _parse_date(dnes) if dnes is not None else prague_today()
    assert ref_date is not None

    zadrzene: list[dict[str, Any]] = []
    do_decisions: list[dict[str, Any]] = []
    v_lhute: list[dict[str, Any]] = []

    for faktura in faktury:
        vysledek = vyhodnot_upominku(
            faktura,
            nesparovane_platby,
            dnes=ref_date,
            tolerance_dnu=tolerance_dnu,
        )
        rozhodnuti = vysledek["rozhodnuti"]
        if rozhodnuti == "ZADRZET_K_RUCNIMU_SPAROVANI":
            zadrzene.append(vysledek)
        elif rozhodnuti == "NAVRH_DO_DECISIONS":
            do_decisions.append(vysledek)
        else:
            v_lhute.append(vysledek)

    tasks_created: list[dict[str, Any]] = []
    decisions_submitted: list[dict[str, Any]] = []
    errors: list[dict[str, str]] = []

    if not dry_run:
        task_cb = create_task_fn or (lambda ukol: _default_create_task(ukol, brana_sock=brana_sock))
        dec_cb = submit_decisions_fn or (lambda navrh: _default_submit_decisions(navrh, brana_sock=brana_sock))

        for item in zadrzene:
            ukol = item.get("ukol_3601")
            if not ukol:
                continue
            try:
                res = task_cb(ukol)
                tasks_created.append({"faktura_cislo": item["faktura_cislo"], "result": res})
            except Exception as exc:  # noqa: BLE001
                errors.append(
                    {
                        "stage": "create_task",
                        "faktura_cislo": str(item.get("faktura_cislo") or ""),
                        "error": f"{type(exc).__name__}: {exc}",
                    }
                )

        for item in do_decisions:
            navrh = item.get("decisions_navrh")
            if not navrh:
                continue
            try:
                res = dec_cb(navrh)
                decisions_submitted.append({"faktura_cislo": item["faktura_cislo"], "result": res})
            except Exception as exc:  # noqa: BLE001
                errors.append(
                    {
                        "stage": "submit_decisions",
                        "faktura_cislo": str(item.get("faktura_cislo") or ""),
                        "error": f"{type(exc).__name__}: {exc}",
                    }
                )

    status = "ok"
    if errors:
        status = "partial" if (tasks_created or decisions_submitted) else "error"

    return {
        "command": "chytre-upominky",
        "status": status,
        "dry_run": bool(dry_run),
        "today": ref_date.isoformat(),
        "tolerance_dnu": int(tolerance_dnu),
        "checked_count": len(faktury),
        "zadrzene": zadrzene,
        "do_decisions": do_decisions,
        "v_lhute": v_lhute,
        "counts": {
            "zadrzene": len(zadrzene),
            "do_decisions": len(do_decisions),
            "v_lhute": len(v_lhute),
        },
        "tasks_created": tasks_created,
        "decisions_submitted": decisions_submitted,
        "errors": errors,
    }


def _demo_dod_dataset(ref_date: date) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Vytvoří demonstrační sadu dat pro DoD ověření překlepu ve VS, neplatiče i faktury ve lhůtě."""
    faktury = [
        {
            "cislo": "FV-2026-0012",
            "vs": "20260012",
            "castka_czk": 18500.0,
            "datum_splatnosti": (ref_date - timedelta(days=10)).isoformat(),
            "klient_nazev": "SVJ Lipová 18",
            "klient_ico": "24681357",
            "klient_ucet": "123456789/0800",
            "spis": "POL-2026-00012",
        },
        {
            "cislo": "FV-2026-0019",
            "vs": "20260019",
            "castka_czk": 12400.0,
            "datum_splatnosti": (ref_date - timedelta(days=14)).isoformat(),
            "klient_nazev": "Technika Sever s.r.o.",
            "klient_ico": "87654321",
            "klient_ucet": "555666777/0100",
            "spis": "POL-2026-00019",
        },
        {
            "cislo": "FV-2026-0025",
            "vs": "20260025",
            "castka_czk": 6900.0,
            "datum_splatnosti": (ref_date - timedelta(days=2)).isoformat(),
            "klient_nazev": "Bytové družstvo Jasná",
            "klient_ico": "13572468",
            "klient_ucet": "999888777/0300",
            "spis": "POL-2026-00025",
        },
    ]
    nesparovane_platby = [
        {
            "platba_id": "BANK-2026-901",
            "vs": "20260021",
            "castka_czk": 18500.0,
            "datum_pripsani": (ref_date - timedelta(days=5)).isoformat(),
            "protiucet": "123456789/0800",
            "nazev_platce": "SVJ Lipová 18",
            "zprava_pro_prijemce": "Uhrada revize elektro",
        }
    ]
    return faktury, nesparovane_platby


def build_parser() -> argparse.ArgumentParser:
    """Sestaví CLI parser pro chytré platební upomínky."""
    parser = argparse.ArgumentParser(
        description="Chytré platební upomínky nad fakturami a nespárovanými platbami (M-09)."
    )
    parser.add_argument("--input-json", default=None, help="Vstupní JSON soubor se seznamy faktury a nesparovane_platby.")
    parser.add_argument(
        "--demo-dod",
        action="store_true",
        help="Spustí simulaci překlepu ve VS (20260012 vs 20260021) a ověření zadržení upomínky.",
    )
    parser.add_argument("--dry-run", action="store_true", help="Vyhodnotí dávku bez zakládání úkolů a bez odeslání do Decisions.")
    parser.add_argument("--json", action="store_true", help="Vypíše strukturovaný JSON výstup.")
    parser.add_argument("--today", default=None, help="Volitelné referenční datum YYYY-MM-DD.")
    parser.add_argument("--tolerance-dnu", type=int, default=DEFAULT_TOLERANCE_DAYS)
    parser.add_argument("--brana-sock", default=str(DEFAULT_BRANA_SOCK))
    return parser


def main(argv: list[str] | None = None) -> int:
    """Hlavní vstupní bod CLI pro chytré platební upomínky."""
    args = build_parser().parse_args(argv)
    ref_date = _parse_date(args.today) if args.today else prague_today()
    assert ref_date is not None

    if args.demo_dod:
        faktury, nesparovane_platby = _demo_dod_dataset(ref_date)
    elif args.input_json:
        raw = json.loads(Path(args.input_json).read_text(encoding="utf-8"))
        if isinstance(raw, list):
            faktury = raw
            nesparovane_platby = []
        elif isinstance(raw, dict):
            faktury = list(raw.get("faktury") or [])
            nesparovane_platby = list(raw.get("nesparovane_platby") or [])
        else:
            raise ValueError("Vstupní JSON musí být objekt s klíčem 'faktury' nebo seznam faktur.")
    else:
        raise ValueError("Zadejte --input-json <soubor> nebo --demo-dod.")

    res = zpracuj_davku_upominek(
        faktury,
        nesparovane_platby,
        dnes=ref_date,
        dry_run=bool(args.dry_run),
        tolerance_dnu=int(args.tolerance_dnu),
        brana_sock=args.brana_sock,
    )

    if args.json:
        print(json.dumps(res, ensure_ascii=False, indent=2))
    else:
        c = res["counts"]
        print(
            f"chytre-upominky ({res['today']}): zkontrolováno={res['checked_count']} | "
            f"zadrženo={c['zadrzene']} | do_decisions={c['do_decisions']} | ve_lhůtě={c['v_lhute']} | "
            f"dry_run={res['dry_run']}"
        )
    return 0 if res["status"] != "error" else 1


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as exc:  # noqa: BLE001
        print(
            json.dumps({"status": "error", "error": f"{type(exc).__name__}: {exc}"}, ensure_ascii=False),
            file=sys.stderr,
        )
        sys.exit(1)
