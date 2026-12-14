#!/usr/bin/env python3
"""Doménová služba životního cyklu zkouškových termínů a FIFO čekací listiny (M-22).

Odděluje správu autoritativních zkouškových termínů (`skoleni_terminy`) a rezervací
(`skoleni_waitlist`) z monolitického routeru `polarita_vlna34_portal.py` do samostatného
modulu bez externích závislostí (čistý Python 3.10+ stdlib).

Zajišťuje klíčové invarianty:
  1. Atomické zrušení termínu v jediné transakci (`SELECT ... FOR UPDATE`), které
     současně uzavře všechny aktivní potvrzené i čekající rezervace (`zruseno_terminem`)
     a vrátí jejich počty i e-maily pro notifikaci účastníků.
  2. Tvrdá pojistka proti přihlášení i povýšení náhradníka na zrušený nebo uzavřený
     termín v aplikační vrstvě i přímo na úrovni PostgreSQL triggerů.
"""

from __future__ import annotations

from copy import deepcopy
from datetime import date, datetime, timedelta, timezone
import hashlib
import json
from pathlib import Path
import re
import threading
from typing import Any, Callable, Mapping, Sequence
from zoneinfo import ZoneInfo

_HERE = Path(__file__).resolve().parent

_ID_RE = re.compile(r"^[A-Za-z0-9._:@/-]{1,128}$")
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_SCHEMA_RE = re.compile(r"^[a-z_][a-z0-9_]{0,62}$")
_AMBIGUOUS_DATE_TERM_RE = re.compile(r"^TERM-\d{4}-\d{2}-\d{2}$", re.IGNORECASE)
_EXAM_CODE_TIME_RE = re.compile(r"^(E2A|VED)-(\d{4}-\d{2}-\d{2})-(\d{4})$", re.IGNORECASE)
_EXAM_TERM_PREFIX_RE = re.compile(r"^(?:E2A|VED|EXAM|TERM-E2A-EL|TERM-E2A-VED)-", re.IGNORECASE)
_TERM_VERSION_RE = re.compile(r"^v\d+-[0-9a-f]{8,64}$")
_TIME_FLEX_RE = re.compile(r"^(\d{1,2})[:.](\d{2})(?::\d{2})?$")


class TermConflictError(ValueError):
    """Konflikt verze nebo zastaralého odkazu zkouškového termínu (HTTP 409 Conflict)."""

    def __init__(
        self,
        message: str,
        *,
        reason: str = "term_changed",
        current_term: Mapping[str, Any] | None = None,
        expected_version: str = "",
        actual_version: str = "",
    ) -> None:
        super().__init__(message)
        self.reason = str(reason or "term_changed")
        self.current_term = deepcopy(dict(current_term)) if current_term is not None else None
        self.expected_version = str(expected_version or "").strip()
        self.actual_version = str(actual_version or "").strip()

EXAM_COURSE_CATALOG: dict[str, dict[str, Any]] = {
    "AKAD-E2A-ELEKTRO": {
        "course_code": "AKAD-E2A-ELEKTRO",
        "prefix": "E2A",
        "course_name": "Elektrotechnik (E2A) — online příprava + prezenční komisionální přezkoušení",
        "default_capacity": 12,
        "duration_minutes": 180,
    },
    "AKAD-E2A-VEDOUCI": {
        "course_code": "AKAD-E2A-VEDOUCI",
        "prefix": "VED",
        "course_name": "Vedoucí elektrotechnik (E2A) — online příprava + prezenční komisionální přezkoušení",
        "default_capacity": 12,
        "duration_minutes": 180,
    },
}

DEFAULT_EXAM_ROOM = "Školicí středisko Polarita s.r.o. (pobočka CZ-101)"
DEFAULT_EXAM_TZ = "Europe/Prague"
DEFAULT_2027_EXAM_DATES: tuple[str, ...] = (
    "2027-01-14",
    "2027-01-28",
    "2027-02-11",
    "2027-02-25",
)

_COURSE_PREFIX_MAP: dict[str, str] = {
    "E2A": "AKAD-E2A-ELEKTRO",
    "ELEKTRO": "AKAD-E2A-ELEKTRO",
    "AKAD-E2A-ELEKTRO": "AKAD-E2A-ELEKTRO",
    "VED": "AKAD-E2A-VEDOUCI",
    "VEDOUCI": "AKAD-E2A-VEDOUCI",
    "AKAD-E2A-VEDOUCI": "AKAD-E2A-VEDOUCI",
}

ACTIVE_TERM_STATUSES: frozenset[str] = frozenset({"ACTIVE", "AKTIVNI"})
CANCELLED_TERM_STATUSES: frozenset[str] = frozenset(
    {"CANCELLED", "ZRUSEN", "ZRUSENO", "CLOSED", "UZAVREN", "UZAVRENO"}
)
CONFIRMED_WAITLIST_STATUSES: frozenset[str] = frozenset(
    {"CONFIRMED", "OFFERED", "POTVRZENO", "REZERVOVANO"}
)
WAITLISTED_WAITLIST_STATUSES: frozenset[str] = frozenset({"WAITLISTED", "CEKACI_LISTINA"})
ACTIVE_WAITLIST_STATUSES: frozenset[str] = CONFIRMED_WAITLIST_STATUSES | WAITLISTED_WAITLIST_STATUSES
CANCELLED_WAITLIST_STATUSES: frozenset[str] = frozenset(
    {"CANCELLED", "ZRUSENO", "ZRUSENO_TERMINEM"}
)

_SQL_CONFIRMED_IN = "('CONFIRMED', 'OFFERED', 'POTVRZENO', 'REZERVOVANO')"
_SQL_WAITLISTED_IN = "('WAITLISTED', 'CEKACI_LISTINA')"
_SQL_ACTIVE_WL_IN = "('CONFIRMED', 'OFFERED', 'WAITLISTED', 'POTVRZENO', 'CEKACI_LISTINA', 'REZERVOVANO')"
_SQL_CANCELLED_WL_IN = "('CANCELLED', 'ZRUSENO', 'ZRUSENO_TERMINEM')"


def _sql_lit(val: Any) -> str:
    s = "" if val is None else str(val)
    if "\x00" in s:
        raise ValueError("NUL byte není v SQL hodnotě povolen.")
    return "'" + s.replace("'", "''") + "'"


def _sql_id(val: Any) -> str:
    s = ("" if val is None else str(val)).strip()
    if not _ID_RE.fullmatch(s):
        raise ValueError(f"Neplatný identifikátor: {s!r}")
    return _sql_lit(s)


def _sql_int(val: Any) -> str:
    return str(int(val))


def _validate_schema_name(schema: str) -> str:
    clean = str(schema or "").strip()
    if not _SCHEMA_RE.fullmatch(clean):
        raise ValueError(f"Neplatný název schématu PostgreSQL: {schema!r}")
    return clean


def is_term_active(status: Any) -> bool:
    return str(status or "ACTIVE").strip().upper() in ACTIVE_TERM_STATUSES


def is_term_cancelled(status: Any) -> bool:
    norm = str(status or "").strip().upper()
    return bool(norm) and norm not in ACTIVE_TERM_STATUSES


def normalize_exam_start_time(raw: str) -> str:
    """Normalizuje začátek zkoušky na tvar HH:MM (z HH:MM, H.MM nebo ISO časového razítka)."""
    text = str(raw or "").strip()
    if not text:
        raise ValueError("Čas začátku zkoušky nesmí být prázdný.")
    if "T" in text:
        dt = datetime.fromisoformat(text)
        return f"{dt.hour:02d}:{dt.minute:02d}"
    m = _TIME_FLEX_RE.match(text)
    if not m:
        raise ValueError(f"Neplatný čas začátku zkoušky (očekáváno HH:MM nebo H.MM): {raw!r}")
    hour = int(m.group(1))
    minute = int(m.group(2))
    if hour < 0 or hour > 23 or minute < 0 or minute > 59:
        raise ValueError(f"Čas začátku zkoušky je mimo rozsah 00:00–23:59: {raw!r}")
    return f"{hour:02d}:{minute:02d}"


def format_exam_time_cz(start_time: str) -> str:
    """Dynamicky naformátuje čas pro český text (např. '09:00' -> '9.00', '13:00' -> '13.00')."""
    hhmm = normalize_exam_start_time(start_time)
    hour_s, min_s = hhmm.split(":", 1)
    return f"{int(hour_s)}.{min_s}"


def build_exam_start_iso(exam_date: str, start_time: str, tz_name: str = DEFAULT_EXAM_TZ) -> str:
    """Sestaví přesné ISO-8601 datum a čas zkoušky v lokální časové zóně (CET/CEST)."""
    clean_date = str(exam_date or "").strip()
    if not _DATE_RE.match(clean_date):
        raise ValueError(f"Neplatné datum zkoušky (očekáváno YYYY-MM-DD): {exam_date!r}")
    parsed_date = date.fromisoformat(clean_date)
    hhmm = normalize_exam_start_time(start_time)
    hour_i, min_i = (int(p) for p in hhmm.split(":", 1))
    tz = ZoneInfo(tz_name or DEFAULT_EXAM_TZ)
    dt = datetime(parsed_date.year, parsed_date.month, parsed_date.day, hour_i, min_i, 0, tzinfo=tz)
    return dt.isoformat()


def normalize_exam_course_code(raw: str) -> str:
    """Normalizuje kód zkouškového kurzu (E2A / AKAD-E2A-ELEKTRO vs VED / AKAD-E2A-VEDOUCI)."""
    key = str(raw or "").strip().upper()
    if not key:
        return ""
    if key in _COURSE_PREFIX_MAP:
        return _COURSE_PREFIX_MAP[key]
    return key


def exam_course_prefix(course_code: str) -> str:
    norm = normalize_exam_course_code(course_code)
    meta = EXAM_COURSE_CATALOG.get(norm)
    if meta:
        return str(meta["prefix"])
    cleaned = re.sub(r"[^A-Z0-9]+", "", norm.upper())
    return cleaned[:8] or "KURZ"


def canonical_exam_term_id(course_code: str, exam_date: str) -> str:
    """Stabilní autoritativní ID termínu (nezávislé na změně času ani místnosti)."""
    clean_date = str(exam_date or "").strip()
    date.fromisoformat(clean_date)
    prefix = exam_course_prefix(course_code)
    return f"EXAM-{prefix}-{clean_date}"


def canonical_exam_external_uid(term_id: str) -> str:
    """Stabilní UID pro párování kalendářových událostí (nikdy podle timestart!)."""
    return f"polarita-exam:{str(term_id).strip()}"


def canonical_exam_term_code(course_code: str, exam_date: str, start_time: str = "09:00") -> str:
    """Kurzově rozlišený rezervační kód termínu, např. E2A-2027-01-14-0900 vs VED-2027-01-14-0900."""
    clean_date = str(exam_date or "").strip()
    date.fromisoformat(clean_date)
    hhmm = normalize_exam_start_time(start_time).replace(":", "")
    prefix = exam_course_prefix(course_code)
    return f"{prefix}-{clean_date}-{hhmm}"


def _infer_course_code(course_code: str = "", course_name: str = "", term_code: str = "") -> str:
    """Odvozuje jednoznačný kód zkouškového kurzu z poskytnutých údajů."""
    norm_cc = normalize_exam_course_code(course_code)
    if norm_cc in EXAM_COURSE_CATALOG:
        return norm_cc
    tc_upper = str(term_code or "").strip().upper()
    if (
        tc_upper.startswith("VED-")
        or tc_upper.startswith("EXAM-VED-")
        or "-VED-" in tc_upper
        or "E2A-VED" in tc_upper
        or "AKAD-E2A-VEDOUCI" in tc_upper
    ):
        return "AKAD-E2A-VEDOUCI"
    if (
        tc_upper.startswith("E2A-")
        or tc_upper.startswith("EXAM-E2A-")
        or "-E2A-EL-" in tc_upper
        or "AKAD-E2A-ELEKTRO" in tc_upper
    ):
        return "AKAD-E2A-ELEKTRO"
    cn_lower = str(course_name or "").strip().lower()
    if "vedoucí" in cn_lower or "vedouci" in cn_lower:
        return "AKAD-E2A-VEDOUCI"
    if "elektrotechnik" in cn_lower and "vedoucí" not in cn_lower and "vedouci" not in cn_lower:
        return "AKAD-E2A-ELEKTRO"
    return norm_cc


def _is_ambiguous_date_only_term_code(term_code: str) -> bool:
    return bool(_AMBIGUOUS_DATE_TERM_RE.match(str(term_code or "").strip()))


def compute_exam_term_version(term: Mapping[str, Any]) -> str:
    """Deterministická verze termínu zkoušky odvozená ze stabilního ID, času, kapacity, místnosti a stavu."""
    raw_start = str(term.get("start_time") or term.get("start_iso") or "09:00").strip()
    try:
        norm_time = normalize_exam_start_time(raw_start)
    except ValueError:
        norm_time = raw_start
    parts = [
        str(term.get("term_id") or "").strip().upper(),
        str(term.get("term_code") or "").strip().upper(),
        normalize_exam_course_code(str(term.get("course_code") or "")),
        str(term.get("exam_date") or term.get("date") or "").strip(),
        norm_time,
        str(int(term.get("duration_minutes") or 180)),
        str(int(term.get("capacity") or 12)),
        str(term.get("room") or DEFAULT_EXAM_ROOM).strip(),
        str(term.get("status") or "ACTIVE").strip().upper() or "ACTIVE",
    ]
    digest = hashlib.sha256("|".join(parts).encode("utf-8")).hexdigest()[:16]
    return f"v1-{digest}"


def _attach_term_version(term: dict[str, Any]) -> dict[str, Any]:
    """Zajistí, že záznam termínu vždy nese aktuální deterministickou `term_version`."""
    term["term_version"] = compute_exam_term_version(term)
    return term


def encode_term_selection(term_id: str, term_version: str) -> str:
    """Zakóduje stabilní dvojici `term_id@term_version` pro bez-JS HTML `<select>` formuláře."""
    tid = str(term_id or "").strip()
    ver = str(term_version or "").strip()
    if tid and ver:
        return f"{tid}@{ver}"
    return tid


def parse_term_selection(raw_value: str) -> tuple[str, str]:
    """Rozparsuje hodnotu `term_id@term_version` z HTML formuláře na `(term_id, term_version)`."""
    val = str(raw_value or "").strip()
    if "@" in val:
        left, right = val.rsplit("@", 1)
        left = left.strip()
        right = right.strip()
        if left and _TERM_VERSION_RE.match(right):
            return left, right
    return val, ""


def is_exam_term_booking_ref(
    *,
    term_code: str = "",
    term_id: str = "",
    course_code: str = "",
    course_name: str = "",
) -> bool:
    """Určí, zda požadavek cílí na autoritativní zkouškový termín (vyžaduje platné `term_id`)."""
    if str(term_id or "").strip():
        return True
    clean_code = str(term_code or "").strip()
    if clean_code and _EXAM_TERM_PREFIX_RE.match(clean_code):
        return True
    norm_cc = normalize_exam_course_code(course_code)
    if norm_cc in EXAM_COURSE_CATALOG:
        return True
    inferred = _infer_course_code(course_code=course_code, course_name=course_name, term_code=clean_code)
    return inferred in EXAM_COURSE_CATALOG


def _extract_exam_term_id_from_code(term_code: str) -> str:
    """Z časového kódu zkoušky (např. `VED-2027-02-25-0900`) odvodí stabilní `EXAM-VED-2027-02-25`."""
    clean = str(term_code or "").strip().upper()
    m = _EXAM_CODE_TIME_RE.match(clean)
    if m:
        cc = normalize_exam_course_code(m.group(1))
        if cc:
            return canonical_exam_term_id(cc, m.group(2))
    resolved = _resolve_term_ref_key(clean)
    if resolved.startswith("EXAM-"):
        return resolved
    return ""


def _is_published_alias_for_term(term_code: str, term: Mapping[str, Any]) -> bool:
    """Ověří, zda je `term_code` platný bezčasový alias (např. `TERM-E2A-VED-2027-01-14`) pro daný termín."""
    key_up = str(term_code or "").strip().upper()
    if not key_up:
        return False
    tid = str(term.get("term_id") or "").strip().upper()
    ext_uid = str(term.get("external_uid") or "").strip().upper()
    if key_up in (tid, ext_uid):
        return True
    return _resolve_term_ref_key(key_up) == tid and not _EXAM_CODE_TIME_RE.match(key_up)


def load_canonical_exam_terms_2027(courses_json_path: Path | str | None = None) -> list[dict[str, Any]]:
    """Načte kanonické termíny prezenčních zkoušek 2027 z jednotného zdroje bez kolize kódů."""
    path = Path(courses_json_path) if courses_json_path is not None else (_HERE / "akademie-kurzy-data.json")
    terms: list[dict[str, Any]] = []
    seen_ids: set[str] = set()

    if path.is_file():
        try:
            raw_doc = json.loads(path.read_text(encoding="utf-8"))
            courses = raw_doc.get("courses") if isinstance(raw_doc, Mapping) else None
            if isinstance(courses, list):
                for course in courses:
                    if not isinstance(course, Mapping) or not course.get("requires_in_person_exam"):
                        continue
                    c_code = normalize_exam_course_code(str(course.get("code") or ""))
                    if not c_code:
                        continue
                    cat = EXAM_COURSE_CATALOG.get(c_code, {})
                    c_name = str(course.get("name") or cat.get("course_name") or c_code).strip()
                    slots = course.get("exam_dates") if isinstance(course.get("exam_dates"), list) else []
                    for slot in slots:
                        if not isinstance(slot, Mapping):
                            continue
                        exam_date = str(slot.get("date") or "").strip()
                        if not _DATE_RE.match(exam_date):
                            continue
                        raw_start = str(slot.get("start_time") or slot.get("start_iso") or "09:00").strip()
                        start_time = normalize_exam_start_time(raw_start)
                        start_iso = build_exam_start_iso(exam_date, start_time)
                        t_id = str(slot.get("term_id") or "").strip() or canonical_exam_term_id(c_code, exam_date)
                        raw_code = str(slot.get("code") or "").strip()
                        prefix = exam_course_prefix(c_code)
                        if (
                            not raw_code
                            or _is_ambiguous_date_only_term_code(raw_code)
                            or not raw_code.upper().startswith(prefix + "-")
                        ):
                            t_code = canonical_exam_term_code(c_code, exam_date, start_time)
                        else:
                            t_code = raw_code.upper()
                        if t_id in seen_ids:
                            continue
                        seen_ids.add(t_id)
                        terms.append(_attach_term_version({
                            "term_id": t_id,
                            "external_uid": canonical_exam_external_uid(t_id),
                            "term_code": t_code,
                            "published_code": raw_code.upper() if raw_code and not _is_ambiguous_date_only_term_code(raw_code) else t_code,
                            "course_code": c_code,
                            "course_name": c_name,
                            "exam_date": exam_date,
                            "start_time": start_time,
                            "timezone_name": DEFAULT_EXAM_TZ,
                            "start_iso": start_iso,
                            "duration_minutes": max(60, int(slot.get("duration_minutes") or cat.get("duration_minutes") or 180)),
                            "capacity": max(1, int(slot.get("capacity") or cat.get("default_capacity") or 12)),
                            "room": str(slot.get("room") or slot.get("location") or DEFAULT_EXAM_ROOM).strip(),
                            "status": str(slot.get("status") or "ACTIVE").strip().upper() or "ACTIVE",
                            "cancel_reason": str(slot.get("cancel_reason") or "").strip(),
                            "cancelled_at": None,
                            "updated_at": "2026-12-11T00:00:00+00:00",
                        }))
        except Exception:
            terms = []
            seen_ids.clear()

    if not terms:
        for c_code, meta in EXAM_COURSE_CATALOG.items():
            for exam_date in DEFAULT_2027_EXAM_DATES:
                t_id = canonical_exam_term_id(c_code, exam_date)
                terms.append(_attach_term_version({
                    "term_id": t_id,
                    "external_uid": canonical_exam_external_uid(t_id),
                    "term_code": canonical_exam_term_code(c_code, exam_date, "09:00"),
                    "course_code": c_code,
                    "course_name": str(meta["course_name"]),
                    "exam_date": exam_date,
                    "start_time": "09:00",
                    "timezone_name": DEFAULT_EXAM_TZ,
                    "start_iso": build_exam_start_iso(exam_date, "09:00"),
                    "duration_minutes": int(meta["duration_minutes"]),
                    "capacity": int(meta["default_capacity"]),
                    "room": DEFAULT_EXAM_ROOM,
                    "status": "ACTIVE",
                    "cancel_reason": "",
                    "cancelled_at": None,
                    "updated_at": "2026-12-11T00:00:00+00:00",
                }))

    terms.sort(key=lambda t: (str(t["exam_date"]), str(t["start_time"]), str(t["course_code"]), str(t["term_id"])))
    return terms


def _validate_term_booking_identity(
    *,
    term_code: str = "",
    term_id: str = "",
    expected_term_version: str = "",
    requested_course_code: str = "",
    requested_course_name: str = "",
    authoritative_term: Mapping[str, Any] | None = None,
    stale_candidate_term: Mapping[str, Any] | None = None,
    existing_term_rows: Sequence[Mapping[str, Any]] = (),
) -> tuple[str, str, int, str]:
    """Fail-closed ověření identity a verze zkouškového termínu proti posunu času a kolizi kurzů.

    Vrací (resolved_course_code, resolved_course_name, resolved_capacity, resolved_term_id).
    """
    clean_code = str(term_code or "").strip()
    clean_tid = str(term_id or "").strip()
    clean_exp_ver = str(expected_term_version or "").strip()
    if not clean_code and not clean_tid:
        raise ValueError("Identifikátor nebo kód termínu je povinný.")

    if clean_code and _is_ambiguous_date_only_term_code(clean_code):
        raise ValueError(
            f"Nejednoznačný kód termínu '{clean_code}' bez rozlišení kurzu. "
            f"Použijte kurzově rozlišený kód (např. E2A-{clean_code[5:]}-0900 nebo VED-{clean_code[5:]}-0900)."
        )

    norm_req_cc = normalize_exam_course_code(requested_course_code)
    inferred_req_name_cc = _infer_course_code(course_name=requested_course_name)
    inferred_term_cc = _infer_course_code(term_code=clean_code or clean_tid)

    if authoritative_term is not None:
        term_cc = normalize_exam_course_code(str(authoritative_term.get("course_code") or ""))
        term_cname = str(authoritative_term.get("course_name") or "").strip()
        term_cap = max(1, int(authoritative_term.get("capacity") or 12))
        resolved_term_id = str(authoritative_term.get("term_id") or "").strip()
        term_status = str(authoritative_term.get("status") or "ACTIVE").strip().upper()
        actual_code = str(authoritative_term.get("term_code") or "").strip()
        actual_version = compute_exam_term_version(authoritative_term)
        term_with_ver = {**dict(authoritative_term), "term_version": actual_version}

        if clean_exp_ver and clean_exp_ver != actual_version:
            if not is_term_active(term_status):
                raise TermConflictError(
                    f"Termín zkoušky '{actual_code}' ({resolved_term_id}) byl mezi otevřením a odesláním formuláře "
                    f"změněn na stav {term_status} a nelze se na něj přihlásit.",
                    reason="term_cancelled",
                    current_term=term_with_ver,
                    expected_version=clean_exp_ver,
                    actual_version=actual_version,
                )
            raise TermConflictError(
                f"Termín zkoušky {resolved_term_id} byl mezitím změněn — nový čas je "
                f"{authoritative_term.get('exam_date')} {authoritative_term.get('start_time')} "
                f"({actual_code}, kapacita {term_cap}). Potvrďte prosím přihlášku na aktuální termín.",
                reason="term_changed",
                current_term=term_with_ver,
                expected_version=clean_exp_ver,
                actual_version=actual_version,
            )

        if not is_term_active(term_status):
            raise ValueError(
                f"Termín '{clean_code or actual_code}' ({resolved_term_id}) je ve stavu {term_status} a nelze se na něj přihlásit."
            )

        if (
            clean_code
            and clean_code.upper() != actual_code.upper()
            and not _is_published_alias_for_term(clean_code, authoritative_term)
        ):
            raise TermConflictError(
                f"Kód termínu '{clean_code}' je zastaralý — zkouška {resolved_term_id} byla přesunuta na "
                f"{authoritative_term.get('exam_date')} {authoritative_term.get('start_time')} ({actual_code}). "
                "Potvrďte prosím přihlášku na nový čas.",
                reason="stale_term_code",
                current_term=term_with_ver,
                expected_version=clean_exp_ver,
                actual_version=actual_version,
            )

        if norm_req_cc and term_cc and norm_req_cc != term_cc:
            raise ValueError(
                f"Nesoulad kurzu a termínu: termín '{actual_code}' patří ke kurzu {term_cc}, "
                f"nikoli k požadovanému kurzu {norm_req_cc}."
            )
        if inferred_req_name_cc and term_cc and inferred_req_name_cc != term_cc:
            raise ValueError(
                f"Nesoulad názvu kurzu a termínu: termín '{actual_code}' patří ke kurzu {term_cc}, "
                f"nikoli k '{requested_course_name}'."
            )
        return term_cc, term_cname, term_cap, resolved_term_id

    if stale_candidate_term is not None:
        actual_version = compute_exam_term_version(stale_candidate_term)
        cand_with_ver = {**dict(stale_candidate_term), "term_version": actual_version}
        cand_status = str(stale_candidate_term.get("status") or "ACTIVE").strip().upper()
        if not is_term_active(cand_status):
            raise TermConflictError(
                f"Termín zkoušky '{clean_code or clean_tid}' ({stale_candidate_term.get('term_id')}) byl mezitím "
                f"zrušen (stav {cand_status}) a nelze se na něj přihlásit.",
                reason="term_cancelled",
                current_term=cand_with_ver,
                expected_version=clean_exp_ver,
                actual_version=actual_version,
            )
        raise TermConflictError(
            f"Termín zkoušky '{clean_code or clean_tid}' byl mezi otevřením a odesláním formuláře přesunut na "
            f"{stale_candidate_term.get('exam_date')} {stale_candidate_term.get('start_time')} "
            f"({stale_candidate_term.get('term_code')}). Potvrďte prosím přihlášku na nový čas.",
            reason="stale_term_code",
            current_term=cand_with_ver,
            expected_version=clean_exp_ver,
            actual_version=actual_version,
        )

    if is_exam_term_booking_ref(
        term_code=clean_code,
        term_id=clean_tid,
        course_code=requested_course_code,
        course_name=requested_course_name,
    ):
        raise TermConflictError(
            f"Termín zkoušky '{clean_tid or clean_code}' nebyl v autoritativním rozpisu nalezen "
            "(chybí platná vazba na existující term_id). Obnovte prosím stránku a vyberte aktuální termín.",
            reason="missing_term_link",
            current_term=None,
            expected_version=clean_exp_ver,
            actual_version="",
        )

    if inferred_term_cc:
        if norm_req_cc and norm_req_cc != inferred_term_cc:
            raise ValueError(
                f"Nesoulad kurzu a kódu termínu '{clean_code}': očekáván kurz {inferred_term_cc}, předán {norm_req_cc}."
            )
        if inferred_req_name_cc and inferred_req_name_cc != inferred_term_cc:
            raise ValueError(
                f"Nesoulad názvu kurzu '{requested_course_name}' s kódem termínu '{clean_code}' ({inferred_term_cc})."
            )

    if existing_term_rows:
        first = existing_term_rows[0]
        exist_cc = normalize_exam_course_code(str(first.get("course_code") or "")) or _infer_course_code(
            course_name=str(first.get("course_name") or ""),
            term_code=clean_code,
        )
        exist_cname = str(first.get("course_name") or "").strip()
        exist_cap = max(1, int(first.get("capacity") or 12))
        exist_tid = str(first.get("term_id") or "").strip()
        if norm_req_cc and exist_cc and norm_req_cc != exist_cc:
            raise ValueError(
                f"Termín '{clean_code}' je již přiřazen ke kurzu {exist_cc}, nikoli ke kurzu {norm_req_cc}."
            )
        if inferred_req_name_cc and exist_cc and inferred_req_name_cc != exist_cc:
            raise ValueError(
                f"Termín '{clean_code}' je již přiřazen ke kurzu '{exist_cname}', nikoli k '{requested_course_name}'."
            )
        return exist_cc, exist_cname, exist_cap, exist_tid

    resolved_cc = norm_req_cc or inferred_term_cc or inferred_req_name_cc
    cat = EXAM_COURSE_CATALOG.get(resolved_cc, {})
    resolved_cname = str(requested_course_name or "").strip() or str(cat.get("course_name") or "")
    resolved_cap = int(cat.get("default_capacity") or 12)
    return resolved_cc, resolved_cname, resolved_cap, ""


def _resolve_term_ref_key(term_ref: str) -> str:
    key = str(term_ref or "").strip()
    if not key:
        return ""
    key_up = key.upper()
    m_pub = re.match(r"^TERM-(E2A-EL|E2A-VED)-(\d{4}-\d{2}-\d{2})$", key_up)
    if m_pub:
        cc = "AKAD-E2A-VEDOUCI" if m_pub.group(1) == "E2A-VED" else "AKAD-E2A-ELEKTRO"
        return canonical_exam_term_id(cc, m_pub.group(2)).upper()
    return key_up


def _normalize_term_record(term: Mapping[str, Any]) -> dict[str, Any]:
    c_code = normalize_exam_course_code(str(term.get("course_code") or ""))
    if not c_code:
        raise ValueError("course_code je povinný pro vytvoření zkouškového termínu.")
    exam_date = str(term.get("exam_date") or term.get("date") or "").strip()
    date.fromisoformat(exam_date)
    start_time = normalize_exam_start_time(str(term.get("start_time") or term.get("start_iso") or "09:00"))
    tz_name = str(term.get("timezone_name") or DEFAULT_EXAM_TZ).strip() or DEFAULT_EXAM_TZ
    start_iso = build_exam_start_iso(exam_date, start_time, tz_name)
    term_id = str(term.get("term_id") or "").strip() or canonical_exam_term_id(c_code, exam_date)
    ext_uid = str(term.get("external_uid") or "").strip() or canonical_exam_external_uid(term_id)
    raw_code = str(term.get("term_code") or term.get("code") or "").strip()
    prefix = exam_course_prefix(c_code)
    if not raw_code or _is_ambiguous_date_only_term_code(raw_code) or not raw_code.upper().startswith(prefix + "-"):
        term_code = canonical_exam_term_code(c_code, exam_date, start_time)
    else:
        term_code = raw_code.upper()
    cat = EXAM_COURSE_CATALOG.get(c_code, {})
    status = str(term.get("status") or "ACTIVE").strip().upper() or "ACTIVE"
    now_iso = datetime.now(timezone.utc).isoformat()
    return _attach_term_version({
        "term_id": term_id,
        "external_uid": ext_uid,
        "term_code": term_code,
        "course_code": c_code,
        "course_name": str(term.get("course_name") or cat.get("course_name") or c_code).strip(),
        "exam_date": exam_date,
        "start_time": start_time,
        "timezone_name": tz_name,
        "start_iso": start_iso,
        "duration_minutes": max(60, int(term.get("duration_minutes") or cat.get("duration_minutes") or 180)),
        "capacity": max(1, int(term.get("capacity") or cat.get("default_capacity") or 12)),
        "room": str(term.get("room") or term.get("location") or DEFAULT_EXAM_ROOM).strip(),
        "status": status,
        "cancel_reason": str(term.get("cancel_reason") or "").strip(),
        "cancelled_at": term.get("cancelled_at") or (now_iso if is_term_cancelled(status) else None),
        "updated_at": now_iso,
    })


def build_terminy_schema_ddl(
    schema: str = "polarita_vlna34",
    *,
    include_seed: bool = True,
) -> str:
    """Sestaví idempotentní PostgreSQL DDL pro `skoleni_terminy`, `skoleni_waitlist` a pojistné triggery."""
    sch = _validate_schema_name(schema)
    ddl = (
        f"CREATE TABLE IF NOT EXISTS {sch}.skoleni_terminy (\n"
        "  term_id TEXT PRIMARY KEY,\n"
        "  external_uid TEXT NOT NULL UNIQUE,\n"
        "  term_code TEXT NOT NULL UNIQUE,\n"
        "  course_code TEXT NOT NULL,\n"
        "  course_name TEXT NOT NULL,\n"
        "  exam_date TEXT NOT NULL,\n"
        "  start_time TEXT NOT NULL,\n"
        "  timezone_name TEXT NOT NULL DEFAULT 'Europe/Prague',\n"
        "  start_iso TEXT NOT NULL,\n"
        "  duration_minutes INTEGER NOT NULL DEFAULT 180,\n"
        "  capacity INTEGER NOT NULL DEFAULT 12,\n"
        "  room TEXT NOT NULL,\n"
        "  status TEXT NOT NULL DEFAULT 'ACTIVE',\n"
        "  term_version TEXT NOT NULL DEFAULT '',\n"
        "  cancel_reason TEXT NOT NULL DEFAULT '',\n"
        "  cancelled_at TIMESTAMPTZ,\n"
        "  updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()\n"
        ");\n"
        f"ALTER TABLE {sch}.skoleni_terminy ADD COLUMN IF NOT EXISTS cancelled_at TIMESTAMPTZ;\n"
        f"ALTER TABLE {sch}.skoleni_terminy ADD COLUMN IF NOT EXISTS term_version TEXT NOT NULL DEFAULT '';\n"
        f"CREATE UNIQUE INDEX IF NOT EXISTS skoleni_terminy_active_course_slot_uidx "
        f"ON {sch}.skoleni_terminy (course_code, exam_date, start_time) "
        "WHERE status = 'ACTIVE';\n"
        f"ALTER TABLE {sch}.skoleni_waitlist ADD COLUMN IF NOT EXISTS term_id TEXT NOT NULL DEFAULT '';\n"
        f"ALTER TABLE {sch}.skoleni_waitlist ADD COLUMN IF NOT EXISTS term_version TEXT NOT NULL DEFAULT '';\n"
        f"ALTER TABLE {sch}.skoleni_waitlist ADD COLUMN IF NOT EXISTS course_code TEXT NOT NULL DEFAULT '';\n"
        f"ALTER TABLE {sch}.skoleni_waitlist ADD COLUMN IF NOT EXISTS cancelled_at TIMESTAMPTZ;\n"
        f"ALTER TABLE {sch}.skoleni_waitlist ADD COLUMN IF NOT EXISTS cancel_reason TEXT NOT NULL DEFAULT '';\n"
        f"CREATE OR REPLACE FUNCTION {sch}.fn_guard_waitlist_active_term()\n"
        "RETURNS TRIGGER AS $$\n"
        "DECLARE\n"
        "  v_term_status TEXT;\n"
        "BEGIN\n"
        f"  IF upper(COALESCE(NEW.status, '')) IN {_SQL_ACTIVE_WL_IN} THEN\n"
        "    IF COALESCE(NEW.term_id, '') <> '' THEN\n"
        "      SELECT t.status INTO v_term_status\n"
        f"      FROM {sch}.skoleni_terminy t\n"
        "      WHERE t.term_id = NEW.term_id\n"
        "      LIMIT 1\n"
        "      FOR SHARE;\n"
        "      IF NOT FOUND THEN\n"
        "        RAISE EXCEPTION 'Termín % (term_id=%) nebyl nalezen v autoritativním rozpisu.',\n"
        "          NEW.term_code, NEW.term_id USING ERRCODE = 'check_violation';\n"
        "      END IF;\n"
        "      IF upper(COALESCE(v_term_status, '')) NOT IN ('ACTIVE', 'AKTIVNI') THEN\n"
        "        RAISE EXCEPTION 'Termín % je ve stavu % — nelze rezervovat ani povýšit účastníka na zrušený/uzavřený termín.',\n"
        "          NEW.term_code, v_term_status USING ERRCODE = 'check_violation';\n"
        "      END IF;\n"
        "    ELSE\n"
        "      IF COALESCE(NEW.term_code, '') ~* '^(E2A|VED|EXAM|TERM-E2A-EL|TERM-E2A-VED)-'\n"
        "         OR upper(COALESCE(NEW.course_code, '')) IN ('AKAD-E2A-ELEKTRO', 'AKAD-E2A-VEDOUCI') THEN\n"
        "        RAISE EXCEPTION 'Rezervace zkouškového termínu % vyžaduje platnou vazbu term_id.',\n"
        "          NEW.term_code USING ERRCODE = 'check_violation';\n"
        "      END IF;\n"
        "      SELECT t.status INTO v_term_status\n"
        f"      FROM {sch}.skoleni_terminy t\n"
        "      WHERE t.term_code = NEW.term_code\n"
        "      LIMIT 1\n"
        "      FOR SHARE;\n"
        "      IF FOUND AND upper(COALESCE(v_term_status, '')) NOT IN ('ACTIVE', 'AKTIVNI') THEN\n"
        "        RAISE EXCEPTION 'Termín % je ve stavu % — nelze rezervovat ani povýšit účastníka na zrušený/uzavřený termín.',\n"
        "          NEW.term_code, v_term_status USING ERRCODE = 'check_violation';\n"
        "      END IF;\n"
        "    END IF;\n"
        "  END IF;\n"
        "  RETURN NEW;\n"
        "END;\n"
        "$$ LANGUAGE plpgsql;\n"
        f"DROP TRIGGER IF EXISTS trg_guard_waitlist_active_term ON {sch}.skoleni_waitlist;\n"
        f"CREATE TRIGGER trg_guard_waitlist_active_term\n"
        f"  BEFORE INSERT OR UPDATE OF status, term_id, term_code ON {sch}.skoleni_waitlist\n"
        "  FOR EACH ROW\n"
        f"  EXECUTE FUNCTION {sch}.fn_guard_waitlist_active_term();\n"
        f"CREATE OR REPLACE FUNCTION {sch}.fn_cascade_cancel_term_waitlist()\n"
        "RETURNS TRIGGER AS $$\n"
        "BEGIN\n"
        "  IF upper(COALESCE(NEW.status, '')) NOT IN ('ACTIVE', 'AKTIVNI')\n"
        "     AND upper(COALESCE(OLD.status, 'ACTIVE')) IN ('ACTIVE', 'AKTIVNI') THEN\n"
        f"    UPDATE {sch}.skoleni_waitlist w\n"
        "    SET\n"
        "      status = 'zruseno_terminem',\n"
        "      cancelled_at = COALESCE(w.cancelled_at, NOW()),\n"
        "      cancel_reason = CASE\n"
        "        WHEN COALESCE(w.cancel_reason, '') = '' THEN COALESCE(NULLIF(NEW.cancel_reason, ''), 'Zrušen termín zkoušky')\n"
        "        ELSE w.cancel_reason\n"
        "      END\n"
        "    WHERE ((COALESCE(w.term_id, '') <> '' AND w.term_id = NEW.term_id) OR w.term_code = NEW.term_code)\n"
        f"      AND upper(COALESCE(w.status, '')) IN {_SQL_ACTIVE_WL_IN};\n"
        "  END IF;\n"
        "  RETURN NEW;\n"
        "END;\n"
        "$$ LANGUAGE plpgsql;\n"
        f"DROP TRIGGER IF EXISTS trg_cascade_cancel_term_waitlist ON {sch}.skoleni_terminy;\n"
        f"CREATE TRIGGER trg_cascade_cancel_term_waitlist\n"
        f"  AFTER UPDATE OF status ON {sch}.skoleni_terminy\n"
        "  FOR EACH ROW\n"
        f"  EXECUTE FUNCTION {sch}.fn_cascade_cancel_term_waitlist();\n"
    )
    if include_seed:
        seed_terms = load_canonical_exam_terms_2027()
        seed_values = ",\n".join(
            "("
            + ", ".join([
                _sql_lit(t["term_id"]),
                _sql_lit(t["external_uid"]),
                _sql_lit(t["term_code"]),
                _sql_lit(t["course_code"]),
                _sql_lit(t["course_name"]),
                _sql_lit(t["exam_date"]),
                _sql_lit(t["start_time"]),
                _sql_lit(t["timezone_name"]),
                _sql_lit(t["start_iso"]),
                _sql_int(t["duration_minutes"]),
                _sql_int(t["capacity"]),
                _sql_lit(t["room"]),
                _sql_lit(t["status"]),
                _sql_lit(t.get("term_version") or compute_exam_term_version(t)),
                _sql_lit(t.get("cancel_reason") or ""),
            ])
            + ")"
            for t in seed_terms
        )
        if seed_values:
            ddl += (
                f"INSERT INTO {sch}.skoleni_terminy (\n"
                "  term_id, external_uid, term_code, course_code, course_name, exam_date, start_time,\n"
                "  timezone_name, start_iso, duration_minutes, capacity, room, status, term_version, cancel_reason\n"
                ") VALUES\n"
                + seed_values
                + "\nON CONFLICT (term_id) DO NOTHING;\n"
            )
    return ddl


class InMemoryTerminyService:
    """In-memory implementace životního cyklu zkouškových termínů a FIFO waitlistu."""

    def __init__(self, state: dict[str, Any], lock: threading.RLock) -> None:
        self.state = state
        self._lock = lock
        self.state.setdefault("skoleni_terminy", load_canonical_exam_terms_2027())
        self.state.setdefault("skoleni_waitlist", [])

    def _find_term_unlocked(self, term_ref: str) -> dict[str, Any] | None:
        key_up = _resolve_term_ref_key(term_ref)
        if not key_up:
            return None
        for raw in self.state.get("skoleni_terminy", []):
            if (
                str(raw.get("term_id") or "").upper() == key_up
                or str(raw.get("term_code") or "").upper() == key_up
                or str(raw.get("published_code") or "").upper() == key_up
                or str(raw.get("external_uid") or "").upper() == key_up
            ):
                return raw
        return None

    def _find_stale_term_candidate_unlocked(
        self,
        term_code: str,
        *,
        course_code: str = "",
        course_name: str = "",
    ) -> dict[str, Any] | None:
        derived_tid = _extract_exam_term_id_from_code(term_code)
        if derived_tid:
            found = self._find_term_unlocked(derived_tid)
            if found is not None:
                return found
        m_code = _EXAM_CODE_TIME_RE.match(str(term_code or "").strip().upper())
        if m_code:
            inferred_cc = normalize_exam_course_code(m_code.group(1)) or _infer_course_code(
                course_code=course_code, course_name=course_name, term_code=term_code
            )
            exam_date = m_code.group(2)
            for raw in self.state.get("skoleni_terminy", []):
                if (
                    normalize_exam_course_code(str(raw.get("course_code") or "")) == inferred_cc
                    and str(raw.get("exam_date") or "") == exam_date
                ):
                    return raw
        return None

    def _matches_term(self, wl_row: Mapping[str, Any], term_id: str, term_code: str) -> bool:
        wl_tid = str(wl_row.get("term_id") or "")
        wl_code = str(wl_row.get("term_code") or "")
        return bool((term_id and wl_tid == term_id) or (term_code and wl_code == term_code))

    def list_exam_terms(
        self,
        course_code: str | None = None,
        *,
        active_only: bool = True,
    ) -> list[dict[str, Any]]:
        norm_cc = normalize_exam_course_code(course_code or "") if course_code else ""
        with self._lock:
            rows = []
            for raw in self.state.get("skoleni_terminy", []):
                status = str(raw.get("status") or "ACTIVE").upper()
                if active_only and not is_term_active(status):
                    continue
                if norm_cc and normalize_exam_course_code(str(raw.get("course_code") or "")) != norm_cc:
                    continue
                item = _attach_term_version(deepcopy(raw))
                t_code = str(item.get("term_code") or "")
                t_id = str(item.get("term_id") or "")
                wl_rows = [
                    w for w in self.state.get("skoleni_waitlist", [])
                    if self._matches_term(w, t_id, t_code)
                ]
                confirmed_cnt = sum(
                    1 for w in wl_rows if str(w.get("status") or "").upper() in CONFIRMED_WAITLIST_STATUSES
                )
                waitlisted_cnt = sum(
                    1 for w in wl_rows if str(w.get("status") or "").upper() in WAITLISTED_WAITLIST_STATUSES
                )
                item["confirmed_count"] = confirmed_cnt
                item["waitlisted_count"] = waitlisted_cnt
                item["available_seats"] = max(0, int(item.get("capacity") or 12) - confirmed_cnt) if is_term_active(status) else 0
                rows.append(item)
        rows.sort(key=lambda r: (str(r.get("exam_date") or ""), str(r.get("start_time") or ""), str(r.get("course_code") or ""), str(r.get("term_id") or "")))
        return rows

    def get_exam_term(self, term_ref: str) -> dict[str, Any] | None:
        with self._lock:
            found = self._find_term_unlocked(term_ref)
            return _attach_term_version(deepcopy(found)) if found is not None else None

    def create_exam_term(self, term: Mapping[str, Any]) -> dict[str, Any]:
        return self.upsert_exam_term(term)

    def _promote_waitlist_to_capacity_unlocked(
        self,
        term_id: str,
        term_code: str,
        capacity: int,
        *,
        exclude_email: str = "",
    ) -> list[str]:
        """Povýší čekající účastníky v přísném FIFO pořadí do volné kapacity aktivního termínu."""
        term_rows = sorted(
            (r for r in self.state.get("skoleni_waitlist", []) if self._matches_term(r, term_id, term_code)),
            key=lambda r: (str(r.get("created_at") or ""), int(r["id"])),
        )
        confirmed_cnt = sum(
            1 for r in term_rows if str(r.get("status") or "").upper() in CONFIRMED_WAITLIST_STATUSES
        )
        free_seats = max(0, int(capacity) - confirmed_cnt)
        if free_seats <= 0:
            return []
        excl = exclude_email.strip().lower()
        promoted: list[str] = []
        for r in term_rows:
            if free_seats <= 0:
                break
            if str(r.get("status") or "").upper() not in WAITLISTED_WAITLIST_STATUSES:
                continue
            if excl and str(r.get("participant_email") or "").strip().lower() == excl:
                continue
            r["status"] = "CONFIRMED"
            promoted.append(str(r["participant_email"]))
            free_seats -= 1
        return promoted

    def upsert_exam_term(self, term: Mapping[str, Any]) -> dict[str, Any]:
        rec = _normalize_term_record(term)
        term_id = rec["term_id"]
        term_code = rec["term_code"]
        c_code = rec["course_code"]
        exam_date = rec["exam_date"]
        start_time = rec["start_time"]
        with self._lock:
            terms = self.state.setdefault("skoleni_terminy", [])
            for idx, existing in enumerate(terms):
                if str(existing.get("term_id")) == term_id:
                    old_code = str(existing.get("term_code") or "")
                    old_active = is_term_active(existing.get("status"))
                    matched_wl = [
                        wl for wl in self.state.get("skoleni_waitlist", [])
                        if self._matches_term(wl, term_id, old_code or term_code)
                    ]
                    confirmed_cnt = sum(
                        1 for wl in matched_wl if str(wl.get("status") or "").upper() in CONFIRMED_WAITLIST_STATUSES
                    )
                    if is_term_active(rec["status"]) and int(rec["capacity"]) < confirmed_cnt:
                        raise TermConflictError(
                            f"Kapacitu termínu {term_id} nelze snížit na {rec['capacity']} — obsazeno je již "
                            f"{confirmed_cnt} potvrzených míst (minimum je {confirmed_cnt}).",
                            reason="capacity_below_confirmed",
                            current_term=_attach_term_version(deepcopy(existing)),
                            actual_version=compute_exam_term_version(existing),
                        )
                    terms[idx] = rec
                    for wl in matched_wl:
                        wl["term_id"] = term_id
                        wl["term_code"] = term_code
                        wl["course_code"] = c_code
                        wl["course_name"] = rec["course_name"]
                        wl["capacity"] = rec["capacity"]
                        wl["exam_date"] = exam_date
                        wl["start_time"] = start_time
                        wl["room"] = rec["room"]
                    if old_active and is_term_cancelled(rec["status"]):
                        self._close_waitlist_for_cancelled_term_unlocked(
                            term_id, term_code, reason=rec["cancel_reason"]
                        )
                    elif is_term_active(rec["status"]):
                        self._promote_waitlist_to_capacity_unlocked(term_id, term_code, int(rec["capacity"]))
                    return deepcopy(rec)
            terms.append(rec)
            return deepcopy(rec)

    def reschedule_exam_term(
        self,
        term_ref: str,
        *,
        new_date: str | None = None,
        new_start_time: str | None = None,
        new_room: str | None = None,
    ) -> dict[str, Any]:
        with self._lock:
            target = self._find_term_unlocked(term_ref)
            if target is None:
                raise ValueError(f"Termín '{term_ref}' nebyl nalezen.")
            if not is_term_active(target.get("status")):
                raise ValueError(f"Zrušený termín '{term_ref}' nelze přesunout.")

            eff_date = str(new_date).strip() if new_date else str(target["exam_date"])
            date.fromisoformat(eff_date)
            eff_time = normalize_exam_start_time(new_start_time) if new_start_time else str(target["start_time"])
            eff_room = str(new_room).strip() if new_room else str(target.get("room") or DEFAULT_EXAM_ROOM)
            c_code = str(target["course_code"])
            term_id = str(target["term_id"])

            for other in self.state.get("skoleni_terminy", []):
                if str(other.get("term_id")) == term_id:
                    continue
                if not is_term_active(other.get("status")):
                    continue
                if (
                    str(other.get("course_code")) == c_code
                    and str(other.get("exam_date")) == eff_date
                    and str(other.get("start_time")) == eff_time
                ):
                    raise ValueError(
                        f"Kurz {c_code} již má aktivní termín {eff_date} {eff_time} ({other.get('term_code')})."
                    )

            old_code = str(target["term_code"])
            new_code = canonical_exam_term_code(c_code, eff_date, eff_time)
            tz_name = str(target.get("timezone_name") or DEFAULT_EXAM_TZ)
            target["exam_date"] = eff_date
            target["start_time"] = eff_time
            target["start_iso"] = build_exam_start_iso(eff_date, eff_time, tz_name)
            target["room"] = eff_room
            target["term_code"] = new_code
            target["updated_at"] = datetime.now(timezone.utc).isoformat()
            _attach_term_version(target)

            for wl in self.state.get("skoleni_waitlist", []):
                if self._matches_term(wl, term_id, old_code):
                    wl["term_id"] = term_id
                    wl["term_code"] = new_code
                    wl["course_code"] = c_code
                    wl["exam_date"] = eff_date
                    wl["start_time"] = eff_time
                    wl["room"] = eff_room

            return deepcopy(target)

    def _close_waitlist_for_cancelled_term_unlocked(
        self,
        term_id: str,
        term_code: str,
        *,
        reason: str = "",
    ) -> dict[str, Any]:
        now_iso = datetime.now(timezone.utc).isoformat()
        eff_reason = str(reason or "").strip() or "Zrušen termín zkoušky"
        confirmed_emails: list[str] = []
        waitlisted_emails: list[str] = []
        for wl in self.state.get("skoleni_waitlist", []):
            if not self._matches_term(wl, term_id, term_code):
                continue
            prev = str(wl.get("status") or "").strip().upper()
            if prev not in ACTIVE_WAITLIST_STATUSES:
                continue
            email = str(wl.get("participant_email") or "")
            if prev in CONFIRMED_WAITLIST_STATUSES:
                confirmed_emails.append(email)
            elif prev in WAITLISTED_WAITLIST_STATUSES:
                waitlisted_emails.append(email)
            wl["status"] = "zruseno_terminem"
            wl["cancelled_at"] = wl.get("cancelled_at") or now_iso
            if not str(wl.get("cancel_reason") or "").strip():
                wl["cancel_reason"] = eff_reason
        return {
            "affected_confirmed_count": len(confirmed_emails),
            "affected_waitlisted_count": len(waitlisted_emails),
            "affected_total_count": len(confirmed_emails) + len(waitlisted_emails),
            "affected_confirmed_emails": confirmed_emails,
            "affected_waitlisted_emails": waitlisted_emails,
            "affected_emails": confirmed_emails + waitlisted_emails,
        }

    def cancel_exam_term(self, term_ref: str, *, reason: str = "") -> dict[str, Any]:
        clean_reason = str(reason or "").strip()
        with self._lock:
            target = self._find_term_unlocked(term_ref)
            if target is None:
                raise ValueError(f"Termín '{term_ref}' nebyl nalezen.")
            now_iso = datetime.now(timezone.utc).isoformat()
            term_id = str(target.get("term_id") or "")
            term_code = str(target.get("term_code") or "")
            affected = self._close_waitlist_for_cancelled_term_unlocked(
                term_id, term_code, reason=clean_reason
            )
            target["status"] = "CANCELLED"
            target["cancel_reason"] = clean_reason
            target["cancelled_at"] = target.get("cancelled_at") or now_iso
            target["updated_at"] = now_iso
            _attach_term_version(target)
            result = deepcopy(target)
            result.update(affected)
            return result

    def list_waitlist(
        self,
        term_code: str | None = None,
        *,
        course_code: str | None = None,
    ) -> list[dict[str, Any]]:
        norm_cc = normalize_exam_course_code(course_code or "") if course_code else ""
        with self._lock:
            terms_by_id = {str(t["term_id"]): t for t in self.state.get("skoleni_terminy", [])}
            terms_by_code = {str(t["term_code"]).upper(): t for t in self.state.get("skoleni_terminy", [])}
            rows: list[dict[str, Any]] = []
            for r in self.state["skoleni_waitlist"]:
                if term_code is not None and r["term_code"] != term_code and str(r.get("term_id") or "") != term_code:
                    continue
                rec = deepcopy(r)
                linked = terms_by_id.get(str(rec.get("term_id") or "")) or terms_by_code.get(str(rec.get("term_code") or "").upper())
                if linked is not None:
                    rec["term_id"] = linked["term_id"]
                    rec["external_uid"] = linked["external_uid"]
                    rec["term_code"] = linked["term_code"]
                    rec["course_code"] = linked["course_code"]
                    rec["course_name"] = linked["course_name"]
                    rec["exam_date"] = linked["exam_date"]
                    rec["start_time"] = linked["start_time"]
                    rec["start_iso"] = linked["start_iso"]
                    rec["room"] = linked["room"]
                    rec["term_status"] = linked["status"]
                    rec["term_version"] = compute_exam_term_version(linked)
                if norm_cc and normalize_exam_course_code(str(rec.get("course_code") or "")) != norm_cc:
                    continue
                rows.append(rec)
        rows.sort(key=lambda r: int(r["id"]))
        return rows

    def enroll_waitlist_atomic(
        self,
        *,
        term_code: str = "",
        term_id: str = "",
        expected_term_version: str = "",
        course_name: str = "",
        capacity: int = 12,
        participant_email: str,
        participant_name: str,
        course_code: str = "",
    ) -> dict[str, Any]:
        norm_email = participant_email.strip().lower()
        clean_term_code = str(term_code or "").strip()
        clean_term_id = str(term_id or "").strip()
        clean_exp_ver = str(expected_term_version or "").strip()
        with self._lock:
            auth_term = self._find_term_unlocked(clean_term_id) if clean_term_id else None
            if auth_term is None and not clean_term_id and clean_term_code:
                auth_term = self._find_term_unlocked(clean_term_code)
            stale_candidate = (
                self._find_stale_term_candidate_unlocked(
                    clean_term_code, course_code=course_code, course_name=course_name
                )
                if auth_term is None and clean_term_code
                else None
            )
            effective_code = str(auth_term["term_code"]) if auth_term is not None else clean_term_code
            term_rows = [
                r for r in self.state["skoleni_waitlist"]
                if self._matches_term(r, str(auth_term["term_id"]) if auth_term else clean_term_id, effective_code)
            ]
            resolved_cc, resolved_cname, resolved_cap, resolved_tid = _validate_term_booking_identity(
                term_code=clean_term_code,
                term_id=clean_term_id,
                expected_term_version=clean_exp_ver,
                requested_course_code=course_code,
                requested_course_name=course_name,
                authoritative_term=auth_term,
                stale_candidate_term=stale_candidate,
                existing_term_rows=term_rows,
            )
            resolved_version = compute_exam_term_version(auth_term) if auth_term is not None else ""
            eff_cap = int(auth_term["capacity"]) if auth_term is not None else (
                int(term_rows[0]["capacity"]) if term_rows else int(capacity or resolved_cap)
            )
            eff_course = resolved_cname or (term_rows[0]["course_name"] if term_rows else course_name) or effective_code
            # Přísné FIFO: pokud na termínu existují starší čekatelé a volná místa, napřed povýšíme je.
            if auth_term is None or is_term_active(auth_term.get("status")):
                self._promote_waitlist_to_capacity_unlocked(
                    resolved_tid, effective_code, eff_cap, exclude_email=norm_email
                )
            existing = next((r for r in term_rows if r["participant_email"].lower() == norm_email), None)
            if existing is not None:
                prev_status_up = str(existing.get("status") or "").strip().upper()
                existing["participant_name"] = participant_name
                if resolved_tid:
                    existing["term_id"] = resolved_tid
                if resolved_version:
                    existing["term_version"] = resolved_version
                if resolved_cc:
                    existing["course_code"] = resolved_cc
                if prev_status_up in CONFIRMED_WAITLIST_STATUSES:
                    return {**deepcopy(existing), "already_confirmed": True}
                confirmed_cnt = sum(1 for r in term_rows if str(r["status"]).upper() in CONFIRMED_WAITLIST_STATUSES)
                existing["status"] = "CONFIRMED" if confirmed_cnt < eff_cap else "WAITLISTED"
                existing["cancelled_at"] = None
                existing["cancel_reason"] = ""
                if prev_status_up in CANCELLED_WAITLIST_STATUSES:
                    now_dt = datetime.now(timezone.utc)
                    max_dt = now_dt
                    for tr in term_rows:
                        raw_ts = str(tr.get("created_at") or "").strip()
                        if not raw_ts:
                            continue
                        try:
                            parsed_ts = datetime.fromisoformat(raw_ts.replace("Z", "+00:00"))
                            if parsed_ts.tzinfo is None:
                                parsed_ts = parsed_ts.replace(tzinfo=timezone.utc)
                            if parsed_ts >= max_dt:
                                max_dt = parsed_ts + timedelta(microseconds=1)
                        except ValueError:
                            continue
                    existing["created_at"] = max(now_dt, max_dt).isoformat()
                return {**deepcopy(existing), "already_confirmed": False}
            confirmed_cnt = sum(1 for r in term_rows if str(r["status"]).upper() in CONFIRMED_WAITLIST_STATUSES)
            status = "CONFIRMED" if confirmed_cnt < eff_cap else "WAITLISTED"
            next_id = max((int(r["id"]) for r in self.state["skoleni_waitlist"]), default=0) + 1
            rec: dict[str, Any] = {
                "id": next_id,
                "term_id": resolved_tid,
                "term_version": resolved_version,
                "term_code": effective_code,
                "course_code": resolved_cc,
                "course_name": eff_course,
                "capacity": eff_cap,
                "participant_email": norm_email,
                "participant_name": participant_name,
                "status": status,
                "cancelled_at": None,
                "cancel_reason": "",
                "created_at": datetime.now(timezone.utc).isoformat(),
            }
            if auth_term is not None:
                rec["exam_date"] = auth_term["exam_date"]
                rec["start_time"] = auth_term["start_time"]
                rec["start_iso"] = auth_term["start_iso"]
                rec["room"] = auth_term["room"]
                rec["external_uid"] = auth_term["external_uid"]
            self.state["skoleni_waitlist"].append(rec)
            return {**deepcopy(rec), "already_confirmed": False}

    def promote_next_waitlist(self, term_ref: str) -> str | None:
        """Povýší prvního čekajícího účastníka (FIFO), výhradně pokud je termín ACTIVE."""
        with self._lock:
            auth_term = self._find_term_unlocked(term_ref)
            if auth_term is not None and not is_term_active(auth_term.get("status")):
                return None
            eff_tid = str(auth_term["term_id"]) if auth_term is not None else ""
            eff_code = str(auth_term["term_code"]) if auth_term is not None else str(term_ref or "").strip()
            term_rows = sorted(
                (r for r in self.state["skoleni_waitlist"] if self._matches_term(r, eff_tid, eff_code)),
                key=lambda r: (str(r.get("created_at") or ""), int(r["id"])),
            )
            if not term_rows:
                return None
            eff_cap = int(auth_term["capacity"]) if auth_term is not None else int(term_rows[0].get("capacity") or 1)
            confirmed_cnt = sum(1 for r in term_rows if str(r.get("status") or "").upper() in CONFIRMED_WAITLIST_STATUSES)
            if confirmed_cnt >= eff_cap:
                return None
            nxt = next(
                (r for r in term_rows if str(r.get("status") or "").upper() in WAITLISTED_WAITLIST_STATUSES),
                None,
            )
            if nxt is None:
                return None
            nxt["status"] = "CONFIRMED"
            return str(nxt["participant_email"])

    def cancel_waitlist_atomic(
        self,
        *,
        term_code: str = "",
        participant_email: str,
        term_id: str = "",
        expected_term_version: str = "",
    ) -> dict[str, Any]:
        norm_email = participant_email.strip().lower()
        clean_ref = str(term_code or "").strip()
        clean_tid = str(term_id or "").strip()
        clean_exp_ver = str(expected_term_version or "").strip()
        with self._lock:
            auth_term = self._find_term_unlocked(clean_tid) if clean_tid else None
            if auth_term is None and not clean_tid and clean_ref:
                auth_term = self._find_term_unlocked(clean_ref)
            if auth_term is None:
                stale_candidate = self._find_stale_term_candidate_unlocked(clean_ref) if clean_ref else None
                if stale_candidate is not None:
                    actual_ver = compute_exam_term_version(stale_candidate)
                    cand_with_ver = {**deepcopy(stale_candidate), "term_version": actual_ver}
                    raise TermConflictError(
                        f"Termín zkoušky '{clean_ref}' byl mezitím přesunut na "
                        f"{stale_candidate['exam_date']} {stale_candidate['start_time']} "
                        f"({stale_candidate['term_code']}). Potvrďte prosím odhlášení na aktuálním termínu.",
                        reason="stale_term_code",
                        current_term=cand_with_ver,
                        expected_version=clean_exp_ver,
                        actual_version=actual_ver,
                    )
                if clean_tid or clean_exp_ver:
                    raise TermConflictError(
                        f"Termín zkoušky '{clean_tid or clean_ref}' nebyl v autoritativním rozpisu nalezen.",
                        reason="missing_term_link",
                        current_term=None,
                        expected_version=clean_exp_ver,
                        actual_version="",
                    )
            else:
                actual_ver = compute_exam_term_version(auth_term)
                term_with_ver = {**deepcopy(auth_term), "term_version": actual_ver}
                if clean_exp_ver and clean_exp_ver != actual_ver:
                    raise TermConflictError(
                        f"Termín zkoušky {auth_term['term_id']} byl mezi otevřením a odesláním formuláře změněn "
                        f"(aktuálně {auth_term['exam_date']} {auth_term['start_time']}, {auth_term['term_code']}). "
                        "Potvrďte prosím odhlášení na aktuálním termínu.",
                        reason="term_changed" if is_term_active(auth_term.get("status")) else "term_cancelled",
                        current_term=term_with_ver,
                        expected_version=clean_exp_ver,
                        actual_version=actual_ver,
                    )
                if (
                    clean_ref
                    and clean_ref.upper() != str(auth_term["term_code"]).upper()
                    and not _is_published_alias_for_term(clean_ref, auth_term)
                ):
                    raise TermConflictError(
                        f"Kód termínu '{clean_ref}' je zastaralý — zkouška {auth_term['term_id']} má nyní kód "
                        f"{auth_term['term_code']} ({auth_term['exam_date']} {auth_term['start_time']}). "
                        "Potvrďte prosím odhlášení na aktuálním termínu.",
                        reason="stale_term_code",
                        current_term=term_with_ver,
                        expected_version=clean_exp_ver,
                        actual_version=actual_ver,
                    )
            term_is_cancelled = auth_term is not None and not is_term_active(auth_term.get("status"))
            eff_tid = str(auth_term["term_id"]) if auth_term is not None else clean_tid
            eff_code = str(auth_term["term_code"]) if auth_term is not None else clean_ref
            term_rows = sorted(
                (r for r in self.state["skoleni_waitlist"] if self._matches_term(r, eff_tid, eff_code)),
                key=lambda r: (str(r.get("created_at") or ""), int(r["id"])),
            )
            eff_cap = int(auth_term["capacity"]) if auth_term is not None else (int(term_rows[0]["capacity"]) if term_rows else 1)
            target = next(
                (
                    r for r in term_rows
                    if r["participant_email"].lower() == norm_email
                    and str(r.get("status") or "").upper() in ACTIVE_WAITLIST_STATUSES
                ),
                None,
            )
            if target is None:
                already_cancelled = any(
                    r["participant_email"].lower() == norm_email
                    and str(r.get("status") or "").upper() in CANCELLED_WAITLIST_STATUSES
                    for r in term_rows
                )
                return {
                    "found": False,
                    "already_cancelled": already_cancelled,
                    "freed_seat": False,
                    "promoted_email": None,
                    "term_cancelled": term_is_cancelled,
                }
            was_confirmed = str(target.get("status") or "").upper() in CONFIRMED_WAITLIST_STATUSES
            target["status"] = "CANCELLED"
            target["cancelled_at"] = datetime.now(timezone.utc).isoformat()
            target["cancel_reason"] = "Účastník se odhlásil"
            promoted_email = None
            if was_confirmed and not term_is_cancelled:
                confirmed_cnt = sum(
                    1 for r in term_rows if str(r.get("status") or "").upper() in CONFIRMED_WAITLIST_STATUSES
                )
                if confirmed_cnt < eff_cap:
                    nxt = next(
                        (r for r in term_rows if str(r.get("status") or "").upper() in WAITLISTED_WAITLIST_STATUSES),
                        None,
                    )
                    if nxt is not None:
                        nxt["status"] = "CONFIRMED"
                        promoted_email = nxt["participant_email"]
            return {
                "found": True,
                "already_cancelled": False,
                "freed_seat": was_confirmed and not term_is_cancelled,
                "promoted_email": promoted_email,
                "term_cancelled": term_is_cancelled,
            }

    def enroll_waitlist(
        self,
        *,
        term_code: str,
        course_name: str,
        capacity: int,
        participant_email: str,
        participant_name: str,
        status: str,
    ) -> dict[str, Any]:
        with self._lock:
            auth_term = self._find_term_unlocked(term_code)
            if auth_term is not None and not is_term_active(auth_term.get("status")):
                raise ValueError(
                    f"Termín '{term_code}' ({auth_term['term_id']}) je ve stavu {auth_term['status']} a nelze se na něj přihlásit."
                )
            for row in self.state["skoleni_waitlist"]:
                if row["term_code"] == term_code and row["participant_email"] == participant_email:
                    row["participant_name"] = participant_name
                    if str(row["status"]).upper() not in CONFIRMED_WAITLIST_STATUSES:
                        row["status"] = status
                    return deepcopy(row)
            next_id = max((int(r["id"]) for r in self.state["skoleni_waitlist"]), default=0) + 1
            rec = {
                "id": next_id,
                "term_id": str(auth_term["term_id"]) if auth_term else "",
                "term_code": term_code,
                "course_code": str(auth_term["course_code"]) if auth_term else "",
                "course_name": course_name,
                "capacity": int(capacity),
                "participant_email": participant_email,
                "participant_name": participant_name,
                "status": status,
                "cancelled_at": None,
                "cancel_reason": "",
                "created_at": datetime.now(timezone.utc).isoformat(),
            }
            self.state["skoleni_waitlist"].append(rec)
            return deepcopy(rec)

    def update_waitlist_status(self, entry_id: int, status: str) -> None:
        norm_st = str(status or "").strip().upper()
        with self._lock:
            for row in self.state["skoleni_waitlist"]:
                if int(row["id"]) == int(entry_id):
                    if norm_st in ACTIVE_WAITLIST_STATUSES:
                        auth_term = self._find_term_unlocked(str(row.get("term_id") or row.get("term_code") or ""))
                        if auth_term is not None and not is_term_active(auth_term.get("status")):
                            raise ValueError(
                                f"Termín '{row.get('term_code')}' je ve stavu {auth_term['status']} — nelze nastavit aktivní stav {status}."
                            )
                    row["status"] = status
                    return


class PgTerminyService:
    """Produkční PostgreSQL implementace životního cyklu termínů a FIFO waitlistu."""

    def __init__(
        self,
        *,
        run_sql: Callable[[str], str],
        query_json: Callable[[str], list[dict[str, Any]]],
        schema: str = "polarita_vlna34",
        include_seed: bool = True,
    ) -> None:
        self._run_sql = run_sql
        self._query_json = query_json
        self.schema = _validate_schema_name(schema)
        self._include_seed = include_seed
        self._ready = False

    def ensure_schema(self, *, force: bool = False) -> None:
        if self._ready and not force:
            return
        ddl = build_terminy_schema_ddl(self.schema, include_seed=self._include_seed)
        self._run_sql(ddl)
        self._ready = True

    def list_exam_terms(
        self,
        course_code: str | None = None,
        *,
        active_only: bool = True,
    ) -> list[dict[str, Any]]:
        self.ensure_schema()
        sch = self.schema
        clauses: list[str] = []
        if active_only:
            clauses.append("t.status = 'ACTIVE'")
        if course_code:
            norm_cc = normalize_exam_course_code(course_code)
            clauses.append("t.course_code = " + _sql_lit(norm_cc))
        where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        rows = self._query_json(
            "SELECT t.term_id, t.external_uid, t.term_code, t.course_code, t.course_name, "
            "t.exam_date, t.start_time, t.timezone_name, t.start_iso, t.duration_minutes, "
            "t.capacity, t.room, t.status, t.term_version, t.cancel_reason, t.cancelled_at, t.updated_at, "
            f"coalesce((SELECT count(*) FROM {sch}.skoleni_waitlist w "
            f"  WHERE ((w.term_id <> '' AND w.term_id = t.term_id) OR w.term_code = t.term_code) "
            f"    AND upper(w.status) IN {_SQL_CONFIRMED_IN}), 0)::int AS confirmed_count, "
            f"coalesce((SELECT count(*) FROM {sch}.skoleni_waitlist w "
            f"  WHERE ((w.term_id <> '' AND w.term_id = t.term_id) OR w.term_code = t.term_code) "
            f"    AND upper(w.status) IN {_SQL_WAITLISTED_IN}), 0)::int AS waitlisted_count, "
            f"CASE WHEN upper(t.status) IN ('ACTIVE','AKTIVNI') THEN GREATEST(0, t.capacity - coalesce((SELECT count(*) FROM {sch}.skoleni_waitlist w "
            f"  WHERE ((w.term_id <> '' AND w.term_id = t.term_id) OR w.term_code = t.term_code) "
            f"    AND upper(w.status) IN {_SQL_CONFIRMED_IN}), 0))::int ELSE 0 END AS available_seats "
            f"FROM {sch}.skoleni_terminy t"
            + where
            + " ORDER BY t.exam_date ASC, t.start_time ASC, t.course_code ASC, t.term_id ASC"
        )
        return [_attach_term_version(dict(r)) for r in rows]

    def get_exam_term(self, term_ref: str) -> dict[str, Any] | None:
        key_up = _resolve_term_ref_key(term_ref)
        if not key_up:
            return None
        self.ensure_schema()
        sch = self.schema
        k_up = _sql_lit(key_up)
        rows = self._query_json(
            "SELECT term_id, external_uid, term_code, course_code, course_name, exam_date, start_time, "
            "timezone_name, start_iso, duration_minutes, capacity, room, status, term_version, cancel_reason, cancelled_at, updated_at "
            f"FROM {sch}.skoleni_terminy "
            f"WHERE upper(term_id) = {k_up} OR upper(term_code) = {k_up} OR upper(external_uid) = {k_up} "
            "LIMIT 1"
        )
        return _attach_term_version(dict(rows[0])) if rows else None

    def _find_stale_term_candidate(
        self,
        term_code: str,
        *,
        course_code: str = "",
        course_name: str = "",
    ) -> dict[str, Any] | None:
        derived_tid = _extract_exam_term_id_from_code(term_code)
        if derived_tid:
            found = self.get_exam_term(derived_tid)
            if found is not None:
                return found
        m_code = _EXAM_CODE_TIME_RE.match(str(term_code or "").strip().upper())
        if m_code:
            inferred_cc = normalize_exam_course_code(m_code.group(1)) or _infer_course_code(
                course_code=course_code, course_name=course_name, term_code=term_code
            )
            exam_date = m_code.group(2)
            if inferred_cc:
                self.ensure_schema()
                sch = self.schema
                rows = self._query_json(
                    "SELECT term_id, external_uid, term_code, course_code, course_name, exam_date, start_time, "
                    "timezone_name, start_iso, duration_minutes, capacity, room, status, term_version, cancel_reason, cancelled_at, updated_at "
                    f"FROM {sch}.skoleni_terminy "
                    f"WHERE course_code = {_sql_lit(inferred_cc)} AND exam_date = {_sql_lit(exam_date)} "
                    "ORDER BY updated_at DESC LIMIT 1"
                )
                if rows:
                    return _attach_term_version(dict(rows[0]))
        return None

    def create_exam_term(self, term: Mapping[str, Any]) -> dict[str, Any]:
        return self.upsert_exam_term(term)

    def upsert_exam_term(self, term: Mapping[str, Any]) -> dict[str, Any]:
        self.ensure_schema()
        rec = _normalize_term_record(term)
        sch = self.schema
        tid_lit = _sql_lit(rec["term_id"])
        code_lit = _sql_lit(rec["term_code"])
        cap_int = _sql_int(rec["capacity"])
        cap_guard_sql = ""
        fifo_promote_sql = ""
        if is_term_active(rec["status"]):
            cap_guard_sql = (
                "DO $$\n"
                "DECLARE\n"
                "  v_conf INT;\n"
                "BEGIN\n"
                f"  SELECT count(*)::int INTO v_conf FROM {sch}.skoleni_waitlist w\n"
                f"  WHERE ((w.term_id <> '' AND w.term_id = {tid_lit}) OR w.term_code = {code_lit})\n"
                f"    AND upper(w.status) IN {_SQL_CONFIRMED_IN};\n"
                f"  IF {cap_int} < v_conf THEN\n"
                "    RAISE EXCEPTION 'Kapacitu termínu % nelze snížit na % — obsazeno je již % potvrzených míst (minimum je %).',\n"
                f"      {tid_lit}, {cap_int}, v_conf, v_conf USING ERRCODE = 'check_violation';\n"
                "  END IF;\n"
                "END $$;\n"
            )
            fifo_promote_sql = (
                f"UPDATE {sch}.skoleni_waitlist SET status = 'CONFIRMED'\n"
                "WHERE id IN (\n"
                f"  SELECT w.id FROM {sch}.skoleni_waitlist w\n"
                f"  WHERE ((w.term_id <> '' AND w.term_id = {tid_lit}) OR w.term_code = {code_lit})\n"
                f"    AND upper(w.status) IN {_SQL_WAITLISTED_IN}\n"
                "  ORDER BY w.created_at ASC, w.id ASC\n"
                f"  LIMIT GREATEST(0, {cap_int} - (\n"
                f"    SELECT count(*)::int FROM {sch}.skoleni_waitlist c\n"
                f"    WHERE ((c.term_id <> '' AND c.term_id = {tid_lit}) OR c.term_code = {code_lit})\n"
                f"      AND upper(c.status) IN {_SQL_CONFIRMED_IN}\n"
                "  ))\n"
                "  FOR UPDATE SKIP LOCKED\n"
                ");\n"
            )
        sql = (
            "BEGIN;\n"
            "SELECT pg_advisory_xact_lock(hashtext(" + _sql_lit("skoleni_waitlist:" + rec["term_id"]) + "));\n"
            f"SELECT term_id FROM {sch}.skoleni_terminy WHERE term_id = {tid_lit} FOR UPDATE;\n"
            f"SELECT id FROM {sch}.skoleni_waitlist WHERE (term_id <> '' AND term_id = {tid_lit}) OR term_code = {code_lit} FOR UPDATE;\n"
            + cap_guard_sql
            + f"INSERT INTO {sch}.skoleni_terminy (\n"
            "  term_id, external_uid, term_code, course_code, course_name, exam_date, start_time,\n"
            "  timezone_name, start_iso, duration_minutes, capacity, room, status, term_version, cancel_reason, cancelled_at, updated_at\n"
            ") VALUES (\n"
            f"  {tid_lit}, {_sql_lit(rec['external_uid'])}, {code_lit}, {_sql_lit(rec['course_code'])}, "
            f"{_sql_lit(rec['course_name'])}, {_sql_lit(rec['exam_date'])}, {_sql_lit(rec['start_time'])}, "
            f"{_sql_lit(rec['timezone_name'])}, {_sql_lit(rec['start_iso'])}, {_sql_int(rec['duration_minutes'])}, "
            f"{cap_int}, {_sql_lit(rec['room'])}, {_sql_lit(rec['status'])}, "
            f"{_sql_lit(rec['term_version'])}, {_sql_lit(rec['cancel_reason'])}, "
            + ("NOW()" if is_term_cancelled(rec["status"]) else "NULL")
            + ", NOW()\n"
            ") ON CONFLICT (term_id) DO UPDATE SET\n"
            "  external_uid = EXCLUDED.external_uid,\n"
            "  term_code = EXCLUDED.term_code,\n"
            "  course_code = EXCLUDED.course_code,\n"
            "  course_name = EXCLUDED.course_name,\n"
            "  exam_date = EXCLUDED.exam_date,\n"
            "  start_time = EXCLUDED.start_time,\n"
            "  timezone_name = EXCLUDED.timezone_name,\n"
            "  start_iso = EXCLUDED.start_iso,\n"
            "  duration_minutes = EXCLUDED.duration_minutes,\n"
            "  capacity = EXCLUDED.capacity,\n"
            "  room = EXCLUDED.room,\n"
            "  status = EXCLUDED.status,\n"
            "  term_version = EXCLUDED.term_version,\n"
            "  cancel_reason = EXCLUDED.cancel_reason,\n"
            f"  cancelled_at = CASE WHEN upper(EXCLUDED.status) NOT IN ('ACTIVE','AKTIVNI') THEN COALESCE({sch}.skoleni_terminy.cancelled_at, NOW()) ELSE NULL END,\n"
            "  updated_at = NOW();\n"
            f"UPDATE {sch}.skoleni_waitlist SET term_code = {code_lit}, course_code = {_sql_lit(rec['course_code'])}, "
            f"course_name = {_sql_lit(rec['course_name'])}, capacity = {cap_int} "
            f"WHERE term_id = {tid_lit} OR term_code = {code_lit};\n"
            + fifo_promote_sql
            + "COMMIT;\n"
        )
        try:
            self._run_sql(sql)
        except RuntimeError as exc:
            msg = str(exc)
            if "nelze snížit na" in msg or "23514" in msg or "check_violation" in msg:
                current = self.get_exam_term(rec["term_id"])
                raise TermConflictError(
                    msg,
                    reason="capacity_below_confirmed",
                    current_term=current,
                    actual_version=compute_exam_term_version(current) if current else "",
                ) from exc
            raise
        saved = self.get_exam_term(rec["term_id"])
        if saved is None:
            raise RuntimeError(f"Termín '{rec['term_id']}' nebyl nalezen po uložení.")
        return saved

    def reschedule_exam_term(
        self,
        term_ref: str,
        *,
        new_date: str | None = None,
        new_start_time: str | None = None,
        new_room: str | None = None,
    ) -> dict[str, Any]:
        target = self.get_exam_term(term_ref)
        if target is None:
            raise ValueError(f"Termín '{term_ref}' nebyl nalezen.")
        if not is_term_active(target.get("status")):
            raise ValueError(f"Zrušený termín '{term_ref}' nelze přesunout.")
        eff_date = str(new_date).strip() if new_date else str(target["exam_date"])
        date.fromisoformat(eff_date)
        eff_time = normalize_exam_start_time(new_start_time) if new_start_time else str(target["start_time"])
        eff_room = str(new_room).strip() if new_room else str(target.get("room") or DEFAULT_EXAM_ROOM)
        c_code = str(target["course_code"])
        term_id = str(target["term_id"])
        old_code = str(target["term_code"])
        new_code = canonical_exam_term_code(c_code, eff_date, eff_time)
        tz_name = str(target.get("timezone_name") or DEFAULT_EXAM_TZ)
        new_iso = build_exam_start_iso(eff_date, eff_time, tz_name)
        new_version = compute_exam_term_version({
            **target,
            "exam_date": eff_date,
            "start_time": eff_time,
            "start_iso": new_iso,
            "room": eff_room,
            "term_code": new_code,
            "status": "ACTIVE",
        })
        sch = self.schema
        tid_lit = _sql_lit(term_id)
        sql = (
            "BEGIN;\n"
            "SELECT pg_advisory_xact_lock(hashtext(" + _sql_lit("skoleni_waitlist:" + term_id) + "));\n"
            f"SELECT term_id FROM {sch}.skoleni_terminy WHERE term_id = {tid_lit} FOR UPDATE;\n"
            f"UPDATE {sch}.skoleni_terminy SET "
            f"exam_date = {_sql_lit(eff_date)}, "
            f"start_time = {_sql_lit(eff_time)}, "
            f"start_iso = {_sql_lit(new_iso)}, "
            f"room = {_sql_lit(eff_room)}, "
            f"term_code = {_sql_lit(new_code)}, "
            f"term_version = {_sql_lit(new_version)}, "
            "updated_at = NOW() "
            f"WHERE term_id = {tid_lit} AND upper(status) IN ('ACTIVE', 'AKTIVNI');\n"
            f"UPDATE {sch}.skoleni_waitlist SET "
            f"term_code = {_sql_lit(new_code)}, "
            f"term_id = {tid_lit}, "
            f"course_code = {_sql_lit(c_code)} "
            f"WHERE term_id = {tid_lit} OR term_code = {_sql_lit(old_code)};\n"
            "COMMIT;\n"
        )
        self._run_sql(sql)
        updated = self.get_exam_term(term_id)
        if updated is None:
            raise RuntimeError(f"Přesunutý termín '{term_id}' nebyl nalezen po aktualizaci.")
        if not is_term_active(updated.get("status")):
            raise ValueError(f"Zrušený termín '{term_ref}' nelze přesunout.")
        return updated

    def cancel_exam_term(self, term_ref: str, *, reason: str = "") -> dict[str, Any]:
        """Atomicky zruší termín a uzavře všechny aktivní potvrzené i čekající rezervace v 1 transakci."""
        self.ensure_schema()
        key_up = _resolve_term_ref_key(term_ref)
        if not key_up:
            raise ValueError("Identifikátor termínu je povinný.")
        clean_reason = str(reason or "").strip()
        eff_reason = clean_reason or "Zrušen termín zkoušky"
        sch = self.schema
        k_up = _sql_lit(key_up)
        sql = (
            "BEGIN;\n"
            "SELECT pg_advisory_xact_lock(hashtext(" + _sql_lit("skoleni_terminy:" + key_up) + "));\n"
            "CREATE TEMP TABLE _term_cancel_ctx (\n"
            "  term_id TEXT,\n"
            "  term_code TEXT,\n"
            "  prev_status TEXT\n"
            ") ON COMMIT DROP;\n"
            "INSERT INTO _term_cancel_ctx (term_id, term_code, prev_status)\n"
            f"SELECT term_id, term_code, status FROM {sch}.skoleni_terminy\n"
            f"WHERE upper(term_id) = {k_up} OR upper(term_code) = {k_up} OR upper(external_uid) = {k_up}\n"
            "LIMIT 1\n"
            "FOR UPDATE;\n"
            "CREATE TEMP TABLE _term_cancel_targets (\n"
            "  wl_id BIGINT,\n"
            "  participant_email TEXT,\n"
            "  prev_status TEXT\n"
            ") ON COMMIT DROP;\n"
            "INSERT INTO _term_cancel_targets (wl_id, participant_email, prev_status)\n"
            f"SELECT w.id, w.participant_email, upper(w.status)\n"
            f"FROM {sch}.skoleni_waitlist w\n"
            "JOIN _term_cancel_ctx c ON (COALESCE(w.term_id, '') <> '' AND w.term_id = c.term_id) OR w.term_code = c.term_code\n"
            f"WHERE upper(w.status) IN {_SQL_ACTIVE_WL_IN}\n"
            "ORDER BY w.created_at ASC, w.id ASC\n"
            "FOR UPDATE OF w;\n"
            f"UPDATE {sch}.skoleni_waitlist w\n"
            "SET\n"
            "  status = 'zruseno_terminem',\n"
            "  cancelled_at = COALESCE(w.cancelled_at, NOW()),\n"
            f"  cancel_reason = CASE WHEN COALESCE(w.cancel_reason, '') = '' THEN {_sql_lit(eff_reason)} ELSE w.cancel_reason END\n"
            "WHERE w.id IN (SELECT wl_id FROM _term_cancel_targets);\n"
            f"UPDATE {sch}.skoleni_terminy t\n"
            "SET\n"
            "  status = 'CANCELLED',\n"
            "  term_version = 'v1-cancelled-' || substr(md5(t.term_id || ':' || t.term_code), 1, 8),\n"
            f"  cancel_reason = {_sql_lit(clean_reason)},\n"
            "  cancelled_at = COALESCE(t.cancelled_at, NOW()),\n"
            "  updated_at = NOW()\n"
            "WHERE t.term_id IN (SELECT term_id FROM _term_cancel_ctx);\n"
            "SELECT json_build_object(\n"
            "  'found', EXISTS (SELECT 1 FROM _term_cancel_ctx),\n"
            "  'term', (\n"
            "    SELECT row_to_json(row_t) FROM (\n"
            "      SELECT term_id, external_uid, term_code, course_code, course_name, exam_date, start_time,\n"
            "             timezone_name, start_iso, duration_minutes, capacity, room, status, term_version, cancel_reason,\n"
            "             cancelled_at, updated_at\n"
            f"      FROM {sch}.skoleni_terminy\n"
            "      WHERE term_id IN (SELECT term_id FROM _term_cancel_ctx)\n"
            "      LIMIT 1\n"
            "    ) row_t\n"
            "  ),\n"
            f"  'affected_confirmed_count', (SELECT count(*)::int FROM _term_cancel_targets WHERE prev_status IN {_SQL_CONFIRMED_IN}),\n"
            f"  'affected_waitlisted_count', (SELECT count(*)::int FROM _term_cancel_targets WHERE prev_status IN {_SQL_WAITLISTED_IN}),\n"
            f"  'affected_confirmed_emails', COALESCE((SELECT json_agg(participant_email) FROM _term_cancel_targets WHERE prev_status IN {_SQL_CONFIRMED_IN}), '[]'::json),\n"
            f"  'affected_waitlisted_emails', COALESCE((SELECT json_agg(participant_email) FROM _term_cancel_targets WHERE prev_status IN {_SQL_WAITLISTED_IN}), '[]'::json)\n"
            ")::text;\n"
            "COMMIT;\n"
        )
        out = self._run_sql(sql)
        json_line = next((ln.strip() for ln in reversed(out.splitlines()) if ln.strip().startswith("{")), "{}")
        payload = json.loads(json_line) if json_line else {}
        if not payload.get("found") or not isinstance(payload.get("term"), dict):
            raise ValueError(f"Termín '{term_ref}' nebyl nalezen.")
        result = _attach_term_version(dict(payload["term"]))
        conf_emails = list(payload.get("affected_confirmed_emails") or [])
        wl_emails = list(payload.get("affected_waitlisted_emails") or [])
        result["affected_confirmed_count"] = int(payload.get("affected_confirmed_count") or 0)
        result["affected_waitlisted_count"] = int(payload.get("affected_waitlisted_count") or 0)
        result["affected_total_count"] = result["affected_confirmed_count"] + result["affected_waitlisted_count"]
        result["affected_confirmed_emails"] = conf_emails
        result["affected_waitlisted_emails"] = wl_emails
        result["affected_emails"] = conf_emails + wl_emails
        return result

    def list_waitlist(
        self,
        term_code: str | None = None,
        *,
        course_code: str | None = None,
    ) -> list[dict[str, Any]]:
        self.ensure_schema()
        sch = self.schema
        clauses: list[str] = []
        if term_code:
            t_sql = _sql_id(term_code)
            clauses.append(f"(w.term_code = {t_sql} OR w.term_id = {t_sql})")
        if course_code:
            clauses.append("coalesce(t.course_code, w.course_code) = " + _sql_lit(normalize_exam_course_code(course_code)))
        where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        return self._query_json(
            "SELECT w.id, coalesce(t.term_id, w.term_id, '') AS term_id, "
            "coalesce(NULLIF(t.term_version, ''), w.term_version, '') AS term_version, "
            "coalesce(t.term_code, w.term_code) AS term_code, "
            "coalesce(t.course_code, w.course_code, '') AS course_code, "
            "coalesce(t.course_name, w.course_name) AS course_name, "
            "coalesce(t.capacity, w.capacity) AS capacity, "
            "coalesce(t.exam_date, '') AS exam_date, "
            "coalesce(t.start_time, '') AS start_time, "
            "coalesce(t.start_iso, '') AS start_iso, "
            "coalesce(t.room, '') AS room, "
            "coalesce(t.status, 'ACTIVE') AS term_status, "
            "w.participant_email, w.participant_name, w.status, w.cancelled_at, w.cancel_reason, w.created_at "
            f"FROM {sch}.skoleni_waitlist w "
            f"LEFT JOIN {sch}.skoleni_terminy t "
            "  ON (w.term_id <> '' AND t.term_id = w.term_id) OR t.term_code = w.term_code"
            + where
            + " ORDER BY w.id ASC"
        )

    def enroll_waitlist_atomic(
        self,
        *,
        term_code: str = "",
        term_id: str = "",
        expected_term_version: str = "",
        course_name: str = "",
        capacity: int = 12,
        participant_email: str,
        participant_name: str,
        course_code: str = "",
    ) -> dict[str, Any]:
        norm_email = participant_email.strip().lower()
        clean_term_code = str(term_code or "").strip()
        clean_term_id = str(term_id or "").strip()
        clean_exp_ver = str(expected_term_version or "").strip()
        if clean_term_code and _is_ambiguous_date_only_term_code(clean_term_code):
            raise ValueError(
                f"Nejednoznačný kód termínu '{clean_term_code}' bez rozlišení kurzu. "
                f"Použijte kurzově rozlišený kód (např. E2A-{clean_term_code[5:]}-0900 nebo VED-{clean_term_code[5:]}-0900)."
            )
        auth_term = self.get_exam_term(clean_term_id) if clean_term_id else None
        if auth_term is None and not clean_term_id and clean_term_code:
            auth_term = self.get_exam_term(clean_term_code)
        stale_candidate = (
            self._find_stale_term_candidate(
                clean_term_code, course_code=course_code, course_name=course_name
            )
            if auth_term is None and clean_term_code
            else None
        )
        effective_code = str(auth_term["term_code"]) if auth_term is not None else clean_term_code
        sch = self.schema
        existing_rows = (
            self._query_json(
                "SELECT id, term_id, term_code, course_code, course_name, capacity "
                f"FROM {sch}.skoleni_waitlist WHERE term_code = " + _sql_id(effective_code) + " ORDER BY id ASC LIMIT 1"
            )
            if effective_code
            else []
        )
        resolved_cc, resolved_cname, resolved_cap, resolved_tid = _validate_term_booking_identity(
            term_code=clean_term_code,
            term_id=clean_term_id,
            expected_term_version=clean_exp_ver,
            requested_course_code=course_code,
            requested_course_name=course_name,
            authoritative_term=auth_term,
            stale_candidate_term=stale_candidate,
            existing_term_rows=existing_rows,
        )
        resolved_version = compute_exam_term_version(auth_term) if auth_term is not None else ""
        eff_cap = int(auth_term["capacity"]) if auth_term is not None else int(capacity or resolved_cap)
        eff_course = resolved_cname or course_name or effective_code
        t_sql = _sql_id(effective_code)
        tid_sql = _sql_lit(resolved_tid)
        ver_sql = _sql_lit(resolved_version)
        lock_key = resolved_tid or effective_code

        if auth_term is not None:
            guard_clause = (
                f"EXISTS (SELECT 1 FROM {sch}.skoleni_terminy t "
                f"WHERE t.term_id = {tid_sql} "
                f"AND upper(t.status) IN ('ACTIVE', 'AKTIVNI') "
                f"AND t.term_code = {t_sql} "
                f"AND t.exam_date = {_sql_lit(auth_term['exam_date'])} "
                f"AND t.start_time = {_sql_lit(auth_term['start_time'])} "
                f"AND t.capacity = {_sql_int(eff_cap)} "
                f"AND t.room = {_sql_lit(auth_term['room'])} "
                f"AND (t.term_version = '' OR t.term_version = {ver_sql}))"
            )
            wl_match = f"((w.term_id <> '' AND w.term_id = {tid_sql}) OR w.term_code = {t_sql})"
            wl_match_w2 = f"((w2.term_id <> '' AND w2.term_id = {tid_sql}) OR w2.term_code = {t_sql})"
            wl_match_c = f"((c.term_id <> '' AND c.term_id = {tid_sql}) OR c.term_code = {t_sql})"
            eff_cap_sql = f"coalesce((SELECT t.capacity FROM {sch}.skoleni_terminy t WHERE t.term_id = {tid_sql} LIMIT 1), {_sql_int(eff_cap)})"
            eff_course_sql = f"coalesce((SELECT t.course_name FROM {sch}.skoleni_terminy t WHERE t.term_id = {tid_sql} LIMIT 1), {_sql_lit(eff_course)})"
        else:
            guard_clause = "TRUE"
            wl_match = f"(w.term_code = {t_sql})"
            wl_match_w2 = f"(w2.term_code = {t_sql})"
            wl_match_c = f"(c.term_code = {t_sql})"
            eff_cap_sql = f"coalesce((SELECT capacity FROM {sch}.skoleni_waitlist w WHERE {wl_match} ORDER BY id ASC LIMIT 1), {_sql_int(eff_cap)})"
            eff_course_sql = f"coalesce((SELECT course_name FROM {sch}.skoleni_waitlist w WHERE {wl_match} ORDER BY id ASC LIMIT 1), {_sql_lit(eff_course)})"

        sql = (
            "BEGIN;\n"
            "SELECT pg_advisory_xact_lock(hashtext(" + _sql_lit("skoleni_waitlist:" + lock_key) + "));\n"
            f"SELECT term_id, status, term_code, term_version, capacity FROM {sch}.skoleni_terminy "
            f"WHERE ({tid_sql} <> '' AND term_id = {tid_sql}) OR term_code = {t_sql} FOR UPDATE;\n"
            f"SELECT id FROM {sch}.skoleni_waitlist w WHERE {wl_match} FOR UPDATE;\n"
            # Přísné FIFO: případné dřívější čekatele povýšit do volné kapacity dříve než nového zájemce
            f"UPDATE {sch}.skoleni_waitlist SET status = 'CONFIRMED'\n"
            "WHERE id IN (\n"
            f"  SELECT w.id FROM {sch}.skoleni_waitlist w\n"
            f"  WHERE {wl_match}\n"
            f"    AND ({guard_clause})\n"
            f"    AND lower(w.participant_email) <> {_sql_lit(norm_email)}\n"
            f"    AND upper(w.status) IN {_SQL_WAITLISTED_IN}\n"
            "  ORDER BY w.created_at ASC, w.id ASC\n"
            f"  LIMIT GREATEST(0, ({eff_cap_sql}) - (\n"
            f"    SELECT count(*)::int FROM {sch}.skoleni_waitlist c\n"
            f"    WHERE {wl_match_c} AND upper(c.status) IN {_SQL_CONFIRMED_IN}\n"
            "  ))\n"
            "  FOR UPDATE SKIP LOCKED\n"
            ");\n"
            "WITH meta AS ("
            "  SELECT "
            f"    {eff_cap_sql} AS eff_cap, "
            f"    {eff_course_sql} AS eff_course, "
            f"    (SELECT count(*) FROM {sch}.skoleni_waitlist w WHERE {wl_match} AND upper(w.status) IN {_SQL_CONFIRMED_IN}) AS confirmed_cnt, "
            f"    ({guard_clause}) AS term_ok"
            "), ins AS ("
            f"  INSERT INTO {sch}.skoleni_waitlist ("
            "    term_id, term_version, term_code, course_code, course_name, capacity, participant_email, participant_name, status, cancelled_at, cancel_reason"
            "  ) "
            "  SELECT "
            f"    {tid_sql}, {ver_sql}, {t_sql}, {_sql_lit(resolved_cc)}, "
            "    meta.eff_course, meta.eff_cap, "
            f"    {_sql_lit(norm_email)}, {_sql_lit(participant_name)}, "
            "    CASE WHEN meta.confirmed_cnt < meta.eff_cap THEN 'CONFIRMED' ELSE 'WAITLISTED' END, NULL, '' "
            "  FROM meta "
            "  WHERE meta.term_ok "
            "  ON CONFLICT (term_code, participant_email) DO UPDATE SET "
            "    participant_name = EXCLUDED.participant_name, "
            "    course_name = EXCLUDED.course_name, "
            "    capacity = EXCLUDED.capacity, "
            f"    term_id = CASE WHEN EXCLUDED.term_id <> '' THEN EXCLUDED.term_id ELSE {sch}.skoleni_waitlist.term_id END, "
            f"    term_version = CASE WHEN EXCLUDED.term_version <> '' THEN EXCLUDED.term_version ELSE {sch}.skoleni_waitlist.term_version END, "
            f"    course_code = CASE WHEN EXCLUDED.course_code <> '' THEN EXCLUDED.course_code ELSE {sch}.skoleni_waitlist.course_code END, "
            "    cancelled_at = NULL, "
            "    cancel_reason = '', "
            "    created_at = CASE "
            f"      WHEN upper({sch}.skoleni_waitlist.status) IN {_SQL_CANCELLED_WL_IN} THEN "
            f"        GREATEST(clock_timestamp(), coalesce((SELECT max(w2.created_at) + INTERVAL '1 microsecond' FROM {sch}.skoleni_waitlist w2 WHERE {wl_match_w2}), clock_timestamp())) "
            f"      ELSE {sch}.skoleni_waitlist.created_at "
            "    END, "
            "    status = CASE "
            f"      WHEN upper({sch}.skoleni_waitlist.status) IN {_SQL_CONFIRMED_IN} THEN {sch}.skoleni_waitlist.status "
            "      ELSE EXCLUDED.status "
            "    END "
            "  RETURNING id, term_id, term_version, term_code, course_code, course_name, capacity, participant_email, participant_name, status, created_at"
            ") SELECT coalesce(json_agg(ins), '[]'::json)::text FROM ins;\n"
            "COMMIT;\n"
        )
        try:
            out = self._run_sql(sql)
        except RuntimeError as exc:
            msg = str(exc)
            if (
                "zrušený/uzavřený termín" in msg
                or "vyžaduje platnou vazbu term_id" in msg
                or "23514" in msg
                or "check_violation" in msg
            ):
                raise ValueError(msg) from exc
            raise
        json_line = next((ln.strip() for ln in reversed(out.splitlines()) if ln.strip().startswith("[")), "[]")
        rows = json.loads(json_line) if json_line else []
        if not rows and auth_term is not None:
            latest = self.get_exam_term(resolved_tid)
            actual_ver = compute_exam_term_version(latest) if latest is not None else ""
            raise TermConflictError(
                f"Termín zkoušky {resolved_tid} byl během odesílání přihlášky změněn"
                + (
                    f" na {latest['exam_date']} {latest['start_time']} ({latest['term_code']}). "
                    "Potvrďte prosím přihlášku na nový čas."
                    if latest is not None
                    else ". Obnovte prosím přehled termínů."
                ),
                reason="term_changed" if (latest is None or is_term_active(latest.get("status"))) else "term_cancelled",
                current_term=latest,
                expected_version=clean_exp_ver or resolved_version,
                actual_version=actual_ver,
            )
        res = rows[0] if rows else {}
        if res and auth_term is not None:
            res["exam_date"] = auth_term["exam_date"]
            res["start_time"] = auth_term["start_time"]
            res["start_iso"] = auth_term["start_iso"]
            res["room"] = auth_term["room"]
            res["external_uid"] = auth_term["external_uid"]
            res["term_version"] = resolved_version
        return res

    def promote_next_waitlist(self, term_ref: str) -> str | None:
        """Atomicky povýší prvního čekajícího účastníka (FIFO), výhradně pokud je termín ACTIVE."""
        self.ensure_schema()
        clean_ref = str(term_ref or "").strip()
        if not clean_ref:
            return None
        t_sql = _sql_id(clean_ref)
        sch = self.schema
        sql = (
            "BEGIN;\n"
            "SELECT pg_advisory_xact_lock(hashtext(" + _sql_lit("skoleni_waitlist:" + clean_ref) + "));\n"
            f"SELECT term_id, status FROM {sch}.skoleni_terminy "
            f"WHERE upper(term_id) = upper({t_sql}) OR upper(term_code) = upper({t_sql}) FOR UPDATE;\n"
            f"SELECT id FROM {sch}.skoleni_waitlist WHERE term_code = {t_sql} OR term_id = {t_sql} FOR UPDATE;\n"
            "WITH prom AS ("
            f"  UPDATE {sch}.skoleni_waitlist SET status = 'CONFIRMED' "
            "  WHERE id = ("
            f"    SELECT w.id FROM {sch}.skoleni_waitlist w "
            f"    WHERE (w.term_code = {t_sql} OR w.term_id = {t_sql}) "
            f"      AND upper(w.status) IN {_SQL_WAITLISTED_IN} "
            f"      AND NOT EXISTS ("
            f"        SELECT 1 FROM {sch}.skoleni_terminy t "
            "        WHERE ((COALESCE(w.term_id, '') <> '' AND t.term_id = w.term_id) OR t.term_code = w.term_code) "
            "          AND upper(t.status) NOT IN ('ACTIVE', 'AKTIVNI')"
            "      ) "
            f"      AND (SELECT count(*) FROM {sch}.skoleni_waitlist c "
            f"           WHERE (c.term_code = {t_sql} OR c.term_id = {t_sql}) AND upper(c.status) IN {_SQL_CONFIRMED_IN}) "
            f"          < coalesce("
            f"              (SELECT t.capacity FROM {sch}.skoleni_terminy t "
            f"               WHERE upper(t.term_id) = upper({t_sql}) OR upper(t.term_code) = upper({t_sql}) LIMIT 1), "
            f"              (SELECT cap.capacity FROM {sch}.skoleni_waitlist cap "
            f"               WHERE (cap.term_code = {t_sql} OR cap.term_id = {t_sql}) ORDER BY cap.id ASC LIMIT 1), "
            f"              1"
            f"            ) "
            "    ORDER BY w.created_at ASC, w.id ASC "
            "    LIMIT 1 "
            "    FOR UPDATE SKIP LOCKED"
            "  ) "
            "  RETURNING participant_email"
            ") SELECT coalesce((SELECT participant_email FROM prom LIMIT 1), '');\n"
            "COMMIT;\n"
        )
        out = self._run_sql(sql)
        lines = [ln.strip() for ln in out.splitlines() if ln.strip() and ln.strip() not in ("BEGIN", "COMMIT")]
        for ln in reversed(lines):
            if "@" in ln:
                return ln
        return None

    def cancel_waitlist_atomic(
        self,
        *,
        term_code: str = "",
        participant_email: str,
        term_id: str = "",
        expected_term_version: str = "",
    ) -> dict[str, Any]:
        norm_email = participant_email.strip().lower()
        clean_ref = str(term_code or "").strip()
        clean_tid = str(term_id or "").strip()
        clean_exp_ver = str(expected_term_version or "").strip()

        eff_ref = clean_tid or clean_ref
        auth_term: dict[str, Any] | None = None
        expected_tx_ver = ""
        if clean_tid or clean_exp_ver or is_exam_term_booking_ref(term_code=clean_ref):
            auth_term = self.get_exam_term(clean_tid) if clean_tid else None
            if auth_term is None and not clean_tid and clean_ref:
                auth_term = self.get_exam_term(clean_ref)
            if auth_term is None:
                stale_candidate = self._find_stale_term_candidate(clean_ref) if clean_ref else None
                if stale_candidate is not None:
                    actual_ver = compute_exam_term_version(stale_candidate)
                    raise TermConflictError(
                        f"Termín zkoušky '{clean_ref}' byl mezitím přesunut na "
                        f"{stale_candidate['exam_date']} {stale_candidate['start_time']} "
                        f"({stale_candidate['term_code']}). Potvrďte prosím odhlášení na aktuálním termínu.",
                        reason="stale_term_code",
                        current_term={**stale_candidate, "term_version": actual_ver},
                        expected_version=clean_exp_ver,
                        actual_version=actual_ver,
                    )
                if clean_tid or clean_exp_ver:
                    raise TermConflictError(
                        f"Termín zkoušky '{clean_tid or clean_ref}' nebyl v autoritativním rozpisu nalezen.",
                        reason="missing_term_link",
                        current_term=None,
                        expected_version=clean_exp_ver,
                        actual_version="",
                    )
            else:
                actual_ver = compute_exam_term_version(auth_term)
                term_with_ver = {**auth_term, "term_version": actual_ver}
                if clean_exp_ver and clean_exp_ver != actual_ver:
                    raise TermConflictError(
                        f"Termín zkoušky {auth_term['term_id']} byl mezi otevřením a odesláním formuláře změněn "
                        f"(aktuálně {auth_term['exam_date']} {auth_term['start_time']}, {auth_term['term_code']}). "
                        "Potvrďte prosím odhlášení na aktuálním termínu.",
                        reason="term_changed" if is_term_active(auth_term.get("status")) else "term_cancelled",
                        current_term=term_with_ver,
                        expected_version=clean_exp_ver,
                        actual_version=actual_ver,
                    )
                if (
                    clean_ref
                    and clean_ref.upper() != str(auth_term["term_code"]).upper()
                    and not _is_published_alias_for_term(clean_ref, auth_term)
                ):
                    raise TermConflictError(
                        f"Kód termínu '{clean_ref}' je zastaralý — zkouška {auth_term['term_id']} má nyní kód "
                        f"{auth_term['term_code']} ({auth_term['exam_date']} {auth_term['start_time']}). "
                        "Potvrďte prosím odhlášení na aktuálním termínu.",
                        reason="stale_term_code",
                        current_term=term_with_ver,
                        expected_version=clean_exp_ver,
                        actual_version=actual_ver,
                    )
                eff_ref = str(auth_term["term_id"])
                expected_tx_ver = clean_exp_ver or actual_ver

        t_sql = _sql_id(eff_ref)
        e_sql = _sql_lit(norm_email)
        sch = self.schema
        if auth_term is not None:
            tid_lit = _sql_lit(str(auth_term["term_id"]))
            code_lit = _sql_lit(str(auth_term["term_code"]))
            wl_match = f"((w.term_id <> '' AND w.term_id = {tid_lit}) OR w.term_code = {code_lit})"
            wl_match_c = f"((c.term_id <> '' AND c.term_id = {tid_lit}) OR c.term_code = {code_lit})"
            wl_match_cap = f"((cap.term_id <> '' AND cap.term_id = {tid_lit}) OR cap.term_code = {code_lit})"
            wl_match_plain = f"((term_id <> '' AND term_id = {tid_lit}) OR term_code = {code_lit})"
            term_lock_where = f"term_id = {tid_lit}"
            if clean_exp_ver or (clean_ref and not _is_published_alias_for_term(clean_ref, auth_term)):
                tx_guard_sql = (
                    "NOT EXISTS ("
                    f"  SELECT 1 FROM {sch}.skoleni_terminy t "
                    f"  WHERE t.term_id = {tid_lit} "
                    f"    AND t.term_code = {code_lit} "
                    f"    AND t.exam_date = {_sql_lit(auth_term['exam_date'])} "
                    f"    AND t.start_time = {_sql_lit(auth_term['start_time'])} "
                    f"    AND t.capacity = {_sql_int(auth_term['capacity'])} "
                    f"    AND t.room = {_sql_lit(auth_term['room'])} "
                    f"    AND upper(t.status) = upper({_sql_lit(auth_term['status'])}) "
                    f"    AND (t.term_version = '' OR t.term_version = {_sql_lit(expected_tx_ver)})"
                    ")"
                )
            else:
                tx_guard_sql = "FALSE"
        else:
            wl_match = f"(w.term_code = {t_sql} OR w.term_id = {t_sql})"
            wl_match_c = f"(c.term_code = {t_sql} OR c.term_id = {t_sql})"
            wl_match_cap = f"(cap.term_code = {t_sql} OR cap.term_id = {t_sql})"
            wl_match_plain = f"(term_code = {t_sql} OR term_id = {t_sql})"
            term_lock_where = f"term_code = {t_sql} OR upper(term_id) = upper({t_sql})"
            tx_guard_sql = "FALSE"

        sql = (
            "BEGIN;\n"
            "SELECT pg_advisory_xact_lock(hashtext(" + _sql_lit("skoleni_waitlist:" + eff_ref) + "));\n"
            f"SELECT term_id, status, term_code, term_version, capacity FROM {sch}.skoleni_terminy "
            f"WHERE {term_lock_where} FOR UPDATE;\n"
            f"SELECT id FROM {sch}.skoleni_waitlist w WHERE {wl_match} FOR UPDATE;\n"
            "CREATE TEMP TABLE _wl_cancel_guard ("
            "  version_conflict BOOLEAN DEFAULT FALSE"
            ") ON COMMIT DROP;\n"
            f"INSERT INTO _wl_cancel_guard (version_conflict) SELECT ({tx_guard_sql});\n"
            "CREATE TEMP TABLE _wl_cancel_step ("
            "  target_id BIGINT, "
            "  prev_status TEXT, "
            "  promoted_email TEXT, "
            "  term_cancelled BOOLEAN DEFAULT FALSE"
            ") ON COMMIT DROP;\n"
            "INSERT INTO _wl_cancel_step (target_id, prev_status, term_cancelled) "
            f"SELECT w.id, w.status, EXISTS ("
            f"  SELECT 1 FROM {sch}.skoleni_terminy t "
            "  WHERE ((COALESCE(w.term_id, '') <> '' AND t.term_id = w.term_id) OR t.term_code = w.term_code) "
            "    AND upper(t.status) NOT IN ('ACTIVE', 'AKTIVNI')"
            f") FROM {sch}.skoleni_waitlist w "
            f"WHERE {wl_match} "
            f"  AND NOT EXISTS (SELECT 1 FROM _wl_cancel_guard WHERE version_conflict) "
            f"  AND lower(w.participant_email) = {e_sql} "
            f"  AND upper(w.status) IN {_SQL_ACTIVE_WL_IN} "
            "LIMIT 1;\n"
            f"UPDATE {sch}.skoleni_waitlist SET status = 'CANCELLED', cancelled_at = COALESCE(cancelled_at, NOW()), "
            "cancel_reason = CASE WHEN COALESCE(cancel_reason, '') = '' THEN 'Účastník se odhlásil' ELSE cancel_reason END "
            "WHERE id IN (SELECT target_id FROM _wl_cancel_step);\n"
            "WITH prom AS ("
            f"  UPDATE {sch}.skoleni_waitlist SET status = 'CONFIRMED' "
            "  WHERE id = ("
            f"    SELECT w.id FROM {sch}.skoleni_waitlist w "
            f"    WHERE {wl_match} "
            f"      AND NOT EXISTS (SELECT 1 FROM _wl_cancel_guard WHERE version_conflict) "
            f"      AND upper(w.status) IN {_SQL_WAITLISTED_IN} "
            f"      AND EXISTS (SELECT 1 FROM _wl_cancel_step WHERE upper(prev_status) IN {_SQL_CONFIRMED_IN} AND NOT term_cancelled) "
            f"      AND NOT EXISTS ("
            f"        SELECT 1 FROM {sch}.skoleni_terminy t "
            "        WHERE ((COALESCE(w.term_id, '') <> '' AND t.term_id = w.term_id) OR t.term_code = w.term_code) "
            "          AND upper(t.status) NOT IN ('ACTIVE', 'AKTIVNI')"
            "      ) "
            f"      AND (SELECT count(*) FROM {sch}.skoleni_waitlist c "
            f"           WHERE {wl_match_c} AND upper(c.status) IN {_SQL_CONFIRMED_IN}) "
            f"          < coalesce("
            f"              (SELECT t.capacity FROM {sch}.skoleni_terminy t "
            f"               WHERE {term_lock_where} LIMIT 1), "
            f"              (SELECT cap.capacity FROM {sch}.skoleni_waitlist cap "
            f"               WHERE {wl_match_cap} ORDER BY cap.id ASC LIMIT 1), "
            f"              1"
            f"            ) "
            "    ORDER BY w.created_at ASC, w.id ASC "
            "    LIMIT 1 "
            "    FOR UPDATE SKIP LOCKED"
            "  ) "
            "  RETURNING participant_email"
            ") UPDATE _wl_cancel_step SET promoted_email = (SELECT participant_email FROM prom LIMIT 1);\n"
            "SELECT json_build_object("
            "  'version_conflict', EXISTS (SELECT 1 FROM _wl_cancel_guard WHERE version_conflict), "
            "  'found', EXISTS (SELECT 1 FROM _wl_cancel_step), "
            f"  'freed_seat', EXISTS (SELECT 1 FROM _wl_cancel_step WHERE upper(prev_status) IN {_SQL_CONFIRMED_IN} AND NOT term_cancelled), "
            "  'already_cancelled', (NOT EXISTS (SELECT 1 FROM _wl_cancel_step) AND EXISTS ("
            f"    SELECT 1 FROM {sch}.skoleni_waitlist "
            f"    WHERE {wl_match_plain} AND lower(participant_email) = {e_sql} AND upper(status) IN {_SQL_CANCELLED_WL_IN}"
            "  )), "
            "  'term_cancelled', EXISTS ("
            f"    SELECT 1 FROM {sch}.skoleni_terminy t "
            f"    WHERE ({term_lock_where}) AND upper(t.status) NOT IN ('ACTIVE', 'AKTIVNI')"
            "  ), "
            "  'promoted_email', (SELECT promoted_email FROM _wl_cancel_step LIMIT 1)"
            ")::text;\n"
            "COMMIT;\n"
        )
        out = self._run_sql(sql)
        json_line = next((ln.strip() for ln in reversed(out.splitlines()) if ln.strip().startswith("{")), "{}")
        payload = json.loads(json_line) if json_line else {
            "found": False,
            "already_cancelled": False,
            "freed_seat": False,
            "promoted_email": None,
            "term_cancelled": False,
        }
        if payload.get("version_conflict") and auth_term is not None:
            latest = self.get_exam_term(str(auth_term["term_id"]))
            actual_ver = compute_exam_term_version(latest) if latest is not None else ""
            raise TermConflictError(
                f"Termín zkoušky {auth_term['term_id']} byl během odhlášení změněn"
                + (
                    f" na {latest['exam_date']} {latest['start_time']} ({latest['term_code']}). "
                    "Potvrďte prosím odhlášení na aktuálním termínu."
                    if latest is not None
                    else ". Obnovte prosím přehled termínů."
                ),
                reason="term_changed" if (latest is None or is_term_active(latest.get("status"))) else "term_cancelled",
                current_term=latest,
                expected_version=clean_exp_ver or expected_tx_ver,
                actual_version=actual_ver,
            )
        return payload

    def enroll_waitlist(
        self,
        *,
        term_code: str,
        course_name: str,
        capacity: int,
        participant_email: str,
        participant_name: str,
        status: str,
    ) -> dict[str, Any]:
        return self.enroll_waitlist_atomic(
            term_code=term_code,
            course_name=course_name,
            capacity=capacity,
            participant_email=participant_email,
            participant_name=participant_name,
        )

    def update_waitlist_status(self, entry_id: int, status: str) -> None:
        sch = self.schema
        sql = (
            f"UPDATE {sch}.skoleni_waitlist SET status = "
            + _sql_id(status)
            + " WHERE id = "
            + _sql_int(entry_id)
            + ";"
        )
        try:
            self._run_sql(sql)
        except RuntimeError as exc:
            msg = str(exc)
            if "zrušený/uzavřený termín" in msg or "23514" in msg or "check_violation" in msg:
                raise ValueError(msg) from exc
            raise


def build_exam_schedule_snapshot(
    backend: Any,
    *,
    course_code: str | None = None,
) -> dict[str, Any]:
    """Jednotný autoritativní pohled termínů pro účastníka, komisi, kalendář i čekací listinu."""
    active_terms = backend.list_exam_terms(course_code=course_code, active_only=True)
    all_terms = backend.list_exam_terms(course_code=course_code, active_only=False)
    waitlist_rows = backend.list_waitlist(course_code=course_code)

    participant_view: list[dict[str, Any]] = []
    commission_view: list[dict[str, Any]] = []
    calendar_events: list[dict[str, Any]] = []

    for t in active_terms:
        start_time = normalize_exam_start_time(str(t.get("start_time") or t.get("start_iso") or "09:00"))
        start_time_cz = format_exam_time_cz(start_time)
        start_iso = str(t.get("start_iso") or build_exam_start_iso(str(t["exam_date"]), start_time))
        timestart = int(datetime.fromisoformat(start_iso).timestamp())
        tz_abbr = datetime.fromisoformat(start_iso).tzname() or "CET"
        term_id = str(t["term_id"])
        term_version = str(t.get("term_version") or compute_exam_term_version(t))
        ext_uid = str(t.get("external_uid") or canonical_exam_external_uid(term_id))
        t_code = str(t["term_code"])
        c_code = str(t["course_code"])
        c_name = str(t["course_name"])
        exam_date = str(t["exam_date"])
        room = str(t.get("room") or DEFAULT_EXAM_ROOM)
        cap = int(t.get("capacity") or 12)
        confirmed = int(t.get("confirmed_count") or 0)
        waitlisted = int(t.get("waitlisted_count") or 0)
        avail = max(0, cap - confirmed)
        duration_min = int(t.get("duration_minutes") or 180)

        participant_view.append({
            "term_id": term_id,
            "term_version": term_version,
            "external_uid": ext_uid,
            "term_code": t_code,
            "course_code": c_code,
            "course_name": c_name,
            "exam_date": exam_date,
            "start_time": start_time,
            "start_time_cz": start_time_cz,
            "start_iso": start_iso,
            "tz_abbr": tz_abbr,
            "room": room,
            "capacity": cap,
            "confirmed_count": confirmed,
            "waitlisted_count": waitlisted,
            "available_seats": avail,
            "status": "ACTIVE",
        })
        commission_view.append({
            "term_id": term_id,
            "term_version": term_version,
            "external_uid": ext_uid,
            "term_code": t_code,
            "course_code": c_code,
            "course_name": c_name,
            "exam_date": exam_date,
            "start_time": start_time,
            "start_time_cz": start_time_cz,
            "start_iso": start_iso,
            "room": room,
            "capacity": cap,
            "confirmed_count": confirmed,
            "waitlisted_count": waitlisted,
            "status": "ACTIVE",
        })
        calendar_events.append({
            "term_id": term_id,
            "term_version": term_version,
            "external_uid": ext_uid,
            "term_code": t_code,
            "course_code": c_code,
            "exam_date": exam_date,
            "start_time": start_time,
            "start_time_cz": start_time_cz,
            "start_iso": start_iso,
            "timestart": timestart,
            "timeduration": duration_min * 60,
            "location": room,
            "name": f"Prezenční komisionální zkouška — {c_code} ({exam_date}, {start_time} {tz_abbr})",
            "summary_time_label": f"{exam_date}, {start_time} {tz_abbr} ({start_time_cz})",
            "status": "ACTIVE",
        })

    return {
        "authoritative_source": "polarita_vlna34.skoleni_terminy",
        "active_count": len(active_terms),
        "total_count": len(all_terms),
        "terms": active_terms,
        "all_terms": all_terms,
        "participant_view": participant_view,
        "commission_view": commission_view,
        "calendar_events": calendar_events,
        "waitlist": waitlist_rows,
    }
