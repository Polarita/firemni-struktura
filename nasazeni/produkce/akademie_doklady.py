#!/usr/bin/env python3
"""Generátor PDF dokladů a validátor podkladů pro Elektro Akademii Polarita (krok A-04).

Čistý Python 3 (pouze standardní knihovna):
- deterministické ověření povinných polí pro ``elektrotechnik``, ``vedouci`` a ``pouceni``,
- generování ověřovacího kódu ``POL-AK-...`` a jeho kontrola,
- tvorba čistého SVG QR kódu (``qrencode``, pokud je k dispozici, jinak vestavěný QR kodér v čistém Pythonu),
- předání kontextu přes JSON soubor / ``--input`` nástroji ``polarita-typst`` nebo ``typst``.
"""

from __future__ import annotations

import argparse
from collections.abc import Mapping, Sequence
from datetime import date, datetime
import hashlib
import hmac
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
from typing import Any
import unicodedata

TEMPLATES_DIR = Path(__file__).resolve().parent / "akademie-sablony"

TEMPLATE_ALIASES: dict[str, str] = {
    "osvedceni": "osvedceni_zpusobilost.typ",
    "osvedceni_zpusobilost": "osvedceni_zpusobilost.typ",
    "osvedceni_zpusobilost.typ": "osvedceni_zpusobilost.typ",
    "protokol": "protokol_komise.typ",
    "protokol_komise": "protokol_komise.typ",
    "protokol_komise.typ": "protokol_komise.typ",
    "zapis": "zapis_pouceni.typ",
    "zapis_pouceni": "zapis_pouceni.typ",
    "zapis_pouceni.typ": "zapis_pouceni.typ",
}

TEMPLATE_KIND_BY_FILE: dict[str, str] = {
    "osvedceni_zpusobilost.typ": "osvedceni",
    "protokol_komise.typ": "protokol",
    "zapis_pouceni.typ": "zapis",
}

DRUH_CONFIG: dict[str, dict[str, str]] = {
    "elektrotechnik": {
        "nazev": "Elektrotechnik (E2A)",
        "vychozi_rozsah": "do 1000 V AC / 1500 V DC v objektech třídy A",
    },
    "vedouci": {
        "nazev": "Vedoucí elektrotechnik (E2A)",
        "vychozi_rozsah": "do 1000 V AC / 1500 V DC v objektech třídy A",
    },
    "pouceni": {
        "nazev": "Osoba poučená",
        "vychozi_rozsah": "obsluha jednoduchých elektrických zařízení nízkého napětí v rozsahu poučení",
    },
}

DEFAULT_CHAIRPERSON = "Václav Šercl (1001)"
DEFAULT_VERIFY_BASE_URL = "https://akademie.polarita.cz/overeni"
# Abeceda bez písmen I, L, O, U pro jednoznačné ruční čtení ověřovacích kódů.
CROCKFORD_B32 = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"
VERDICT_VALUES = {"PROSPĚL", "NEPROSPĚL"}
PASSING_SCORE_PCT = 80.0
SCORE_PCT_TOLERANCE = 0.05
_ORAL_NEGATIVE_RE = re.compile(
    r"\b(?:neprospel\w*|nevyhovel\w*|nesplnil\w*|nezpusobil\w*|nedostatecn\w*|nedokonc\w*|fail\w*|ne)\b"
)
_ORAL_POSITIVE_RE = re.compile(r"\b(?:prospel\w*|vyhovel\w*|splnil\w*|pass\w*)\b")

# Parametry QR kódu pro úroveň opravy chyb M (verze 1 až 10):
# (velikost_strany, [(počet_bloků, datových_bajtů_v_bloku), ...], ec_bajtů_na_blok, zbytkové_bity, souřadnice_zarovnání)
_QR_SPEC_M: list[tuple[int, list[tuple[int, int]], int, int, list[int]]] = [
    (21, [(1, 16)], 10, 0, []),
    (25, [(1, 28)], 16, 7, [6, 18]),
    (29, [(1, 44)], 26, 7, [6, 22]),
    (33, [(2, 32)], 18, 7, [6, 26]),
    (37, [(2, 43)], 24, 7, [6, 30]),
    (41, [(4, 27)], 16, 7, [6, 34]),
    (45, [(4, 31)], 18, 0, [6, 22, 38]),
    (49, [(2, 38), (2, 39)], 22, 0, [6, 24, 42]),
    (53, [(3, 36), (2, 37)], 22, 0, [6, 26, 46]),
    (57, [(4, 43), (1, 44)], 26, 0, [6, 28, 50]),
]


class DocumentValidationError(ValueError):
    """Chyba deterministického ověření podkladů dokladu Akademie."""


def _require_non_empty_str(data: Mapping[str, Any], key: str) -> str:
    value = data.get(key)
    if not isinstance(value, str) or not value.strip():
        raise DocumentValidationError(f"Chybí povinné textové pole '{key}'.")
    return value.strip()


def _optional_str(data: Mapping[str, Any], key: str) -> str | None:
    value = data.get(key)
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def parse_iso_date(value: Any, field_name: str) -> date:
    """Převede řetězec YYYY-MM-DD (nebo ISO datetime) na datum."""
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if not isinstance(value, str) or not value.strip():
        raise DocumentValidationError(f"Pole '{field_name}' musí obsahovat platné datum YYYY-MM-DD.")
    raw = value.strip().split("T", 1)[0]
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", raw):
        raise DocumentValidationError(f"Pole '{field_name}' nemá formát YYYY-MM-DD: {value!r}.")
    try:
        return date.fromisoformat(raw)
    except ValueError as err:
        raise DocumentValidationError(f"Neplatné datum v poli '{field_name}': {value!r}.") from err


def add_three_years(exam_date: date) -> date:
    """Přičte přesně 3 roky se zachováním konce února pro přestupný den."""
    try:
        return exam_date.replace(year=exam_date.year + 3)
    except ValueError:
        return exam_date.replace(year=exam_date.year + 3, day=28)


def generate_verification_code(cislo_osvedceni: str, provedeno: str) -> str:
    """Vytvoří deterministický alfanumerický ověřovací kód tvaru POL-AK-XXXX-XXXX-XXXX."""
    doc_no = str(cislo_osvedceni).strip()
    if not doc_no:
        raise DocumentValidationError("Nelze vytvořit ověřovací kód bez čísla dokladu.")
    exam_day = parse_iso_date(provedeno, "provedeno").isoformat()
    digest = hashlib.sha256(f"{doc_no}|{exam_day}".encode("utf-8")).digest()
    number = int.from_bytes(digest[:8], "big")
    chars = []
    for _ in range(12):
        chars.append(CROCKFORD_B32[number & 0x1F])
        number >>= 5
    token = "".join(reversed(chars))
    return f"POL-AK-{token[0:4]}-{token[4:8]}-{token[8:12]}"


def verify_verification_code(cislo_osvedceni: str, provedeno: str, code: str) -> bool:
    """Ověří, zda zadaný ověřovací kód odpovídá deterministickému výpočtu."""
    expected = generate_verification_code(cislo_osvedceni, provedeno)
    return hmac.compare_digest(expected, str(code).strip().upper())


def _normalize_person_identity(label: str) -> str:
    """Normalizuje jméno člena komise pro kontrolu jedinečnosti."""
    collapsed = re.sub(r"\s+", " ", label.strip().casefold())
    without_badge = re.sub(r"\s*\([^)]*\)\s*$", "", collapsed).strip()
    return without_badge or collapsed


def _strip_diacritics_lower(text: str) -> str:
    decomposed = unicodedata.normalize("NFKD", text)
    return "".join(ch for ch in decomposed if not unicodedata.combining(ch)).casefold()


def _normalize_verdict(value: Any) -> str:
    raw = str(value or "").strip()
    if not raw:
        raise DocumentValidationError("Chybí povinný celkový výrok ('celkovy_vyrok').")
    folded = _strip_diacritics_lower(raw)
    if folded == "prospel":
        return "PROSPĚL"
    if folded == "neprospel":
        return "NEPROSPĚL"
    raise DocumentValidationError(f"Neplatný celkový výrok '{raw}'. Povoleno: PROSPĚL, NEPROSPĚL.")


def _classify_oral_result(ustni_vysledek: str | None, ustni_hodnoceni: str | None) -> str:
    vysledek = ustni_vysledek.strip() if isinstance(ustni_vysledek, str) and ustni_vysledek.strip() else None
    hodnoceni = ustni_hodnoceni.strip() if isinstance(ustni_hodnoceni, str) and ustni_hodnoceni.strip() else None
    if vysledek is None and hodnoceni is None:
        return "incomplete"
    for text in (vysledek, hodnoceni):
        if text is not None and _ORAL_NEGATIVE_RE.search(_strip_diacritics_lower(text)):
            return "failed"
    primary = vysledek if vysledek is not None else hodnoceni
    assert primary is not None
    if _ORAL_POSITIVE_RE.search(_strip_diacritics_lower(primary)):
        return "passed"
    return "incomplete"


def _is_authorized_examiner(examiner: str, authorized_people: Sequence[str]) -> bool:
    examiner_norm = _normalize_person_identity(examiner)
    allowed = {
        _normalize_person_identity(person)
        for person in authorized_people
        if person and person.strip()
    }
    return bool(examiner_norm) and examiner_norm in allowed


_INVALID_PERSON_TOKENS = frozenset({"none", "null", "nil", "nan", "n/a", "undefined", "-", "—", "--"})
_ORAL_ITEM_PASS_RE = re.compile(r"\b(vyhovel|prospel|splneno|vyhovujici|ano|pass|passed|ok)\b")
_ORAL_ITEM_FAIL_RE = re.compile(r"\b(nevyhovel|neprospel|nesplneno|nevyhovujici|ne|fail|failed)\b")
_ORAL_NOT_HELD_RE = re.compile(r"\b(?:nekon\w*|neprob\w*|nepripust\w*|nevykon\w*|neabsolv\w*)\b")
_TERM_DATE_IN_CODE_RE = re.compile(r"(20\d{2}-\d{2}-\d{2})")
MIN_WRITTEN_QUESTIONS_COMMISSION = 10
MIN_RETEST_GAP_DAYS = 15


def _clean_commission_member(value: Any, field_label: str) -> str:
    if not isinstance(value, str):
        raise DocumentValidationError(
            f"Člen komise '{field_label}' musí být neprázdný text (zjištěno {value!r})."
        )
    cleaned = value.strip()
    if not cleaned or cleaned.casefold() in _INVALID_PERSON_TOKENS:
        raise DocumentValidationError(
            f"Člen komise '{field_label}' nesmí být prázdný ani zástupná hodnota ({value!r})."
        )
    return cleaned


def _extract_commission(payload: Mapping[str, Any]) -> tuple[str, str, str]:
    raw_list = payload.get("komise")
    if raw_list is not None:
        if not isinstance(raw_list, Sequence) or isinstance(raw_list, (str, bytes)) or len(raw_list) != 3:
            raise DocumentValidationError("Pole 'komise' musí obsahovat přesně 3 odlišné členy.")
        predseda = _clean_commission_member(raw_list[0], "komise[0]")
        clen_1 = _clean_commission_member(raw_list[1], "komise[1]")
        clen_2 = _clean_commission_member(raw_list[2], "komise[2]")
    else:
        if "predseda" in payload:
            predseda = _clean_commission_member(payload.get("predseda"), "predseda")
        else:
            predseda = DEFAULT_CHAIRPERSON
        clen_1 = _clean_commission_member(payload.get("clen_1"), "clen_1")
        clen_2 = _clean_commission_member(payload.get("clen_2"), "clen_2")
    members = [predseda, clen_1, clen_2]
    identities = [_normalize_person_identity(m) for m in members]
    if len(set(identities)) != 3:
        raise DocumentValidationError("Všichni 3 členové zkušební komise musí být odlišné osoby.")
    return predseda, clen_1, clen_2


def _parse_oral_item_verdict(raw_eval: Any, field_label: str) -> bool:
    if isinstance(raw_eval, bool):
        return raw_eval
    if isinstance(raw_eval, str):
        folded = _strip_diacritics_lower(raw_eval.strip())
        if not folded or folded in _INVALID_PERSON_TOKENS:
            raise DocumentValidationError(f"Chybí jednoznačné hodnocení v '{field_label}'.")
        if _ORAL_ITEM_FAIL_RE.search(folded):
            return False
        if _ORAL_ITEM_PASS_RE.search(folded):
            return True
    raise DocumentValidationError(
        f"Hodnocení ústní položky '{field_label}' musí být jednoznačně vyhověl/nevyhověl nebo bool (zjištěno {raw_eval!r})."
    )


_ORAL_FRACTION_RE = re.compile(r"(?<![\d/-])(?<!\d\.)(\d{1,3})\s*/\s*(\d{1,3})(?![\d/-]|\.\d)")
_ORAL_PERCENT_RE = re.compile(r"(?<![\d.,-])(\d{1,3}(?:[.,]\d{1,2})?)\s*%")


def _extract_oral_scores_from_text(*texts: str | None) -> list[tuple[str, float]]:
    """Vytáhne všechny zlomky (např. '3/5') a procenta (např. '60 %') z textového hodnocení ústní části."""
    found: list[tuple[str, float]] = []
    for raw in texts:
        if not isinstance(raw, str) or not raw.strip():
            continue
        for m_frac in _ORAL_FRACTION_RE.finditer(raw):
            num = int(m_frac.group(1))
            den = int(m_frac.group(2))
            if den > 0 and num <= den:
                found.append((f"{num}/{den}", (num / den) * 100.0))
        for m_pct in _ORAL_PERCENT_RE.finditer(raw):
            val = float(m_pct.group(1).replace(",", "."))
            if 0.0 <= val <= 100.0:
                found.append((f"{m_pct.group(1)} %", val))
    return found


def _validate_oral_section(
    payload: Mapping[str, Any],
    *,
    require_okruhy: bool = True,
) -> dict[str, Any]:
    """Ověří ústní okruhy a vypočte poměr vyhovujících ústních odpovědí (>= 80 %)."""
    okruhy = payload.get("ustni_okruhy")
    normalized_okruhy: list[Any] = []
    rated_passed = 0
    rated_total = 0

    if okruhy is None:
        if require_okruhy:
            raise DocumentValidationError("Pro protokol komise musí být vyplněn neprázdný seznam 'ustni_okruhy'.")
    else:
        if not isinstance(okruhy, list) or (require_okruhy and not okruhy):
            raise DocumentValidationError("Pro protokol komise musí být vyplněn neprázdný seznam 'ustni_okruhy'.")

        for idx, item in enumerate(okruhy, start=1):
            if isinstance(item, str):
                text = item.strip()
                if not text or text.casefold() in _INVALID_PERSON_TOKENS:
                    raise DocumentValidationError(f"Ústní okruh č. {idx} v 'ustni_okruhy' nesmí být prázdný.")
                normalized_okruhy.append(text)
            elif isinstance(item, Mapping):
                raw_topic = item.get("okruh")
                if raw_topic is None:
                    raw_topic = item.get("otazka")
                if raw_topic is None:
                    raw_topic = item.get("tema")
                if not isinstance(raw_topic, str) or not raw_topic.strip() or raw_topic.strip().casefold() in _INVALID_PERSON_TOKENS:
                    raise DocumentValidationError(f"Ústní okruh č. {idx} v 'ustni_okruhy' musí mít neprázdný text okruhu/otázky.")
                topic_clean = raw_topic.strip()

                raw_eval = None
                for eval_key in ("vyhovel", "prospel", "spravne", "hodnoceni", "vysledek"):
                    if eval_key in item and item.get(eval_key) is not None:
                        raw_eval = item.get(eval_key)
                        break
                if raw_eval is None:
                    raise DocumentValidationError(
                        f"Ústní okruh č. {idx} ('{topic_clean}') postrádá jednoznačné hodnocení (vyhověl / nevyhověl)."
                    )
                passed = _parse_oral_item_verdict(raw_eval, f"ustni_okruhy[{idx}]")
                rated_total += 1
                if passed:
                    rated_passed += 1
                normalized_okruhy.append(
                    {
                        "okruh": topic_clean,
                        "vyhovel": passed,
                        "hodnoceni": "Vyhověl" if passed else "Nevyhověl",
                    }
                )
            else:
                raise DocumentValidationError(
                    f"Položka č. {idx} v 'ustni_okruhy' musí být neprázdný text nebo objekt s 'okruh' a hodnocením."
                )

    raw_oral_answers = payload.get("ustni_odpovedi")
    if raw_oral_answers is not None:
        if not isinstance(raw_oral_answers, list) or not raw_oral_answers:
            raise DocumentValidationError("Pole 'ustni_odpovedi' musí být neprázdný seznam hodnocení ústních otázek.")
        ans_passed = 0
        for idx, ans in enumerate(raw_oral_answers, start=1):
            if isinstance(ans, Mapping):
                ev = None
                for k in ("vyhovel", "prospel", "spravne", "hodnoceni", "vysledek"):
                    if k in ans and ans.get(k) is not None:
                        ev = ans.get(k)
                        break
                if _parse_oral_item_verdict(ev, f"ustni_odpovedi[{idx}]"):
                    ans_passed += 1
            else:
                if _parse_oral_item_verdict(ans, f"ustni_odpovedi[{idx}]"):
                    ans_passed += 1
        ans_total = len(raw_oral_answers)
        if rated_total > 0 and (ans_passed != rated_passed or ans_total != rated_total):
            raise DocumentValidationError(
                f"Rozpor mezi 'ustni_okruhy' ({rated_passed}/{rated_total}) a 'ustni_odpovedi' ({ans_passed}/{ans_total})."
            )
        rated_passed = ans_passed
        rated_total = ans_total

    raw_passed = payload.get("ustni_vyhovujici", payload.get("ustni_spravne"))
    raw_total = payload.get("ustni_celkem", payload.get("ustni_otazek"))
    if (raw_passed is None) != (raw_total is None):
        raise DocumentValidationError("Pole 'ustni_vyhovujici' a 'ustni_celkem' musí být zadána společně.")
    if raw_passed is not None and raw_total is not None:
        exp_passed = _parse_non_negative_int(raw_passed, "ustni_vyhovujici", allow_zero=True)
        exp_total = _parse_non_negative_int(raw_total, "ustni_celkem", allow_zero=False)
        if exp_passed > exp_total:
            raise DocumentValidationError(
                f"Počet vyhovujících ústních odpovědí ({exp_passed}) nesmí překročit celkový počet ({exp_total})."
            )
        if rated_total > 0 and (exp_passed != rated_passed or exp_total != rated_total):
            raise DocumentValidationError(
                f"Rozpor mezi počty ústní zkoušky ({exp_passed}/{exp_total}) a vyhodnocenými položkami ({rated_passed}/{rated_total})."
            )
        rated_passed = exp_passed
        rated_total = exp_total

    oral_pct: int | float | None = None
    if rated_total > 0:
        oral_pct = _normalize_number((rated_passed / rated_total) * 100.0)

    manual_oral_pct: int | float | None = None
    if payload.get("ustni_skore_pct") is not None:
        manual_oral_pct = _parse_score_pct(payload.get("ustni_skore_pct"), "ustni_skore_pct")
        if oral_pct is not None and abs(float(manual_oral_pct) - float(oral_pct)) > SCORE_PCT_TOLERANCE:
            raise DocumentValidationError(
                f"Rozporné pole 'ustni_skore_pct' ({manual_oral_pct} %) vůči vypočtenému ústnímu výsledku "
                f"{rated_passed}/{rated_total} ({oral_pct} %)."
            )
        if oral_pct is None:
            oral_pct = manual_oral_pct

    return {
        "ustni_okruhy": normalized_okruhy,
        "ustni_vyhovujici": rated_passed if rated_total > 0 else None,
        "ustni_celkem": rated_total if rated_total > 0 else None,
        "ustni_skore_pct": oral_pct,
    }


def _validate_retest_cooldown(payload: Mapping[str, Any], exam_date: date) -> dict[str, Any]:
    """Ověří povinný minimální odstup 15 dnů po předchozím neúspěšném pokusu zkoušky."""
    fail_dates: list[date] = []
    for key in (
        "predchozi_neuspech_datum",
        "posledni_neuspech_datum",
        "previous_fail_date",
        "last_failed_exam_date",
    ):
        raw_val = payload.get(key)
        if raw_val is not None and str(raw_val).strip():
            fail_dates.append(parse_iso_date(raw_val, key))

    for list_key in ("predchozi_pokusy", "previous_attempts"):
        raw_attempts = payload.get(list_key)
        if raw_attempts is None:
            continue
        if not isinstance(raw_attempts, Sequence) or isinstance(raw_attempts, (str, bytes)):
            raise DocumentValidationError(f"Pole '{list_key}' musí být seznam předchozích pokusů.")
        for idx, entry in enumerate(raw_attempts, start=1):
            if isinstance(entry, (str, date, datetime)):
                fail_dates.append(parse_iso_date(entry, f"{list_key}[{idx}]"))
            elif isinstance(entry, Mapping):
                raw_dt = (
                    entry.get("datum")
                    or entry.get("provedeno")
                    or entry.get("exam_date")
                    or entry.get("date")
                )
                if raw_dt is None or not str(raw_dt).strip():
                    raise DocumentValidationError(f"Položka {idx} v '{list_key}' musí obsahovat datum zkoušky.")
                parsed_dt = parse_iso_date(raw_dt, f"{list_key}[{idx}].datum")
                is_failed = True
                for res_key in ("celkovy_vyrok", "vysledek", "vyrok", "status", "prospel", "passed"):
                    if res_key in entry and entry.get(res_key) is not None:
                        val = entry.get(res_key)
                        if isinstance(val, bool):
                            is_failed = not val
                        else:
                            folded = _strip_diacritics_lower(str(val).strip())
                            if folded in {"prospel", "passed", "pass", "vyhovel", "ok", "true", "ano"}:
                                is_failed = False
                            elif folded in {"neprospel", "failed", "fail", "nevyhovel", "false", "ne"}:
                                is_failed = True
                        break
                if is_failed:
                    fail_dates.append(parsed_dt)
            else:
                raise DocumentValidationError(
                    f"Položka {idx} v '{list_key}' musí být datum YYYY-MM-DD nebo objekt s datem a výsledkem."
                )

    if not fail_dates:
        return {}

    latest_fail: date | None = None
    for prev_fail in fail_dates:
        gap_days = (exam_date - prev_fail).days
        if gap_days < 0:
            raise DocumentValidationError(
                f"Datum předchozího neúspěchu ({prev_fail.isoformat()}) nesmí být pozdější než datum zkoušky ({exam_date.isoformat()})."
            )
        if gap_days < MIN_RETEST_GAP_DAYS:
            raise DocumentValidationError(
                f"Opakovanou zkoušku lze vykonat nejdříve po uplynutí {MIN_RETEST_GAP_DAYS} dnů od předchozího neúspěchu "
                f"(neúspěch {prev_fail.isoformat()}, nová zkouška {exam_date.isoformat()}, odstup {gap_days} dnů < {MIN_RETEST_GAP_DAYS} dnů)."
            )
        if latest_fail is None or prev_fail > latest_fail:
            latest_fail = prev_fail

    assert latest_fail is not None
    return {
        "predchozi_neuspech_datum": latest_fail.isoformat(),
        "odstup_opakovani_dnu": (exam_date - latest_fail).days,
    }


def _resolve_issue_and_reprint_dates(
    payload: Mapping[str, Any],
    exam_date: date,
) -> tuple[date, date | None, date]:
    """Vyhodnotí datum prvního vydání, případný dotisk a očekávané datum tříleté platnosti."""
    raw_vydani = payload.get("datum_vydani")
    raw_prvni = payload.get("datum_prvniho_vydani")
    parsed_vydani = parse_iso_date(raw_vydani, "datum_vydani") if (raw_vydani is not None and str(raw_vydani).strip()) else None
    parsed_prvni = parse_iso_date(raw_prvni, "datum_prvniho_vydani") if (raw_prvni is not None and str(raw_prvni).strip()) else None
    if parsed_vydani is not None and parsed_prvni is not None and parsed_vydani != parsed_prvni:
        raise DocumentValidationError(
            f"Rozpor mezi 'datum_vydani' ({parsed_vydani.isoformat()}) a 'datum_prvniho_vydani' ({parsed_prvni.isoformat()})."
        )

    raw_dotisk = payload.get("datum_dotisku")
    reprint_date = parse_iso_date(raw_dotisk, "datum_dotisku") if (raw_dotisk is not None and str(raw_dotisk).strip()) else None
    is_reprint_flag = bool(payload.get("je_dotisk"))
    if reprint_date is not None or is_reprint_flag:
        if parsed_prvni is None and parsed_vydani is None:
            raise DocumentValidationError(
                "Dotisk dokladu vyžaduje doložení původního data prvního vydání ('datum_prvniho_vydani' nebo 'datum_vydani'), "
                "aby se tříletá platnost neposunula zpět na datum zkoušky oproti originálu."
            )
        if is_reprint_flag and reprint_date is None:
            raise DocumentValidationError("Při dotisku ('je_dotisk=true') musí být vyplněno 'datum_dotisku'.")

    issue_date = parsed_prvni or parsed_vydani or exam_date
    if issue_date < exam_date:
        raise DocumentValidationError(
            f"Datum vydání dokladu ({issue_date.isoformat()}) nesmí předcházet datu zkoušky ({exam_date.isoformat()})."
        )

    if reprint_date is not None and reprint_date < issue_date:
        raise DocumentValidationError(
            f"Datum dotisku ({reprint_date.isoformat()}) nesmí předcházet datu prvního vydání ({issue_date.isoformat()})."
        )

    # Tříletá platnost se odvozuje od data prvního vydání (výchozí rovno datu zkoušky); dotisk ji NIKDY neposouvá.
    expected_expiry = add_three_years(issue_date)
    return issue_date, reprint_date, expected_expiry


def _validate_exam_date_against_term(
    payload: Mapping[str, Any],
    exam_date: date,
    arch_meta: Mapping[str, Any],
) -> dict[str, str]:
    """Ověří shodu data 'provedeno' proti datu zkušebního termínu (včetně případného schváleného posunu)."""
    term_code = (
        arch_meta.get("termin_kod")
        or _optional_str(payload, "termin_kod")
        or _optional_str(payload, "term_id")
        or _optional_str(payload, "term_code")
    )
    manifest = payload.get("arch_manifest") if isinstance(payload.get("arch_manifest"), Mapping) else None

    explicit_term_date_raw = (
        payload.get("termin_datum")
        or payload.get("term_date")
        or payload.get("planovane_datum")
        or (manifest.get("term_date") if manifest else None)
    )
    approved_reschedule_raw = (
        payload.get("schvaleny_posun_datum")
        or payload.get("termin_posun_datum")
    )

    code_date: date | None = None
    if term_code:
        m_code_date = _TERM_DATE_IN_CODE_RE.search(str(term_code))
        if m_code_date:
            code_date = parse_iso_date(m_code_date.group(1), "termin_kod")

    explicit_term_date: date | None = (
        parse_iso_date(explicit_term_date_raw, "termin_datum") if explicit_term_date_raw is not None else None
    )
    reschedule_date: date | None = (
        parse_iso_date(approved_reschedule_raw, "schvaleny_posun_datum") if approved_reschedule_raw is not None else None
    )

    if code_date is not None and explicit_term_date is not None and reschedule_date is None and code_date != explicit_term_date:
        raise DocumentValidationError(
            f"Datum v kódu termínu '{term_code}' ({code_date.isoformat()}) neodpovídá poli 'termin_datum' ({explicit_term_date.isoformat()})."
        )

    expected_term_date = reschedule_date or explicit_term_date or code_date
    if expected_term_date is not None and exam_date != expected_term_date:
        raise DocumentValidationError(
            f"Datum skutečného konání zkoušky 'provedeno' ({exam_date.isoformat()}) neodpovídá datu zkušebního termínu "
            f"({expected_term_date.isoformat()}{', kód ' + str(term_code) if term_code else ''}). "
            "Bez schváleného posunu termínu nelze protokol vystavit."
        )

    out: dict[str, str] = {}
    if term_code:
        out["termin_kod"] = str(term_code)
    if expected_term_date is not None:
        out["termin_datum"] = expected_term_date.isoformat()
    if reschedule_date is not None:
        out["schvaleny_posun_datum"] = reschedule_date.isoformat()
    return out


def _parse_bool_flag(value: Any, field_name: str) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        norm = value.strip().upper()
        if norm in {"ANO", "YES", "TRUE", "1"}:
            return True
        if norm in {"NE", "NO", "FALSE", "0"}:
            return False
    raise DocumentValidationError(f"Předpoklad '{field_name}' musí být zadán jako ANO/NE nebo bool.")


def _parse_score_pct(value: Any, field_name: str = "skore_pct") -> float | int:
    if isinstance(value, bool) or value is None:
        raise DocumentValidationError(f"Chybí platný výsledek testu '{field_name}'.")
    try:
        score = float(value)
    except (TypeError, ValueError) as err:
        raise DocumentValidationError(f"Neplatná hodnota '{field_name}': {value!r}.") from err
    if score < 0 or score > 100:
        raise DocumentValidationError(f"Hodnota '{field_name}' musí být v rozsahu 0 až 100 (zjištěno {score}).")
    return int(score) if score.is_integer() else round(score, 2)


def _normalize_number(value: float) -> int | float:
    rounded = round(value, 2)
    return int(round(rounded)) if abs(rounded - round(rounded)) < 1e-9 else rounded


def _parse_non_negative_float(value: Any, field_name: str, *, allow_zero: bool = True) -> int | float:
    if isinstance(value, bool) or value is None:
        raise DocumentValidationError(f"Neplatná číselná hodnota v poli '{field_name}': {value!r}.")
    try:
        parsed = float(value)
    except (TypeError, ValueError) as err:
        raise DocumentValidationError(f"Neplatná číselná hodnota v poli '{field_name}': {value!r}.") from err
    if (allow_zero and parsed < 0) or (not allow_zero and parsed <= 0):
        op = ">= 0" if allow_zero else "> 0"
        raise DocumentValidationError(f"Pole '{field_name}' musí být {op} (zjištěno {parsed}).")
    return _normalize_number(parsed)


def _parse_non_negative_int(value: Any, field_name: str, *, allow_zero: bool = True) -> int:
    if isinstance(value, bool) or value is None:
        raise DocumentValidationError(f"Neplatné celé číslo v poli '{field_name}': {value!r}.")
    try:
        parsed_float = float(value)
    except (TypeError, ValueError) as err:
        raise DocumentValidationError(f"Neplatné celé číslo v poli '{field_name}': {value!r}.") from err
    if not parsed_float.is_integer():
        raise DocumentValidationError(f"Pole '{field_name}' musí být celé číslo (zjištěno {value!r}).")
    parsed = int(parsed_float)
    if (allow_zero and parsed < 0) or (not allow_zero and parsed <= 0):
        op = ">= 0" if allow_zero else "> 0"
        raise DocumentValidationError(f"Pole '{field_name}' musí být {op} (zjištěno {parsed}).")
    return parsed


def _parse_positive_weight(value: Any, field_name: str) -> float:
    if isinstance(value, bool) or value is None:
        raise DocumentValidationError(f"Neplatná váha otázky v poli '{field_name}': {value!r}.")
    try:
        parsed = float(value)
    except (TypeError, ValueError) as err:
        raise DocumentValidationError(f"Neplatná váha otázky v poli '{field_name}': {value!r}.") from err
    if parsed <= 0 or parsed != parsed or parsed == float("inf"):
        raise DocumentValidationError(f"Váha otázky v poli '{field_name}' musí být kladné konečné číslo (zjištěno {value!r}).")
    return round(parsed, 4)


EXPECTED_OFFLINE_QUESTION_COUNT: dict[str, int] = {
    "elektrotechnik": 20,
    "vedouci": 25,
}
COURSE_CODE_BY_DRUH: dict[str, str] = {
    "elektrotechnik": "AKAD-E2A-ELEKTRO",
    "vedouci": "AKAD-E2A-VEDOUCI",
}


def _normalize_arch_variant(raw: str | None) -> str | None:
    if raw is None:
        return None
    val = str(raw).strip().upper()
    if not val:
        return None
    if val in {"A", "VARIANT_A", "ARCH_A"}:
        return "A"
    if val in {"B", "VARIANT_B", "ARCH_B"}:
        return "B"
    raise DocumentValidationError(
        f"Neplatná varianta zkušebního archu '{raw}'. Povolena je výhradně varianta 'A' nebo 'B'."
    )


def _extract_arch_weights(
    payload: Mapping[str, Any],
    *,
    template_kind: str = "osvedceni",
    druh: str | None = None,
) -> tuple[list[float] | None, dict[str, Any]]:
    """Načte explicitní váhy otázek a vazbu na konkrétní variantu a verzi zkušebního archu."""
    arch_meta: dict[str, Any] = {}
    for meta_key in (
        "arch_verze",
        "arch_id",
        "arch_varianta",
        "arch_varianta_hash",
        "arch_manifest_sha256",
        "manifest_sha256",
        "arch_klic_sha256",
        "termin_kod",
        "term_id",
        "term_code",
    ):
        val = _optional_str(payload, meta_key)
        if val is not None:
            if meta_key in ("term_id", "term_code"):
                arch_meta.setdefault("termin_kod", val)
            else:
                arch_meta[meta_key] = val

    selected_variant = _normalize_arch_variant(arch_meta.get("arch_varianta"))
    if selected_variant is not None:
        arch_meta["arch_varianta"] = selected_variant

    if (
        "arch_manifest_sha256" in arch_meta
        and "manifest_sha256" in arch_meta
        and arch_meta["arch_manifest_sha256"] != arch_meta["manifest_sha256"]
    ):
        raise DocumentValidationError(
            "Otisk 'arch_manifest_sha256' neodpovídá poli 'manifest_sha256'."
        )

    weights: list[float] | None = None
    raw_weights = None
    raw_weights_key = ""
    for w_key in ("arch_vahy", "otazky_vahy", "vahy_otazek"):
        if payload.get(w_key) is not None:
            raw_weights = payload.get(w_key)
            raw_weights_key = w_key
            break

    if raw_weights is not None:
        if isinstance(raw_weights, Mapping):
            if not raw_weights:
                raise DocumentValidationError(f"Pole '{raw_weights_key}' nesmí být prázdné.")
            weights = [_parse_positive_weight(v, f"{raw_weights_key}[{k}]") for k, v in raw_weights.items()]
        elif isinstance(raw_weights, Sequence) and not isinstance(raw_weights, (str, bytes)):
            if not raw_weights:
                raise DocumentValidationError(f"Pole '{raw_weights_key}' nesmí být prázdné.")
            weights = [_parse_positive_weight(v, f"{raw_weights_key}[{idx}]") for idx, v in enumerate(raw_weights)]
        else:
            raise DocumentValidationError(f"Pole '{raw_weights_key}' musí být seznam nebo mapa kladných vah otázek.")

    manifest = payload.get("arch_manifest")
    if manifest is not None:
        if not isinstance(manifest, Mapping):
            raise DocumentValidationError("Pole 'arch_manifest' musí být JSON objekt.")
        manifest_sha = _optional_str(manifest, "manifest_sha256")
        if manifest_sha:
            for sha_key in ("arch_manifest_sha256", "manifest_sha256"):
                if sha_key in arch_meta and arch_meta[sha_key] != manifest_sha:
                    raise DocumentValidationError(
                        f"Otisk '{sha_key}' neodpovídá otisku připojeného 'arch_manifest'."
                    )
            arch_meta["arch_manifest_sha256"] = manifest_sha

        manifest_course = _optional_str(manifest, "course_code")
        if manifest_course and druh in COURSE_CODE_BY_DRUH:
            if manifest_course.upper() != COURSE_CODE_BY_DRUH[druh]:
                raise DocumentValidationError(
                    f"Manifest archu patří ke kurzu '{manifest_course}', nikoli ke stupni '{druh}' "
                    f"(očekáváno '{COURSE_CODE_BY_DRUH[druh]}')."
                )

        term_code = arch_meta.get("termin_kod")
        manifest_terms = manifest.get("term_codes")
        if term_code and isinstance(manifest_terms, Sequence) and not isinstance(manifest_terms, (str, bytes)) and manifest_terms:
            allowed_terms = {str(t).strip() for t in manifest_terms if str(t).strip()}
            if term_code not in allowed_terms:
                raise DocumentValidationError(
                    f"Termín '{term_code}' není uveden v připojeném manifestu zkušebního archu ({sorted(allowed_terms)})."
                )

        manifest_variant = _normalize_arch_variant(_optional_str(manifest, "varianta"))
        if selected_variant is not None and manifest_variant is not None and selected_variant != manifest_variant:
            raise DocumentValidationError(
                f"Varianta archu '{selected_variant}' neodpovídá variantě v manifestu ('{manifest_variant}')."
            )
        effective_variant = selected_variant or manifest_variant

        has_var_a = isinstance(manifest.get("variant_a"), list)
        has_var_b = isinstance(manifest.get("variant_b"), list)
        rows = None
        expected_variant_hash: str | None = None

        if has_var_a or has_var_b:
            if effective_variant is None:
                raise DocumentValidationError(
                    "Pro protokol komise s manifestem zkušebních archů je povinný explicitní výběr varianty "
                    "('arch_varianta': 'A' nebo 'B'). Bez volby varianty nelze doklad vystavit."
                )
            if effective_variant == "A":
                if not has_var_a:
                    raise DocumentValidationError("Připojený manifest neobsahuje seznam otázek pro variantu 'A'.")
                rows = manifest["variant_a"]
                expected_variant_hash = _optional_str(manifest, "variant_a_hash")
            else:
                if not has_var_b:
                    raise DocumentValidationError("Připojený manifest neobsahuje seznam otázek pro variantu 'B'.")
                rows = manifest["variant_b"]
                expected_variant_hash = _optional_str(manifest, "variant_b_hash")
            arch_meta["arch_varianta"] = effective_variant
        elif isinstance(manifest.get("otazky"), list):
            if template_kind in {"protokol", "osvedceni"} and effective_variant is None:
                raise DocumentValidationError(
                    "Pro komisionální doklad s manifestem zkušebního archu je povinný explicitní výběr varianty ('arch_varianta': 'A' nebo 'B')."
                )
            rows = manifest["otazky"]
            if effective_variant is not None:
                arch_meta["arch_varianta"] = effective_variant
        else:
            raise DocumentValidationError(
                "Připojený 'arch_manifest' neobsahuje platný seznam otázek ('variant_a'/'variant_b' ani 'otazky')."
            )

        if not rows:
            raise DocumentValidationError("Manifest zkušebního archu neobsahuje žádné otázky.")

        if expected_variant_hash:
            for vh_key in ("arch_varianta_hash", "arch_klic_sha256"):
                if vh_key in arch_meta and arch_meta[vh_key] != expected_variant_hash:
                    raise DocumentValidationError(
                        f"Otisk varianty '{vh_key}' neodpovídá variantě {arch_meta.get('arch_varianta')} v manifestu."
                    )
            arch_meta["arch_varianta_hash"] = expected_variant_hash

        manifest_weights = [
            _parse_positive_weight(
                item.get("weight", item.get("vaha", item.get("maxmark", 1.0)))
                if isinstance(item, Mapping)
                else 1.0,
                f"arch_manifest[{idx}].weight",
            )
            for idx, item in enumerate(rows)
        ]
        if weights is not None and (
            len(weights) != len(manifest_weights)
            or any(abs(a - b) > 1e-6 for a, b in zip(weights, manifest_weights))
        ):
            raise DocumentValidationError("Předané váhy otázek neodpovídají manifestu zkušebního archu.")
        weights = manifest_weights
    elif template_kind in {"protokol", "osvedceni"}:
        has_manifest_ref = any(
            k in arch_meta for k in ("arch_manifest_sha256", "manifest_sha256", "arch_klic_sha256", "termin_kod")
        )
        if has_manifest_ref and selected_variant is None:
            raise DocumentValidationError(
                "Pro komisionální doklad s odkazem na manifest nebo termín je povinný explicitní výběr varianty "
                "('arch_varianta': 'A' nebo 'B')."
            )

    return weights, arch_meta


def _extract_arch_answers(
    payload: Mapping[str, Any],
    weights: list[float] | None,
) -> tuple[int, int, int | float, int | float, list[float]] | None:
    """Vyhodnotí konkrétní odpovědní arch ('arch_odpovedi' / 'vyhodnoceni_otazek') proti vahám otázek."""
    raw_answers = payload.get("arch_odpovedi")
    raw_key = "arch_odpovedi"
    if raw_answers is None and payload.get("vyhodnoceni_otazek") is not None:
        raw_answers = payload.get("vyhodnoceni_otazek")
        raw_key = "vyhodnoceni_otazek"
    if raw_answers is None:
        return None
    if not isinstance(raw_answers, Sequence) or isinstance(raw_answers, (str, bytes)) or not raw_answers:
        raise DocumentValidationError(f"Pole '{raw_key}' musí být neprázdný seznam vyhodnocených otázek archu.")
    if weights is not None and len(raw_answers) != len(weights):
        raise DocumentValidationError(
            f"Počet položek v '{raw_key}' ({len(raw_answers)}) neodpovídá počtu vah archu ({len(weights)})."
        )

    effective_weights: list[float] = []
    correct_count = 0
    achieved_points = 0.0
    for idx, entry in enumerate(raw_answers):
        w_expected = weights[idx] if weights is not None else None
        if isinstance(entry, bool):
            is_correct = entry
            w_val = w_expected if w_expected is not None else 1.0
            earned = w_val if is_correct else 0.0
        elif isinstance(entry, Mapping):
            raw_flag = entry.get("spravne")
            if raw_flag is None:
                raw_flag = entry.get("correct")
            is_correct = _parse_bool_flag(raw_flag, f"{raw_key}[{idx}].spravne")
            raw_w = entry.get("vaha", entry.get("weight", entry.get("maxmark")))
            if raw_w is not None:
                w_val = _parse_positive_weight(raw_w, f"{raw_key}[{idx}].vaha")
                if w_expected is not None and abs(w_val - w_expected) > 1e-6:
                    raise DocumentValidationError(
                        f"Váha položky {idx + 1} v '{raw_key}' ({w_val}) neodpovídá váze archu ({w_expected})."
                    )
            else:
                w_val = w_expected if w_expected is not None else 1.0
            earned = w_val if is_correct else 0.0
            if entry.get("body") is not None:
                given_pts = _parse_non_negative_float(entry.get("body"), f"{raw_key}[{idx}].body", allow_zero=True)
                if abs(float(given_pts) - earned) > 1e-6:
                    raise DocumentValidationError(
                        f"Body položky {idx + 1} v '{raw_key}' ({given_pts}) neodpovídají vyhodnocení "
                        f"({'správně' if is_correct else 'špatně'}, očekáváno {_normalize_number(earned)})."
                    )
        else:
            raise DocumentValidationError(
                f"Položka {idx + 1} v '{raw_key}' musí být bool nebo objekt s polem 'spravne'."
            )
        effective_weights.append(w_val)
        if is_correct:
            correct_count += 1
            achieved_points += earned

    total_count = len(effective_weights)
    max_points = _normalize_number(sum(effective_weights))
    achieved_norm = _normalize_number(achieved_points)
    return correct_count, total_count, achieved_norm, max_points, effective_weights


def _is_weighted_score_achievable(weights: Sequence[float], correct_count: int, points_achieved: float) -> tuple[bool, float, float]:
    """Ověří, zda lze z daných vah archu dosáhnout přesně 'points_achieved' při 'correct_count' správných odpovědích."""
    n = len(weights)
    sorted_w = sorted(weights)
    min_pts = round(sum(sorted_w[:correct_count]), 4) if correct_count > 0 else 0.0
    max_pts = round(sum(sorted_w[n - correct_count :]), 4) if correct_count > 0 else 0.0
    if points_achieved < min_pts - 1e-6 or points_achieved > max_pts + 1e-6:
        return False, min_pts, max_pts
    if correct_count == 0:
        return abs(points_achieved) <= 1e-6, min_pts, max_pts
    if correct_count == n:
        return abs(points_achieved - max_pts) <= 1e-6, min_pts, max_pts
    # Přesná kontrola dosažitelnosti součtu podmnožiny pro běžné délky archů (<= 100 otázek).
    if n <= 100:
        scaled_target = int(round(points_achieved * 100))
        scaled_weights = [int(round(w * 100)) for w in weights]
        reachable: list[set[int]] = [set() for _ in range(correct_count + 1)]
        reachable[0].add(0)
        for sw in scaled_weights:
            for cnt in range(correct_count - 1, -1, -1):
                if not reachable[cnt]:
                    continue
                nxt = reachable[cnt + 1]
                for prev_sum in reachable[cnt]:
                    cand = prev_sum + sw
                    if cand <= scaled_target + 1:
                        nxt.add(cand)
        if scaled_target not in reachable[correct_count]:
            return False, min_pts, max_pts
    return True, min_pts, max_pts


def _resolve_written_score(
    payload: Mapping[str, Any],
    *,
    template_kind: str = "osvedceni",
    druh: str | None = None,
    require_examiner_proof: bool = False,
) -> dict[str, Any]:
    """Vypočte a striktně ověří výsledek písemného testu vázaný na konkrétní arch a jeho váhy."""
    raw_achieved = payload.get("pisemna_body_dosazene")
    if raw_achieved is None and "body_dosazene" in payload:
        raw_achieved = payload.get("body_dosazene")
    raw_max = payload.get("pisemna_body_max")
    if raw_max is None and "body_max" in payload:
        raw_max = payload.get("body_max")

    raw_correct = payload.get("spravne_odpovedi")
    if raw_correct is None and "spravne" in payload:
        raw_correct = payload.get("spravne")
    raw_total = payload.get("celkem_otazek")
    if raw_total is None and "celkem" in payload:
        raw_total = payload.get("celkem")

    if (raw_achieved is None) != (raw_max is None):
        raise DocumentValidationError(
            "Pole 'pisemna_body_dosazene' a 'pisemna_body_max' musí být zadána společně."
        )
    if (raw_correct is None) != (raw_total is None):
        raise DocumentValidationError(
            "Pole 'spravne_odpovedi' a 'celkem_otazek' musí být zadána společně."
        )

    points_achieved: int | float | None = None
    points_max: int | float | None = None
    if raw_achieved is not None and raw_max is not None:
        points_achieved = _parse_non_negative_float(raw_achieved, "pisemna_body_dosazene", allow_zero=True)
        points_max = _parse_non_negative_float(raw_max, "pisemna_body_max", allow_zero=False)
        if float(points_achieved) > float(points_max):
            raise DocumentValidationError(
                f"Dosažené body ({points_achieved}) nesmí překročit maximum bodů ({points_max})."
            )

    correct_count: int | None = None
    total_count: int | None = None
    if raw_correct is not None and raw_total is not None:
        correct_count = _parse_non_negative_int(raw_correct, "spravne_odpovedi", allow_zero=True)
        total_count = _parse_non_negative_int(raw_total, "celkem_otazek", allow_zero=False)
        if correct_count > total_count:
            raise DocumentValidationError(
                f"Počet správných odpovědí ({correct_count}) nesmí překročit celkový počet otázek ({total_count})."
            )

    weights, arch_meta = _extract_arch_weights(payload, template_kind=template_kind, druh=druh)
    sheet_eval = _extract_arch_answers(payload, weights)
    if sheet_eval is not None:
        s_correct, s_total, s_points, s_max, s_weights = sheet_eval
        if correct_count is not None and (correct_count != s_correct or total_count != s_total):
            raise DocumentValidationError(
                f"Zadaný počet správných odpovědí ({correct_count}/{total_count}) neodpovídá "
                f"vyhodnocení konkrétního archu ({s_correct}/{s_total})."
            )
        if points_achieved is not None and (
            abs(float(points_achieved) - float(s_points)) > 1e-6
            or abs(float(points_max or 0) - float(s_max)) > 1e-6
        ):
            raise DocumentValidationError(
                f"Zadané body ({points_achieved}/{points_max}) neodpovídají vyhodnocení "
                f"konkrétního archu ({s_points}/{s_max})."
            )
        correct_count = s_correct
        total_count = s_total
        points_achieved = s_points
        points_max = s_max
        weights = s_weights

    manual_scores: list[tuple[str, float | int]] = []
    if payload.get("skore_pct") is not None:
        manual_scores.append(("skore_pct", _parse_score_pct(payload.get("skore_pct"), "skore_pct")))
    if payload.get("pisemna_skore_pct") is not None:
        manual_scores.append(
            ("pisemna_skore_pct", _parse_score_pct(payload.get("pisemna_skore_pct"), "pisemna_skore_pct"))
        )
    if len(manual_scores) == 2 and abs(float(manual_scores[0][1]) - float(manual_scores[1][1])) > SCORE_PCT_TOLERANCE:
        raise DocumentValidationError(
            f"Rozporná procentní pole 'skore_pct' ({manual_scores[0][1]} %) a "
            f"'pisemna_skore_pct' ({manual_scores[1][1]} %)."
        )

    has_counts = (points_achieved is not None and points_max is not None) or (
        correct_count is not None and total_count is not None
    )
    if not has_counts:
        if (
            template_kind == "protokol"
            or (template_kind == "osvedceni" and require_examiner_proof)
            or weights is not None
            or bool(payload.get("vyzadovat_pocty"))
        ):
            doc_label = "Osvědčení" if template_kind == "osvedceni" else "Protokol komise"
            raise DocumentValidationError(
                f"{doc_label} vyžaduje konkrétní počty ze zkušebního archu "
                "('spravne_odpovedi'/'celkem_otazek', 'pisemna_body_dosazene'/'pisemna_body_max' nebo 'arch_odpovedi'); "
                "samotné procento bez počtů nelze přijmout."
            )
        if not manual_scores:
            raise DocumentValidationError(
                "Chybí platný výsledek testu ('pisemna_body_dosazene'/'pisemna_body_max', "
                "'spravne_odpovedi'/'celkem_otazek' nebo 'skore_pct')."
            )
        effective_pct: int | float = manual_scores[0][1]
        return {
            "skore_pct": effective_pct,
            "pisemna_skore_pct": effective_pct,
            **arch_meta,
        }

    arch_rezim = "jednobodovy"
    if weights is not None:
        arch_total = len(weights)
        arch_max = _normalize_number(sum(weights))
        if total_count is not None and total_count != arch_total:
            raise DocumentValidationError(
                f"Celkový počet otázek ({total_count}) neodpovídá zkušebnímu archu ({arch_total} otázek)."
            )
        if points_max is not None and abs(float(points_max) - float(arch_max)) > 1e-6:
            raise DocumentValidationError(
                f"Maximum bodů ({points_max}) neodpovídá součtu vah zkušebního archu ({arch_max} bodů)."
            )
        total_count = arch_total
        points_max = arch_max
        is_unit_weight = all(abs(w - 1.0) <= 1e-9 for w in weights)
        if is_unit_weight:
            arch_rezim = "jednobodovy"
            if points_achieved is not None and correct_count is not None:
                if abs(float(points_achieved) - float(correct_count)) > 1e-9:
                    raise DocumentValidationError(
                        f"Rozporný výsledek jednobodového archu: dosažené body ({points_achieved}/{points_max}) "
                        f"neodpovídají počtu správných odpovědí ({correct_count}/{total_count})."
                    )
            elif points_achieved is not None:
                if not float(points_achieved).is_integer():
                    raise DocumentValidationError(
                        f"Jednobodový arch vyžaduje celočíselné body (zjištěno {points_achieved})."
                    )
                correct_count = int(points_achieved)
            else:
                assert correct_count is not None
                points_achieved = correct_count
        else:
            arch_rezim = "vazeny"
            if points_achieved is None:
                raise DocumentValidationError(
                    "Pro vážený zkušební arch je nutné doložit dosažené body ('pisemna_body_dosazene') "
                    "nebo konkrétní vyhodnocení otázek ('arch_odpovedi')."
                )
            if correct_count is not None:
                achievable, min_pts, max_pts = _is_weighted_score_achievable(
                    weights, correct_count, float(points_achieved)
                )
                if not achievable:
                    raise DocumentValidationError(
                        f"Rozporný výsledek váženého archu: pro {correct_count}/{total_count} správných odpovědí "
                        f"nelze z vah archu dosáhnout {points_achieved}/{points_max} bodů "
                        f"(přípustný rozsah pro {correct_count} správných odpovědí: "
                        f"{_normalize_number(min_pts)} až {_normalize_number(max_pts)} bodů)."
                    )
    else:
        # Výchozí arch Akademie Polarita: jednobodové otázky (1 bod za každou správnou odpověď).
        arch_rezim = "jednobodovy"
        if points_achieved is not None and points_max is not None and correct_count is not None and total_count is not None:
            if abs(float(points_achieved) - float(correct_count)) > 1e-9 or abs(float(points_max) - float(total_count)) > 1e-9:
                raise DocumentValidationError(
                    f"Rozporný výsledek jednobodového archu: zadané body ({points_achieved}/{points_max}) "
                    f"neodpovídají počtu správných odpovědí ({correct_count}/{total_count}). "
                    "Vážený test vyžaduje explicitní váhy otázek archu ('arch_vahy' nebo 'arch_odpovedi')."
                )
        elif points_achieved is not None and points_max is not None:
            if not float(points_achieved).is_integer() or not float(points_max).is_integer():
                raise DocumentValidationError(
                    f"Jednobodový arch vyžaduje celočíselné počty bodů a otázek (zjištěno {points_achieved}/{points_max}). "
                    "Pro vážený test doložte 'arch_vahy' nebo 'arch_odpovedi'."
                )
            correct_count = int(points_achieved)
            total_count = int(points_max)
        else:
            assert correct_count is not None and total_count is not None
            points_achieved = correct_count
            points_max = total_count

        has_paper_sheet_ref = any(
            k in arch_meta
            for k in ("arch_varianta", "arch_manifest_sha256", "manifest_sha256", "arch_klic_sha256", "termin_kod")
        )
        if (
            template_kind in {"protokol", "osvedceni"}
            and has_paper_sheet_ref
            and druh in EXPECTED_OFFLINE_QUESTION_COUNT
            and total_count is not None
            and total_count != EXPECTED_OFFLINE_QUESTION_COUNT[druh]
        ):
            expected_q = EXPECTED_OFFLINE_QUESTION_COUNT[druh]
            raise DocumentValidationError(
                f"Celkový počet otázek ({total_count}) neodpovídá zkušebnímu archu termínu pro '{druh}' "
                f"({expected_q} otázek). Nelze vystavit komisionální doklad proti odlišnému počtu otázek."
            )

    if template_kind in {"protokol", "osvedceni"} and total_count is not None and total_count < MIN_WRITTEN_QUESTIONS_COMMISSION:
        raise DocumentValidationError(
            f"Písemná část komisionální zkoušky musí obsahovat alespoň {MIN_WRITTEN_QUESTIONS_COMMISSION} otázek "
            f"(zjištěno {total_count})."
        )

    assert points_achieved is not None and points_max is not None
    computed_pct = (float(points_achieved) / float(points_max)) * 100.0
    basis_label = (
        f"{points_achieved}/{points_max} bodů ({arch_rezim} arch)"
        if correct_count is None
        else f"{points_achieved}/{points_max} bodů, {correct_count}/{total_count} správných odpovědí ({arch_rezim} arch)"
    )

    normalized_pct = _normalize_number(computed_pct)
    for field_name, manual_val in manual_scores:
        if abs(float(manual_val) - computed_pct) > SCORE_PCT_TOLERANCE:
            raise DocumentValidationError(
                f"Rozporný výsledek písemného testu: zadané '{field_name}' ({manual_val} %) "
                f"neodpovídá vypočtenému výsledku {normalized_pct} % ({basis_label}). "
                "Vydání dokladu je zablokováno."
            )
    effective_pct = normalized_pct

    resolved: dict[str, Any] = {
        "skore_pct": effective_pct,
        "pisemna_skore_pct": effective_pct,
        "pisemna_body_dosazene": points_achieved,
        "pisemna_body_max": points_max,
        "arch_rezim": arch_rezim,
        **arch_meta,
    }
    if correct_count is not None and total_count is not None:
        resolved["spravne_odpovedi"] = correct_count
        resolved["celkem_otazek"] = total_count
        resolved["pisemna_spravne_pct"] = _normalize_number((float(correct_count) / float(total_count)) * 100.0)
    if weights is not None:
        resolved["arch_vahy"] = [_normalize_number(w) for w in weights]
    return resolved


# --- Čistý QR kodér v Pythonu 3 stdlib (GF(256), úroveň M, verze 1..10) -----------------------

def _gf_tables() -> tuple[list[int], list[int]]:
    exp = [0] * 512
    log = [0] * 256
    x = 1
    for i in range(255):
        exp[i] = x
        log[x] = i
        x <<= 1
        if x & 0x100:
            x ^= 0x11D
    for i in range(255, 512):
        exp[i] = exp[i - 255]
    return exp, log


_GF_EXP, _GF_LOG = _gf_tables()


def _gf_mul(a: int, b: int) -> int:
    return 0 if a == 0 or b == 0 else _GF_EXP[_GF_LOG[a] + _GF_LOG[b]]


def _rs_generator(ec_count: int) -> list[int]:
    poly = [1]
    for i in range(ec_count):
        factor = [1, _GF_EXP[i]]
        nxt = [0] * (len(poly) + 1)
        for p_idx, p_val in enumerate(poly):
            for f_idx, f_val in enumerate(factor):
                nxt[p_idx + f_idx] ^= _gf_mul(p_val, f_val)
        poly = nxt
    return poly


def _rs_encode(data: list[int], ec_count: int) -> list[int]:
    gen = _rs_generator(ec_count)
    res = list(data) + [0] * ec_count
    for i in range(len(data)):
        coef = res[i]
        if coef != 0:
            for j in range(1, len(gen)):
                res[i + j] ^= _gf_mul(gen[j], coef)
    return res[len(data):]


def _bch_format_bits(mask: int) -> int:
    # Úroveň M má 2bitový indikátor 0b00.
    data = mask & 0x07
    val = data << 10
    for i in range(14, 9, -1):
        if val & (1 << i):
            val ^= 0x537 << (i - 10)
    return ((data << 10) | val) ^ 0x5412


def _bch_version_bits(version: int) -> int:
    val = version << 12
    for i in range(17, 11, -1):
        if val & (1 << i):
            val ^= 0x1F25 << (i - 12)
    return (version << 12) | val


def _encode_qr_matrix(payload: str) -> list[list[bool]]:
    raw = payload.encode("utf-8")
    selected: tuple[int, int, list[tuple[int, int]], int, int, list[int]] | None = None
    for idx, spec in enumerate(_QR_SPEC_M, start=1):
        size, blocks, ec_len, rem_bits, align = spec
        data_cap = sum(cnt * k for cnt, k in blocks)
        header_bits = 4 + (8 if idx < 10 else 16)
        if header_bits + len(raw) * 8 <= data_cap * 8:
            selected = (idx, size, blocks, ec_len, rem_bits, align)
            break
    if selected is None:
        raise ValueError("Text pro QR kód překračuje kapacitu verze 10 (EC M).")

    version, size, blocks, ec_len, rem_bits, align = selected
    data_cap = sum(cnt * k for cnt, k in blocks)

    bits: list[int] = []

    def push_bits(val: int, length: int) -> None:
        for shift in range(length - 1, -1, -1):
            bits.append((val >> shift) & 1)

    push_bits(0b0100, 4)  # Byte mode
    push_bits(len(raw), 8 if version < 10 else 16)
    for byte in raw:
        push_bits(byte, 8)
    for _ in range(min(4, data_cap * 8 - len(bits))):
        bits.append(0)
    while len(bits) % 8 != 0:
        bits.append(0)

    codewords = [sum(bits[i + b] << (7 - b) for b in range(8)) for i in range(0, len(bits), 8)]
    pad_bytes = (0xEC, 0x11)
    while len(codewords) < data_cap:
        codewords.append(pad_bytes[(len(codewords) - len(bits) // 8) % 2])

    data_blocks: list[list[int]] = []
    ec_blocks: list[list[int]] = []
    offset = 0
    for count, block_len in blocks:
        for _ in range(count):
            blk = codewords[offset:offset + block_len]
            offset += block_len
            data_blocks.append(blk)
            ec_blocks.append(_rs_encode(blk, ec_len))

    stream_bits: list[int] = []
    for col in range(max(len(b) for b in data_blocks)):
        for blk in data_blocks:
            if col < len(blk):
                for s in range(7, -1, -1):
                    stream_bits.append((blk[col] >> s) & 1)
    for col in range(ec_len):
        for blk in ec_blocks:
            for s in range(7, -1, -1):
                stream_bits.append((blk[col] >> s) & 1)
    stream_bits.extend([0] * rem_bits)

    grid: list[list[bool | None]] = [[None] * size for _ in range(size)]
    reserved: list[list[bool]] = [[False] * size for _ in range(size)]

    def set_func(r: int, c: int, dark: bool) -> None:
        grid[r][c] = dark
        reserved[r][c] = True

    def place_finder(top: int, left: int) -> None:
        for dr in range(-1, 8):
            for dc in range(-1, 8):
                r, c = top + dr, left + dc
                if 0 <= r < size and 0 <= c < size:
                    in_outer = 0 <= dr <= 6 and 0 <= dc <= 6
                    dark = in_outer and (
                        dr in (0, 6) or dc in (0, 6) or (2 <= dr <= 4 and 2 <= dc <= 4)
                    )
                    set_func(r, c, dark)

    place_finder(0, 0)
    place_finder(0, size - 7)
    place_finder(size - 7, 0)

    for ar in align:
        for ac in align:
            if (ar == 6 and ac == 6) or (ar == 6 and ac == size - 7) or (ar == size - 7 and ac == 6):
                continue
            for dr in range(-2, 3):
                for dc in range(-2, 3):
                    dark = max(abs(dr), abs(dc)) != 1
                    set_func(ar + dr, ac + dc, dark)

    for i in range(8, size - 8):
        set_func(6, i, i % 2 == 0)
        set_func(i, 6, i % 2 == 0)
    set_func(size - 8, 8, True)

    for i in range(9):
        if i != 6:
            reserved[8][i] = True
            reserved[i][8] = True
    for i in range(8):
        reserved[8][size - 1 - i] = True
        reserved[size - 1 - i][8] = True

    if version >= 7:
        vbits = _bch_version_bits(version)
        for i in range(18):
            dark = bool((vbits >> i) & 1)
            r, c = i // 3, size - 11 + (i % 3)
            set_func(r, c, dark)
            set_func(c, r, dark)

    bit_idx = 0
    col = size - 1
    upward = True
    while col > 0:
        if col == 6:
            col -= 1
        row_range = range(size - 1, -1, -1) if upward else range(size)
        for row in row_range:
            for dc in (0, -1):
                c = col + dc
                if not reserved[row][c]:
                    grid[row][c] = bool(stream_bits[bit_idx]) if bit_idx < len(stream_bits) else False
                    bit_idx += 1
        upward = not upward
        col -= 2

    mask_fns = [
        lambda r, c: (r + c) % 2 == 0,
        lambda r, c: r % 2 == 0,
        lambda r, c: c % 3 == 0,
        lambda r, c: (r + c) % 3 == 0,
        lambda r, c: (r // 2 + c // 3) % 2 == 0,
        lambda r, c: ((r * c) % 2 + (r * c) % 3) == 0,
        lambda r, c: (((r * c) % 2) + ((r * c) % 3)) % 2 == 0,
        lambda r, c: (((r + c) % 2) + ((r * c) % 3)) % 2 == 0,
    ]

    best_matrix: list[list[bool]] | None = None
    best_penalty = 10**9

    fmt_copy_1 = [
        (8, 0), (8, 1), (8, 2), (8, 3), (8, 4), (8, 5), (8, 7), (8, 8),
        (7, 8), (5, 8), (4, 8), (3, 8), (2, 8), (1, 8), (0, 8),
    ]
    fmt_copy_2 = [(size - 1 - i, 8) for i in range(7)] + [(8, size - 8 + i) for i in range(8)]

    for mask_id, mask_fn in enumerate(mask_fns):
        cand: list[list[bool]] = [
            [
                (bool(grid[r][c]) ^ mask_fn(r, c)) if not reserved[r][c] else bool(grid[r][c])
                for c in range(size)
            ]
            for r in range(size)
        ]
        fbits = _bch_format_bits(mask_id)
        for i in range(15):
            # Specifikace QR kódu: bit 14 (MSB) patří na (8, 0) a (size-1, 8), bit 0 (LSB) na (0, 8) a (8, size-1).
            dark = bool((fbits >> (14 - i)) & 1)
            r1, c1 = fmt_copy_1[i]
            r2, c2 = fmt_copy_2[i]
            cand[r1][c1] = dark
            cand[r2][c2] = dark

        penalty = _qr_penalty(cand)
        if penalty < best_penalty:
            best_penalty = penalty
            best_matrix = cand

    assert best_matrix is not None
    return best_matrix


def _qr_penalty(matrix: list[list[bool]]) -> int:
    n = len(matrix)
    penalty = 0
    for line in matrix:
        run = 1
        for i in range(1, n):
            if line[i] == line[i - 1]:
                run += 1
            else:
                if run >= 5:
                    penalty += 3 + (run - 5)
                run = 1
        if run >= 5:
            penalty += 3 + (run - 5)
    for c in range(n):
        run = 1
        for r in range(1, n):
            if matrix[r][c] == matrix[r - 1][c]:
                run += 1
            else:
                if run >= 5:
                    penalty += 3 + (run - 5)
                run = 1
        if run >= 5:
            penalty += 3 + (run - 5)
    for r in range(n - 1):
        for c in range(n - 1):
            v = matrix[r][c]
            if v == matrix[r][c + 1] == matrix[r + 1][c] == matrix[r + 1][c + 1]:
                penalty += 3
    p1 = (True, False, True, True, True, False, True, False, False, False, False)
    p2 = (False, False, False, False, True, False, True, True, True, False, True)
    for r in range(n):
        for c in range(n - 10):
            seg = tuple(matrix[r][c:c + 11])
            if seg == p1 or seg == p2:
                penalty += 40
            col_seg = tuple(matrix[c + k][r] for k in range(11))
            if col_seg == p1 or col_seg == p2:
                penalty += 40
    dark_count = sum(1 for row in matrix for cell in row if cell)
    pct = (dark_count * 100) // (n * n)
    penalty += min(abs(pct - 50) // 5, abs(pct - 45) // 5) * 10
    return penalty


def _render_qr_svg(matrix: list[list[bool]], quiet_zone: int = 4) -> str:
    n = len(matrix)
    total = n + 2 * quiet_zone
    paths: list[str] = []
    for r, row in enumerate(matrix):
        c = 0
        while c < n:
            if row[c]:
                start = c
                while c < n and row[c]:
                    c += 1
                paths.append(f"M{start + quiet_zone},{r + quiet_zone}h{c - start}v1h-{c - start}z")
            else:
                c += 1
    d_attr = "".join(paths)
    return (
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {total} {total}" '
        f'shape-rendering="crispEdges">'
        f'<rect width="{total}" height="{total}" fill="#ffffff"/>'
        f'<path d="{d_attr}" fill="#0f172a"/>'
        f"</svg>"
    )


def generate_qr_svg(
    payload: str,
    output_path: str | Path | None = None,
    *,
    prefer_qrencode: bool = True,
) -> str:
    """Vygeneruje čisté SVG QR kódu (přes ``qrencode``, jinak vestavěným QR kodérem)."""
    text = str(payload).strip()
    if not text:
        raise DocumentValidationError("Obsah QR kódu nesmí být prázdný.")
    svg: str | None = None
    qrencode_bin = shutil.which("qrencode") if prefer_qrencode else None
    if qrencode_bin:
        done = subprocess.run(
            [qrencode_bin, "-t", "SVG", "-m", "4", "-l", "M", "-o", "-", text],
            capture_output=True,
            text=True,
            timeout=15,
        )
        if done.returncode == 0 and "<svg" in done.stdout:
            svg = done.stdout
    if svg is None:
        svg = _render_qr_svg(_encode_qr_matrix(text))
    if output_path is not None:
        target = Path(output_path)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(svg, encoding="utf-8")
    return svg


# --- Sestavení a deterministické ověření kontextu ----------------------------------------------

def _infer_kind(template_kind: str | None, druh: str) -> str:
    if template_kind is not None:
        if template_kind not in {"osvedceni", "protokol", "zapis"}:
            raise DocumentValidationError(f"Neznámý typ šablony: {template_kind!r}.")
        return template_kind
    return "zapis" if druh == "pouceni" else "osvedceni"


def build_document_context(
    payload: Mapping[str, Any],
    *,
    template_kind: str | None = None,
    qr_svg_path: str | Path | None = None,
    include_qr_svg: bool = True,
    require_examiner_proof: bool = False,
) -> dict[str, Any]:
    """Ověří všechna povinná pole a vrátí normalizovaný JSON kontext pro šablony Typst."""
    if not isinstance(payload, Mapping):
        raise DocumentValidationError("Vstupní podklady musí být JSON objekt.")

    druh = _optional_str(payload, "druh")
    if druh is None:
        if template_kind == "zapis":
            druh = "pouceni"
        else:
            raise DocumentValidationError("Chybí povinné pole 'druh' (elektrotechnik | vedouci | pouceni).")
    if druh not in DRUH_CONFIG:
        raise DocumentValidationError(
            f"Neplatný stupeň způsobilosti '{druh}'. Povoleno: elektrotechnik, vedouci, pouceni."
        )

    kind = _infer_kind(template_kind, druh)
    if druh == "pouceni" and kind in {"osvedceni", "protokol"}:
        raise DocumentValidationError("Pro stupeň 'pouceni' lze použít výhradně šablonu zapis_pouceni.typ.")
    if druh in {"elektrotechnik", "vedouci"} and kind == "zapis":
        raise DocumentValidationError(
            "Šablona zapis_pouceni.typ je určena pouze pro stupeň 'pouceni', nikoli pro elektrotechnik/vedouci."
        )

    spis = _require_non_empty_str(payload, "spis")
    jmeno = _require_non_empty_str(payload, "jmeno")
    prijmeni = _require_non_empty_str(payload, "prijmeni")
    ucastnik_kod = _require_non_empty_str(payload, "ucastnik_kod")

    exam_date = parse_iso_date(payload.get("provedeno"), "provedeno")
    provedeno_iso = exam_date.isoformat()
    issue_date, reprint_date, expected_expiry = _resolve_issue_and_reprint_dates(payload, exam_date)

    retest_info: dict[str, Any] = {}
    if kind in {"protokol", "osvedceni"}:
        retest_info = _validate_retest_cooldown(payload, exam_date)

    score_info = _resolve_written_score(
        payload,
        template_kind=kind,
        druh=druh,
        require_examiner_proof=require_examiner_proof,
    )
    term_date_info = _validate_exam_date_against_term(payload, exam_date, score_info)
    skore_pct = score_info["skore_pct"]
    druh_cfg = DRUH_CONFIG[druh]
    druh_nazev = _optional_str(payload, "druh_nazev") or druh_cfg["nazev"]
    rozsah_napeti = _optional_str(payload, "rozsah_napeti") or druh_cfg["vychozi_rozsah"]

    ctx: dict[str, Any] = {
        "druh": druh,
        "druh_nazev": druh_nazev,
        "rozsah_napeti": rozsah_napeti,
        "spis": spis,
        "jmeno": jmeno,
        "prijmeni": prijmeni,
        "ucastnik_kod": ucastnik_kod,
        "provedeno": provedeno_iso,
        "datum_vydani": issue_date.isoformat(),
        "datum_prvniho_vydani": issue_date.isoformat(),
        "skore_pct": skore_pct,
        "pisemna_skore_pct": score_info["pisemna_skore_pct"],
        "podepsano_qes": bool(payload.get("podepsano_qes", False)),
        "misto_zkousky": _optional_str(payload, "misto_zkousky") or "Praha · Elektro Akademie Polarita",
    }
    if "pisemna_spravne_pct" in score_info:
        ctx["pisemna_spravne_pct"] = score_info["pisemna_spravne_pct"]
    if reprint_date is not None:
        ctx["datum_dotisku"] = reprint_date.isoformat()
        ctx["je_dotisk"] = True
    for rk, rv in retest_info.items():
        ctx[rk] = rv
    for score_key in (
        "pisemna_body_dosazene",
        "pisemna_body_max",
        "spravne_odpovedi",
        "celkem_otazek",
        "arch_rezim",
        "arch_vahy",
        "arch_verze",
        "arch_id",
        "arch_varianta",
        "arch_varianta_hash",
        "arch_manifest_sha256",
        "manifest_sha256",
        "arch_klic_sha256",
        "termin_kod",
    ):
        if score_key in score_info:
            ctx[score_key] = score_info[score_key]
    for tk, tv in term_date_info.items():
        ctx[tk] = tv
    for opt_key in (
        "titul_pred",
        "titul_za",
        "datum_narozeni",
        "pracovni_zarazeni",
        "rozsah_cinnosti",
        "kurz",
        "doklad_vzdelani",
        "delka_praxe",
        "lekar_posudek",
    ):
        opt_val = _optional_str(payload, opt_key)
        if opt_val is not None:
            ctx[opt_key] = opt_val
    if "datum_narozeni" in ctx:
        ctx["datum_narozeni"] = parse_iso_date(ctx["datum_narozeni"], "datum_narozeni").isoformat()

    primary_doc_no: str
    overil_komisar = _optional_str(payload, "overil_komisar")
    if kind == "osvedceni":
        cislo_osvedceni = _require_non_empty_str(payload, "cislo_osvedceni")
        ctx["cislo_osvedceni"] = cislo_osvedceni
        primary_doc_no = cislo_osvedceni
        predseda, clen_1, clen_2 = _extract_commission(payload)
        ctx["predseda"] = predseda
        ctx["clen_1"] = clen_1
        ctx["clen_2"] = clen_2
        if overil_komisar is not None:
            if not _is_authorized_examiner(overil_komisar, (predseda, clen_1, clen_2)):
                raise DocumentValidationError(
                    f"Hodnotitel '{overil_komisar}' není pověřeným členem zkušební komise."
                )
            ctx["overil_komisar"] = overil_komisar

        raw_oral_vysledek = _optional_str(payload, "ustni_vysledek")
        raw_oral_hodnoceni = _optional_str(payload, "ustni_hodnoceni")
        has_explicit_okruhy = "ustni_okruhy" in payload and payload.get("ustni_okruhy") is not None
        oral_section = _validate_oral_section(payload, require_okruhy=has_explicit_okruhy)
        if oral_section["ustni_okruhy"]:
            ctx["ustni_okruhy"] = oral_section["ustni_okruhy"]
        if oral_section["ustni_vyhovujici"] is not None and oral_section["ustni_celkem"] is not None:
            ctx["ustni_vyhovujici"] = oral_section["ustni_vyhovujici"]
            ctx["ustni_celkem"] = oral_section["ustni_celkem"]
        if oral_section["ustni_skore_pct"] is not None:
            ctx["ustni_skore_pct"] = oral_section["ustni_skore_pct"]

        if require_examiner_proof and raw_oral_vysledek is None and raw_oral_hodnoceni is None and oral_section["ustni_skore_pct"] is None:
            raise DocumentValidationError(
                "Pro osvědčení o odborné způsobilosti musí být doloženo ústní hodnocení ('ustni_vysledek' nebo 'ustni_hodnoceni')."
            )
        effective_oral = raw_oral_vysledek or raw_oral_hodnoceni or "Prospěl"
        ctx["ustni_vysledek"] = effective_oral
        if raw_oral_hodnoceni is not None:
            ctx["ustni_hodnoceni"] = raw_oral_hodnoceni

        oral_pct = oral_section["ustni_skore_pct"]
        text_oral_scores = _extract_oral_scores_from_text(raw_oral_vysledek, raw_oral_hodnoceni)
        for label_txt, txt_pct in text_oral_scores:
            if oral_pct is not None and abs(txt_pct - float(oral_pct)) > SCORE_PCT_TOLERANCE:
                raise DocumentValidationError(
                    f"Rozporný údaj '{label_txt}' ({_normalize_number(txt_pct)} %) v textovém hodnocení ústní části "
                    f"vůči doloženému ústnímu výsledku ({oral_pct} %)."
                )
            if txt_pct < PASSING_SCORE_PCT:
                raise DocumentValidationError(
                    f"Rozporný výsledek ústní části zkoušky pro osvědčení: textové hodnocení obsahuje '{label_txt}' "
                    f"({_normalize_number(txt_pct)} % < {PASSING_SCORE_PCT:.0f} %); nelze vydat osvědčení ani přes 'Prospěl'."
                )
        if oral_pct is not None and float(oral_pct) < PASSING_SCORE_PCT:
            detail_str = (
                f"{oral_section['ustni_vyhovujici']}/{oral_section['ustni_celkem']} ({oral_pct} %)"
                if oral_section["ustni_vyhovujici"] is not None
                else f"{oral_pct} %"
            )
            raise DocumentValidationError(
                f"Rozporný výsledek ústní části zkoušky pro osvědčení: {detail_str} nesplňuje povinnou hranici "
                f"{PASSING_SCORE_PCT:.0f} %; nelze vydat osvědčení ani při textovém hodnocení 'Prospěl'."
            )
        if require_examiner_proof and oral_pct is None and not text_oral_scores:
            raise DocumentValidationError(
                "V přísném režimu nelze vystavit osvědčení pouze na základě slovního 'Prospěl' bez doloženého "
                "ústního skóre nebo počtu vyhovujících ústních odpovědí ('ustni_vyhovujici'/'ustni_celkem', "
                "'ustni_okruhy' s hodnocením nebo 'ustni_skore_pct')."
            )

        nesplnene_osv: list[str] = []
        chybejici_osv: list[str] = []
        written_count_pct = score_info.get("pisemna_spravne_pct")
        if float(skore_pct) < PASSING_SCORE_PCT:
            nesplnene_osv.append("pisemny_test")
        elif written_count_pct is not None and float(written_count_pct) < PASSING_SCORE_PCT:
            nesplnene_osv.append(
                f"pisemny_test_spravne_odpovedi ({score_info.get('spravne_odpovedi')}/{score_info.get('celkem_otazek')} = {written_count_pct} % < {PASSING_SCORE_PCT:.0f} %)"
            )
        for pre_key in ("predpoklad_vzdelani", "predpoklad_praxe", "predpoklad_zdravotni"):
            if pre_key in payload and payload.get(pre_key) is not None:
                if not _parse_bool_flag(payload.get(pre_key), pre_key):
                    nesplnene_osv.append(pre_key)
        oral_status = _classify_oral_result(raw_oral_vysledek or effective_oral, raw_oral_hodnoceni)
        if oral_status == "failed":
            nesplnene_osv.append("ustni_cast")
        elif oral_status == "incomplete":
            chybejici_osv.append("ustni_hodnoceni")
        if "celkovy_vyrok" in payload and _optional_str(payload, "celkovy_vyrok") is not None:
            if _normalize_verdict(payload.get("celkovy_vyrok")) != "PROSPĚL":
                nesplnene_osv.append("celkovy_vyrok")
        if overil_komisar is None and (require_examiner_proof or "overil_komisar" in payload):
            chybejici_osv.append("overil_komisar")
        if nesplnene_osv or chybejici_osv:
            reasons: list[str] = []
            if nesplnene_osv:
                reasons.append("nesplněné podmínky: " + ", ".join(nesplnene_osv))
            if chybejici_osv:
                reasons.append("chybějící podklady komise: " + ", ".join(chybejici_osv))
            raise DocumentValidationError(
                f"Nelze vystavit osvědčení o odborné způsobilosti ({'; '.join(reasons)})."
            )

        platnost_raw = payload.get("platnost_do")
        if platnost_raw is None:
            ctx["platnost_do"] = expected_expiry.isoformat()
        else:
            parsed_expiry = parse_iso_date(platnost_raw, "platnost_do")
            if parsed_expiry != expected_expiry:
                anchor_label = "datum_vydani" if issue_date != exam_date else "provedeno"
                raise DocumentValidationError(
                    f"Pole 'platnost_do' ({parsed_expiry.isoformat()}) musí být přesně +3 roky od '{anchor_label}' ({expected_expiry.isoformat()})."
                )
            ctx["platnost_do"] = parsed_expiry.isoformat()
    elif kind == "protokol":
        cislo_protokolu = _require_non_empty_str(payload, "cislo_protokolu")
        cislo_osvedceni = _optional_str(payload, "cislo_osvedceni")
        ctx["cislo_protokolu"] = cislo_protokolu
        if cislo_osvedceni is not None:
            ctx["cislo_osvedceni"] = cislo_osvedceni
        primary_doc_no = cislo_osvedceni or cislo_protokolu

        predseda, clen_1, clen_2 = _extract_commission(payload)
        ctx["predseda"] = predseda
        ctx["clen_1"] = clen_1
        ctx["clen_2"] = clen_2
        if overil_komisar is not None:
            if not _is_authorized_examiner(overil_komisar, (predseda, clen_1, clen_2)):
                raise DocumentValidationError(
                    f"Hodnotitel '{overil_komisar}' není pověřeným členem zkušební komise."
                )
            ctx["overil_komisar"] = overil_komisar

        ctx["predpoklad_vzdelani"] = _parse_bool_flag(payload.get("predpoklad_vzdelani"), "predpoklad_vzdelani")
        ctx["predpoklad_praxe"] = _parse_bool_flag(payload.get("predpoklad_praxe"), "predpoklad_praxe")
        ctx["predpoklad_zdravotni"] = _parse_bool_flag(payload.get("predpoklad_zdravotni"), "predpoklad_zdravotni")
        ctx["kurz"] = _require_non_empty_str(payload, "kurz")

        written_count_pct = score_info.get("pisemna_spravne_pct")
        written_passed = (
            float(skore_pct) >= PASSING_SCORE_PCT
            and (written_count_pct is None or float(written_count_pct) >= PASSING_SCORE_PCT)
        )
        vyrok = _normalize_verdict(_require_non_empty_str(payload, "celkovy_vyrok"))
        ctx["celkovy_vyrok"] = vyrok

        oral_vysledek = _optional_str(payload, "ustni_vysledek")
        oral_hodnoceni = _optional_str(payload, "ustni_hodnoceni")
        oral_section = _validate_oral_section(payload, require_okruhy=written_passed)
        oral_pct = oral_section["ustni_skore_pct"]
        text_oral_scores = _extract_oral_scores_from_text(oral_vysledek, oral_hodnoceni)

        if not written_passed:
            # K ústní části lze přistoupit až po úspěšné písemné zkoušce (>= 80 % správných odpovědí i bodů).
            has_performed_oral_score = (
                oral_pct is not None
                or oral_section["ustni_vyhovujici"] is not None
                or bool(text_oral_scores)
            )
            oral_status_failed_written = _classify_oral_result(oral_vysledek, oral_hodnoceni)
            oral_is_explicit_not_held = any(
                t is not None and _ORAL_NOT_HELD_RE.search(_strip_diacritics_lower(t))
                for t in (oral_vysledek, oral_hodnoceni)
            )
            written_fail_detail = (
                f"{score_info.get('spravne_odpovedi')}/{score_info.get('celkem_otazek')} správných odpovědí = {written_count_pct} % < {PASSING_SCORE_PCT:.0f} %"
                if (written_count_pct is not None and float(written_count_pct) < PASSING_SCORE_PCT)
                else f"{skore_pct} % < {PASSING_SCORE_PCT:.0f} %"
            )
            if vyrok == "PROSPĚL":
                raise DocumentValidationError(
                    f"Nelze vystavit kladný protokol komise (PROSPĚL) při neúspěšné písemné zkoušce ({written_fail_detail}; "
                    f"povinných je alespoň {PASSING_SCORE_PCT:.0f} % správných odpovědí i bodů)."
                )
            if has_performed_oral_score or (require_examiner_proof and oral_status_failed_written == "passed" and not oral_is_explicit_not_held):
                raise DocumentValidationError(
                    f"K ústní části zkoušky lze přistoupit až po úspěšné písemné části (>= {PASSING_SCORE_PCT:.0f} % správných odpovědí i bodů); "
                    f"při neúspěšném písemném výsledku ({written_fail_detail}) nesmí být zapsán provedený výsledek ústní zkoušky."
                )
            ctx["ustni_konana"] = False
            ctx["ustni_okruhy"] = []
            ctx["ustni_vysledek"] = "Nekonána (neúspěšná písemná část)"
            ctx["ustni_hodnoceni"] = (
                "Ústní část zkoušky se nekonala — uchazeč nesplnil povinnou hranici 80 % v písemné části."
            )
            oral_status = "not_held"
        else:
            ctx["ustni_konana"] = True
            ctx["ustni_okruhy"] = oral_section["ustni_okruhy"]
            if oral_section["ustni_vyhovujici"] is not None and oral_section["ustni_celkem"] is not None:
                ctx["ustni_vyhovujici"] = oral_section["ustni_vyhovujici"]
                ctx["ustni_celkem"] = oral_section["ustni_celkem"]
            if oral_section["ustni_skore_pct"] is not None:
                ctx["ustni_skore_pct"] = oral_section["ustni_skore_pct"]

            ctx["ustni_hodnoceni"] = oral_hodnoceni or _require_non_empty_str(payload, "ustni_vysledek")
            if oral_vysledek is not None:
                ctx["ustni_vysledek"] = oral_vysledek

            oral_status = _classify_oral_result(oral_vysledek, oral_hodnoceni)
            for label_txt, txt_pct in text_oral_scores:
                if oral_pct is not None and abs(txt_pct - float(oral_pct)) > SCORE_PCT_TOLERANCE:
                    raise DocumentValidationError(
                        f"Rozporný údaj '{label_txt}' ({_normalize_number(txt_pct)} %) v textovém hodnocení ústní části "
                        f"vůči doloženému ústnímu výsledku ({oral_pct} %)."
                    )
                if txt_pct < PASSING_SCORE_PCT:
                    if oral_status == "passed" or vyrok == "PROSPĚL":
                        raise DocumentValidationError(
                            f"Rozporný výsledek ústní části zkoušky: textové hodnocení obsahuje '{label_txt}' "
                            f"({_normalize_number(txt_pct)} % < {PASSING_SCORE_PCT:.0f} %); nelze vydat kladný protokol ani přes 'Prospěl'."
                        )
                    oral_status = "failed"
            if oral_pct is not None and float(oral_pct) < PASSING_SCORE_PCT:
                if oral_status == "passed" or vyrok == "PROSPĚL":
                    detail_str = (
                        f"{oral_section['ustni_vyhovujici']}/{oral_section['ustni_celkem']} ({oral_pct} %)"
                        if oral_section["ustni_vyhovujici"] is not None
                        else f"{oral_pct} %"
                    )
                    raise DocumentValidationError(
                        f"Rozporný výsledek ústní části zkoušky: {detail_str} nesplňuje povinnou hranici "
                        f"{PASSING_SCORE_PCT:.0f} %; nelze vydat kladný protokol ani při textovém hodnocení 'Prospěl'."
                    )
                oral_status = "failed"
            if require_examiner_proof and vyrok == "PROSPĚL" and oral_pct is None and not text_oral_scores:
                raise DocumentValidationError(
                    "V přísném režimu nelze vystavit kladný protokol pouze na základě slovního 'Prospěl' bez doloženého "
                    "ústního skóre nebo počtu vyhovujících ústních odpovědí ('ustni_vyhovujici'/'ustni_celkem', "
                    "'ustni_okruhy' s hodnocením nebo 'ustni_skore_pct')."
                )

        nesplnene_podminky: list[str] = []
        chybejici_podklady: list[str] = []
        if not written_passed:
            nesplnene_podminky.append("pisemny_test")
        if not ctx["predpoklad_vzdelani"]:
            nesplnene_podminky.append("predpoklad_vzdelani")
        if not ctx["predpoklad_praxe"]:
            nesplnene_podminky.append("predpoklad_praxe")
        if not ctx["predpoklad_zdravotni"]:
            nesplnene_podminky.append("predpoklad_zdravotni")
        if oral_status == "failed":
            nesplnene_podminky.append("ustni_cast")
        elif oral_status == "incomplete":
            chybejici_podklady.append("ustni_hodnoceni")
        if overil_komisar is None and (require_examiner_proof or "overil_komisar" in payload):
            chybejici_podklady.append("overil_komisar")

        if vyrok == "PROSPĚL" and (nesplnene_podminky or chybejici_podklady):
            reasons = []
            if nesplnene_podminky:
                reasons.append("nesplněné podmínky: " + ", ".join(nesplnene_podminky))
            if chybejici_podklady:
                reasons.append("chybějící podklady komise: " + ", ".join(chybejici_podklady))
            raise DocumentValidationError(
                "Nelze vystavit kladný protokol komise (PROSPĚL) pro neúspěšnou nebo nedokončenou zkoušku "
                f"({'; '.join(reasons)})."
            )

        platnost_raw = payload.get("platnost_do")
        if vyrok == "PROSPĚL":
            if platnost_raw is None:
                ctx["platnost_do"] = expected_expiry.isoformat()
            else:
                parsed_expiry = parse_iso_date(platnost_raw, "platnost_do")
                if parsed_expiry != expected_expiry:
                    anchor_label = "datum_vydani" if issue_date != exam_date else "provedeno"
                    raise DocumentValidationError(
                        f"Pole 'platnost_do' ({parsed_expiry.isoformat()}) musí být přesně +3 roky od '{anchor_label}' ({expected_expiry.isoformat()})."
                    )
                ctx["platnost_do"] = parsed_expiry.isoformat()
        elif platnost_raw is not None and str(platnost_raw).strip():
            raise DocumentValidationError("Při výroku NEPROSPĚL nesmí být vyplněno 'platnost_do'.")
    else:  # zapis
        cislo_zapisu = _optional_str(payload, "cislo_zapisu") or _optional_str(payload, "cislo_osvedceni")
        if not cislo_zapisu:
            raise DocumentValidationError("Chybí povinné pole 'cislo_zapisu' (nebo 'cislo_osvedceni').")
        ctx["cislo_zapisu"] = cislo_zapisu
        primary_doc_no = cislo_zapisu
        skolitel = _require_non_empty_str(payload, "skolitel")
        ctx["skolitel"] = skolitel
        if overil_komisar is not None:
            if not _is_authorized_examiner(overil_komisar, (skolitel,)):
                raise DocumentValidationError(
                    f"Hodnotitel '{overil_komisar}' neodpovídá pověřenému školiteli '{skolitel}'."
                )
            ctx["overil_komisar"] = overil_komisar
        if isinstance(payload.get("rozsah_pouceni"), list) and payload["rozsah_pouceni"]:
            ctx["rozsah_pouceni"] = payload["rozsah_pouceni"]
        raw_vyrok = _optional_str(payload, "celkovy_vyrok") or _optional_str(payload, "vysledek")
        if raw_vyrok is None:
            if require_examiner_proof:
                raise DocumentValidationError("Pro zápis o poučení musí být výslovně zadán 'celkovy_vyrok' (PROSPĚL/NEPROSPĚL).")
            vyrok = "PROSPĚL"
        else:
            vyrok = _normalize_verdict(raw_vyrok)
        ctx["celkovy_vyrok"] = vyrok

        if vyrok == "PROSPĚL" and float(skore_pct) < PASSING_SCORE_PCT:
            raise DocumentValidationError(
                f"Nelze vystavit kladný zápis poučení (PROSPĚL) při skóre {skore_pct} % pod hranicí {PASSING_SCORE_PCT:.0f} %."
            )

        platnost_raw = payload.get("platnost_do")
        if vyrok == "NEPROSPĚL":
            if platnost_raw is not None and str(platnost_raw).strip():
                raise DocumentValidationError("Při výroku NEPROSPĚL nesmí být vyplněno 'platnost_do'.")
        elif platnost_raw is None:
            ctx["platnost_do"] = expected_expiry.isoformat()
        else:
            parsed_expiry = parse_iso_date(platnost_raw, "platnost_do")
            if parsed_expiry <= exam_date or parsed_expiry > expected_expiry:
                raise DocumentValidationError(
                    f"Platnost poučení ({parsed_expiry.isoformat()}) musí být v rozsahu 1 den až 3 roky od '{provedeno_iso}'."
                )
            ctx["platnost_do"] = parsed_expiry.isoformat()

    expected_code = generate_verification_code(primary_doc_no, provedeno_iso)
    provided_code = _optional_str(payload, "overeni_kod")
    if provided_code is not None and not verify_verification_code(primary_doc_no, provedeno_iso, provided_code):
        raise DocumentValidationError(
            f"Ověřovací kód '{provided_code}' neodpovídá deterministickému kódu '{expected_code}'."
        )
    ctx["overeni_kod"] = expected_code

    overeni_url = _optional_str(payload, "overeni_url") or f"{DEFAULT_VERIFY_BASE_URL}?code={expected_code}"
    if not overeni_url.startswith("https://") or expected_code not in overeni_url:
        raise DocumentValidationError("Pole 'overeni_url' musí být HTTPS adresa obsahující ověřovací kód.")
    ctx["overeni_url"] = overeni_url

    effective_qr_path = qr_svg_path or _optional_str(payload, "qr_svg_path")
    svg_text = generate_qr_svg(overeni_url, effective_qr_path)
    if effective_qr_path is not None:
        ctx["qr_svg_path"] = str(effective_qr_path)
    if include_qr_svg:
        ctx["qr_svg"] = svg_text

    return ctx


# --- Sazba PDF přes Typst / polarita-typst -----------------------------------------------------

def resolve_template_path(template_name: str | Path) -> Path:
    """Najde Typst šablonu podle názvu nebo cesty."""
    candidate = Path(template_name)
    if candidate.is_file():
        return candidate.resolve()
    mapped = TEMPLATE_ALIASES.get(str(template_name).strip(), str(template_name).strip())
    in_dir = TEMPLATES_DIR / mapped
    if in_dir.is_file():
        return in_dir.resolve()
    raise FileNotFoundError(f"Šablona Typst nebyla nalezena: {template_name!r} (hledáno v {TEMPLATES_DIR}).")


def find_typst_binary(typst_bin: str | Path | None = None) -> str:
    """Vyhledá binárku ``polarita-typst`` nebo ``typst``."""
    candidates: list[str] = []
    if typst_bin is not None:
        candidates.append(str(typst_bin))
    env_bin = os.environ.get("POLARITA_TYPST_BIN", "").strip()
    if env_bin:
        candidates.append(env_bin)
    candidates.extend(["/usr/local/bin/polarita-typst", "polarita-typst", "typst"])

    for cand in candidates:
        p = Path(cand)
        if p.is_file() and os.access(p, os.X_OK):
            return str(p)
        found = shutil.which(cand)
        if found:
            return found
    raise FileNotFoundError(
        "Nebyla nalezena binárka 'polarita-typst' ani 'typst' (nastavte POLARITA_TYPST_BIN nebo předejte typst_bin)."
    )


def render_typst_pdf(
    template_name: str | Path,
    context: Mapping[str, Any],
    output_pdf: str | Path,
    typst_bin: str | Path | None = None,
) -> Path:
    """Ověří kontext, zapíše JSON vstup a vysází PDF do ``output_pdf`` pomocí Typstu."""
    template_path = resolve_template_path(template_name)
    kind = TEMPLATE_KIND_BY_FILE.get(template_path.name)
    validated = build_document_context(context, template_kind=kind)
    binary = find_typst_binary(typst_bin)

    out_path = Path(output_pdf).resolve()
    out_path.parent.mkdir(parents=True, exist_ok=True)

    with tempfile.TemporaryDirectory(prefix="polarita-akademie-") as tmp_dir:
        tmp_root = Path(tmp_dir)
        json_file = tmp_root / "data.json"
        json_payload = json.dumps(validated, ensure_ascii=False, sort_keys=True)
        json_file.write_text(json_payload, encoding="utf-8")

        staged_pdf = tmp_root / "doklad.pdf"
        cmd = [
            binary,
            "compile",
            "--ignore-system-fonts",
            "--creation-timestamp",
            "0",
            "--root",
            str(template_path.parent),
            "--input",
            f"data={json_payload}",
            "--input",
            f"data_json_file={json_file}",
            str(template_path),
            str(staged_pdf),
        ]
        done = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
        if done.returncode != 0 or not staged_pdf.is_file():
            detail = (done.stderr or done.stdout or "").strip()
            raise RuntimeError(f"Sazba Typst selhala ({template_path.name}): {detail}")

        pdf_bytes = staged_pdf.read_bytes()
        if not pdf_bytes.startswith(b"%PDF-") or b"%%EOF" not in pdf_bytes[-2048:]:
            raise RuntimeError(f"Výstup Typst není platné PDF: {staged_pdf}")

        atomic_tmp = out_path.parent / f".{out_path.name}.{os.getpid()}.tmp"
        try:
            atomic_tmp.write_bytes(pdf_bytes)
            os.replace(atomic_tmp, out_path)
        finally:
            atomic_tmp.unlink(missing_ok=True)

    return out_path


def _build_cli() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Validátor podkladů a generátor PDF dokladů Elektro Akademie Polarita."
    )
    parser.add_argument(
        "--template",
        required=True,
        help="Název nebo cesta šablony (osvedceni_zpusobilost.typ, protokol_komise.typ, zapis_pouceni.typ).",
    )
    parser.add_argument("--input-json", required=True, help="Cesta ke vstupnímu JSON souboru.")
    parser.add_argument("--output-pdf", help="Cesta k výstupnímu PDF souboru.")
    parser.add_argument("--emit-context-json", help="Volitelně uloží ověřený kontext do JSON souboru.")
    parser.add_argument("--emit-qr-svg", help="Volitelně uloží vygenerovaný QR kód jako SVG soubor.")
    parser.add_argument("--typst-bin", help="Volitelná cesta k binárce polarita-typst / typst.")
    parser.add_argument(
        "--check-only",
        action="store_true",
        help="Pouze ověří vstupní JSON a vygeneruje kontext/QR bez volání Typstu.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _build_cli().parse_args(argv)
    payload = json.loads(Path(args.input_json).read_text(encoding="utf-8"))
    template_path = resolve_template_path(args.template)
    kind = TEMPLATE_KIND_BY_FILE.get(template_path.name)
    context = build_document_context(
        payload,
        template_kind=kind,
        qr_svg_path=args.emit_qr_svg,
        require_examiner_proof=True,
    )
    if args.emit_context_json:
        ctx_out = Path(args.emit_context_json)
        ctx_out.parent.mkdir(parents=True, exist_ok=True)
        ctx_out.write_text(json.dumps(context, ensure_ascii=False, indent=2, sort_keys=True), encoding="utf-8")

    if args.check_only:
        print(
            json.dumps(
                {
                    "status": "ok",
                    "template": template_path.name,
                    "druh": context["druh"],
                    "overeni_kod": context["overeni_kod"],
                    "platnost_do": context.get("platnost_do"),
                },
                ensure_ascii=False,
            )
        )
        return 0

    if not args.output_pdf:
        raise SystemExit("Pokud není zadáno --check-only, je nutné zadat --output-pdf.")
    pdf_path = render_typst_pdf(template_path, context, args.output_pdf, typst_bin=args.typst_bin)
    print(f"OK: {pdf_path} ({context['overeni_kod']})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
