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
_EXAM_TERM_PREFIX_RE = re.compile(r"^(?:E2A|VED|EXAM|TERM-E2A-EL|TERM-E2A-VED|polarita-exam:)-?", re.IGNORECASE)
_TERM_VERSION_RE = re.compile(r"^v\d+-[0-9a-f]{8,64}$")
_TIME_FLEX_RE = re.compile(r"^(\d{1,2})[:.](\d{2})(?::\d{2})?$")
_LEGACY_MOODLE_UID_RE = re.compile(
    r"^POLARITA-EXAM:(?:AKAD-E2A-ELEKTRO|AKAD-E2A-VEDOUCI):(?:TERM-(E2A-EL|E2A-VED)-(\d{4}-\d{2}-\d{2})|(EXAM-(?:E2A|VED)-\d{4}-\d{2}-\d{2}))$",
    re.IGNORECASE,
)
_CANONICAL_EXT_UID_RE = re.compile(r"^POLARITA-EXAM:(EXAM-(?:E2A|VED)-\d{4}-\d{2}-\d{2})$", re.IGNORECASE)
MIN_RETEST_GAP_DAYS = 15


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
    {"CANCELLED", "ZRUSENO", "ZRUSENO_TERMINEM", "ZRUSENO_ODSTUPEM_15D"}
)

_SQL_CONFIRMED_IN = "('CONFIRMED', 'OFFERED', 'POTVRZENO', 'REZERVOVANO')"
_SQL_WAITLISTED_IN = "('WAITLISTED', 'CEKACI_LISTINA')"
_SQL_ACTIVE_WL_IN = "('CONFIRMED', 'OFFERED', 'WAITLISTED', 'POTVRZENO', 'CEKACI_LISTINA', 'REZERVOVANO')"
_SQL_CANCELLED_WL_IN = "('CANCELLED', 'ZRUSENO', 'ZRUSENO_TERMINEM', 'ZRUSENO_ODSTUPEM_15D')"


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
    """Ověří, zda je `term_code` platný bezčasový alias (např. `TERM-E2A-VED-2027-01-14` nebo Moodle external_uid) pro daný termín."""
    key_up = str(term_code or "").strip().upper()
    if not key_up:
        return False
    tid = str(term.get("term_id") or "").strip().upper()
    ext_uid = str(term.get("external_uid") or "").strip().upper()
    pub_code = str(term.get("published_code") or "").strip().upper()
    leg_uid = str(term.get("legacy_moodle_uid") or "").strip().upper()
    if key_up in {x for x in (tid, ext_uid, pub_code, leg_uid) if x}:
        return True
    return _resolve_term_ref_key(key_up) == tid and not _EXAM_CODE_TIME_RE.match(key_up)


def canonical_moodle_legacy_uid(course_code: str, exam_date: str) -> str:
    """Sestaví historické Moodle externí UID pro 1:1 převodní mapu ERP <-> Moodle."""
    norm_cc = normalize_exam_course_code(course_code)
    clean_date = str(exam_date or "").strip()
    if not norm_cc or not _DATE_RE.match(clean_date):
        return ""
    if norm_cc == "AKAD-E2A-ELEKTRO":
        return f"polarita-exam:AKAD-E2A-ELEKTRO:TERM-E2A-EL-{clean_date}"
    if norm_cc == "AKAD-E2A-VEDOUCI":
        return f"polarita-exam:AKAD-E2A-VEDOUCI:TERM-E2A-VED-{clean_date}"
    return f"polarita-exam:{norm_cc}:TERM-{norm_cc}-{clean_date}"


def _validate_retest_cooldown_for_booking(
    exam_date_str: str,
    *,
    last_failed_exam_date: str = "",
    prior_failed_dates: Sequence[str] = (),
    current_term: Mapping[str, Any] | None = None,
) -> None:
    """Vynutí povinný odstup nejméně 15 dnů po předchozím neúspěšném pokusu zkoušky."""
    clean_exam = str(exam_date_str or "").strip()
    if not _DATE_RE.match(clean_exam):
        return
    exam_d = date.fromisoformat(clean_exam)

    candidates: list[str] = []
    if str(last_failed_exam_date or "").strip():
        candidates.append(str(last_failed_exam_date).strip())
    for raw_d in prior_failed_dates:
        s = str(raw_d or "").strip()
        if s:
            candidates.append(s)

    for raw_fail in candidates:
        fail_iso = raw_fail.split("T", 1)[0]
        if not _DATE_RE.match(fail_iso):
            raise ValueError(f"Neplatné datum předchozího neúspěchu (očekáváno YYYY-MM-DD): {raw_fail!r}")
        fail_d = date.fromisoformat(fail_iso)
        gap_days = (exam_d - fail_d).days
        if gap_days < 0:
            raise ValueError(
                f"Datum předchozího neúspěchu ({fail_d.isoformat()}) nesmí být pozdější než datum termínu ({exam_d.isoformat()})."
            )
        if gap_days < MIN_RETEST_GAP_DAYS:
            raise TermConflictError(
                f"Opakovanou zkoušku lze rezervovat nejdříve po uplynutí {MIN_RETEST_GAP_DAYS} dnů od předchozího "
                f"neúspěšného pokusu (neúspěch {fail_d.isoformat()}, zvolený termín {exam_d.isoformat()}, "
                f"odstup {gap_days} dnů < {MIN_RETEST_GAP_DAYS} dnů).",
                reason="retest_cooldown_15d",
                current_term=current_term,
            )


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
                            "moodle_external_uid": canonical_exam_external_uid(t_id),
                            "legacy_moodle_uid": canonical_moodle_legacy_uid(c_code, exam_date),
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
    m_can_uid = _CANONICAL_EXT_UID_RE.match(key_up)
    if m_can_uid:
        return m_can_uid.group(1).upper()
    m_leg_uid = _LEGACY_MOODLE_UID_RE.match(key_up)
    if m_leg_uid:
        if m_leg_uid.group(3):
            return m_leg_uid.group(3).upper()
        cc = "AKAD-E2A-VEDOUCI" if m_leg_uid.group(1).upper() == "E2A-VED" else "AKAD-E2A-ELEKTRO"
        return canonical_exam_term_id(cc, m_leg_uid.group(2)).upper()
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
        "moodle_external_uid": ext_uid,
        "legacy_moodle_uid": str(term.get("legacy_moodle_uid") or "").strip() or canonical_moodle_legacy_uid(c_code, exam_date),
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
        "BEGIN;\n"
        f"SELECT pg_advisory_xact_lock(hashtext({_sql_lit('skoleni_identity_global:' + sch)}));\n"
        f"SELECT pg_advisory_xact_lock(hashtext({_sql_lit('skoleni_ensure_schema:' + sch)}));\n"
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
        f"ALTER TABLE {sch}.skoleni_waitlist ADD COLUMN IF NOT EXISTS ucastnik_kod TEXT NOT NULL DEFAULT '';\n"
        f"ALTER TABLE {sch}.skoleni_waitlist ADD COLUMN IF NOT EXISTS cancelled_at TIMESTAMPTZ;\n"
        f"ALTER TABLE {sch}.skoleni_waitlist ADD COLUMN IF NOT EXISTS cancel_reason TEXT NOT NULL DEFAULT '';\n"
        f"ALTER TABLE {sch}.skoleni_waitlist ADD COLUMN IF NOT EXISTS manual_review_required BOOLEAN NOT NULL DEFAULT FALSE;\n"
        f"ALTER TABLE {sch}.skoleni_waitlist ADD COLUMN IF NOT EXISTS review_reason TEXT NOT NULL DEFAULT '';\n"
        f"CREATE INDEX IF NOT EXISTS skoleni_waitlist_ucastnik_idx "
        f"ON {sch}.skoleni_waitlist (lower(ucastnik_kod), lower(participant_email));\n"
        f"CREATE TABLE IF NOT EXISTS {sch}.skoleni_neuspesne_pokusy (\n"
        "  id BIGSERIAL PRIMARY KEY,\n"
        "  participant_email TEXT NOT NULL,\n"
        "  ucastnik_kod TEXT NOT NULL DEFAULT '',\n"
        "  course_code TEXT NOT NULL,\n"
        "  failed_exam_date TEXT NOT NULL,\n"
        "  protocol_no TEXT NOT NULL DEFAULT '',\n"
        "  failed_term_id TEXT NOT NULL DEFAULT '',\n"
        "  failed_term_code TEXT NOT NULL DEFAULT '',\n"
        "  failed_start_time TEXT NOT NULL DEFAULT '',\n"
        "  created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),\n"
        "  UNIQUE (participant_email, course_code, failed_exam_date)\n"
        ");\n"
        f"ALTER TABLE {sch}.skoleni_neuspesne_pokusy ADD COLUMN IF NOT EXISTS ucastnik_kod TEXT NOT NULL DEFAULT '';\n"
        f"ALTER TABLE {sch}.skoleni_neuspesne_pokusy ADD COLUMN IF NOT EXISTS failed_term_id TEXT NOT NULL DEFAULT '';\n"
        f"ALTER TABLE {sch}.skoleni_neuspesne_pokusy ADD COLUMN IF NOT EXISTS failed_term_code TEXT NOT NULL DEFAULT '';\n"
        f"ALTER TABLE {sch}.skoleni_neuspesne_pokusy ADD COLUMN IF NOT EXISTS failed_start_time TEXT NOT NULL DEFAULT '';\n"
        f"CREATE INDEX IF NOT EXISTS skoleni_neuspesne_pokusy_ucastnik_idx "
        f"ON {sch}.skoleni_neuspesne_pokusy (lower(ucastnik_kod), course_code);\n"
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
    ddl += "COMMIT;\n"
    return ddl


def build_record_failed_attempt_pg_sql(
    schema: str,
    *,
    participant_email: str = "",
    ucastnik_kod: str = "",
    course_code: str,
    failed_exam_date: str,
    protocol_no: str = "",
    failed_term_id: str = "",
    failed_term_code: str = "",
) -> str:
    """Kanonická atomická PostgreSQL transakce pro zápis neúspěchu, 1:1 kontrolu identity,
    zpětné storno kolidujících rezervací (včetně odpoledního termínu téhož dne) a FIFO povýšení čekatelů.
    Sdíleno mezi `PgTerminyService.record_failed_exam_attempt` a `polarita-akademie-bridge.py`."""
    sch = _validate_schema_name(schema)
    norm_cc = normalize_exam_course_code(course_code)
    clean_date = str(failed_exam_date or "").strip().split("T", 1)[0]
    norm_email = str(participant_email or "").strip().lower()
    clean_uc = str(ucastnik_kod or "").strip()
    if norm_email.startswith("ucastnik:"):
        if not clean_uc:
            clean_uc = norm_email.split(":", 1)[1].strip()
        norm_email = ""
    clean_proto = str(protocol_no or "").strip()
    clean_ftid = str(failed_term_id or "").strip()
    clean_ftcode = str(failed_term_code or "").strip()

    id_locks: list[str] = []
    if norm_email:
        id_locks.append(f"skoleni_identity:email:{norm_email}")
    if clean_uc:
        id_locks.append(f"skoleni_identity:uc:{clean_uc.lower()}")
    id_locks.sort()
    id_lock_sql = "".join(
        f"SELECT pg_advisory_xact_lock(hashtext({_sql_lit(k)}));\n" for k in id_locks
    )

    return (
        "BEGIN;\n"
        f"SELECT pg_advisory_xact_lock(hashtext({_sql_lit('skoleni_identity_global:' + sch)}));\n"
        + id_lock_sql
        + "CREATE TEMP TABLE _polarita_rec_out ("
        "  participant_email TEXT,"
        "  ucastnik_kod TEXT,"
        "  cancelled_ids JSON,"
        "  promoted_emails JSON"
        ") ON COMMIT DROP;\n"
        "DO $$\n"
        "DECLARE\n"
        f"  v_email TEXT := {_sql_lit(norm_email)};\n"
        f"  v_uc TEXT := {_sql_lit(clean_uc)};\n"
        f"  v_cc TEXT := {_sql_lit(norm_cc)};\n"
        f"  v_dt TEXT := {_sql_lit(clean_date)};\n"
        f"  v_proto TEXT := {_sql_lit(clean_proto)};\n"
        f"  v_ftid TEXT := {_sql_lit(clean_ftid)};\n"
        f"  v_ftcode TEXT := {_sql_lit(clean_ftcode)};\n"
        "  v_fstart TEXT := '';\n"
        "  v_eff_email TEXT;\n"
        "  v_synth TEXT;\n"
        "  v_cnt INT := 0;\n"
        "  v_found TEXT := '';\n"
        "  v_conflict TEXT := '';\n"
        "  v_has_wl_uc BOOLEAN := FALSE;\n"
        "  v_has_wl_rev BOOLEAN := FALSE;\n"
        "  v_has_terminy BOOLEAN := FALSE;\n"
        "  v_reason TEXT;\n"
        "  v_cancelled_ids JSON := '[]'::json;\n"
        "  v_promoted_emails TEXT[] := ARRAY[]::TEXT[];\n"
        "  v_term RECORD;\n"
        "  v_term_by_id RECORD;\n"
        "  v_term_by_code RECORD;\n"
        "  v_term_cnt INT := 0;\n"
        "  v_prom RECORD;\n"
        "  v_lock_ref TEXT;\n"
        "  v_free_seats INT;\n"
        "BEGIN\n"
        # DDL pouze pokud tabulka nebo sloupec ještě neexistuje — v ustáleném provozu 0 AccessExclusiveLocků!
        f"  IF to_regclass('{sch}.skoleni_neuspesne_pokusy') IS NULL THEN\n"
        f"    PERFORM pg_advisory_xact_lock(hashtext({_sql_lit('skoleni_ensure_schema:' + sch)}));\n"
        f"    EXECUTE 'CREATE SCHEMA IF NOT EXISTS {sch}';\n"
        f"    EXECUTE 'CREATE TABLE IF NOT EXISTS {sch}.skoleni_neuspesne_pokusy ("
        "      id BIGSERIAL PRIMARY KEY,"
        "      participant_email TEXT NOT NULL,"
        "      ucastnik_kod TEXT NOT NULL DEFAULT '''',"
        "      course_code TEXT NOT NULL,"
        "      failed_exam_date TEXT NOT NULL,"
        "      protocol_no TEXT NOT NULL DEFAULT '''',"
        "      failed_term_id TEXT NOT NULL DEFAULT '''',"
        "      failed_term_code TEXT NOT NULL DEFAULT '''',"
        "      failed_start_time TEXT NOT NULL DEFAULT '''',"
        "      created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),"
        "      UNIQUE (participant_email, course_code, failed_exam_date)"
        "    )';\n"
        "  ELSIF NOT EXISTS (\n"
        "    SELECT 1 FROM information_schema.columns\n"
        f"    WHERE table_schema = {_sql_lit(sch)} AND table_name = 'skoleni_neuspesne_pokusy' AND column_name = 'failed_start_time'\n"
        "  ) THEN\n"
        f"    PERFORM pg_advisory_xact_lock(hashtext({_sql_lit('skoleni_ensure_schema:' + sch)}));\n"
        f"    EXECUTE 'ALTER TABLE {sch}.skoleni_neuspesne_pokusy ADD COLUMN IF NOT EXISTS ucastnik_kod TEXT NOT NULL DEFAULT ''''';\n"
        f"    EXECUTE 'ALTER TABLE {sch}.skoleni_neuspesne_pokusy ADD COLUMN IF NOT EXISTS failed_term_id TEXT NOT NULL DEFAULT ''''';\n"
        f"    EXECUTE 'ALTER TABLE {sch}.skoleni_neuspesne_pokusy ADD COLUMN IF NOT EXISTS failed_term_code TEXT NOT NULL DEFAULT ''''';\n"
        f"    EXECUTE 'ALTER TABLE {sch}.skoleni_neuspesne_pokusy ADD COLUMN IF NOT EXISTS failed_start_time TEXT NOT NULL DEFAULT ''''';\n"
        "  END IF;\n"
        "  SELECT EXISTS (\n"
        "    SELECT 1 FROM information_schema.columns\n"
        f"    WHERE table_schema = {_sql_lit(sch)} AND table_name = 'skoleni_waitlist' AND column_name = 'ucastnik_kod'\n"
        "  ) INTO v_has_wl_uc;\n"
        "  SELECT EXISTS (\n"
        "    SELECT 1 FROM information_schema.columns\n"
        f"    WHERE table_schema = {_sql_lit(sch)} AND table_name = 'skoleni_waitlist' AND column_name = 'manual_review_required'\n"
        "  ) INTO v_has_wl_rev;\n"
        f"  v_has_terminy := to_regclass('{sch}.skoleni_terminy') IS NOT NULL AND to_regclass('{sch}.skoleni_waitlist') IS NOT NULL;\n"
        # Přísná validace shody zadaného failed_term_id / failed_term_code s failed_exam_date a course_code PŘED uložením!
        "  IF v_ftid <> '' OR v_ftcode <> '' THEN\n"
        "    IF NOT v_has_terminy THEN\n"
        "      RAISE EXCEPTION 'POLARITA_TERM_MISMATCH: Registr termínů skoleni_terminy není k dispozici pro ověření termínu (failed_term_id=%, failed_term_code=%).', v_ftid, v_ftcode;\n"
        "    END IF;\n"
        "    IF v_ftid <> '' THEN\n"
        f"      EXECUTE 'SELECT count(*)::int FROM {sch}.skoleni_terminy WHERE upper(term_id) = upper($1)' INTO v_term_cnt USING v_ftid;\n"
        "      IF v_term_cnt <> 1 THEN\n"
        "        RAISE EXCEPTION 'POLARITA_TERM_MISMATCH: Zadaný termín failed_term_id=% nebyl jednoznačně nalezen v rozpisu (nalezeno %).', v_ftid, v_term_cnt;\n"
        "      END IF;\n"
        f"      EXECUTE 'SELECT term_id, term_code, course_code, exam_date, start_time FROM {sch}.skoleni_terminy WHERE upper(term_id) = upper($1) LIMIT 1' INTO v_term_by_id USING v_ftid;\n"
        "    END IF;\n"
        "    IF v_ftcode <> '' THEN\n"
        f"      EXECUTE 'SELECT count(*)::int FROM {sch}.skoleni_terminy WHERE upper(term_code) = upper($1)' INTO v_term_cnt USING v_ftcode;\n"
        "      IF v_term_cnt <> 1 THEN\n"
        "        RAISE EXCEPTION 'POLARITA_TERM_MISMATCH: Zadaný termín failed_term_code=% nebyl jednoznačně nalezen v rozpisu (nalezeno %).', v_ftcode, v_term_cnt;\n"
        "      END IF;\n"
        f"      EXECUTE 'SELECT term_id, term_code, course_code, exam_date, start_time FROM {sch}.skoleni_terminy WHERE upper(term_code) = upper($1) LIMIT 1' INTO v_term_by_code USING v_ftcode;\n"
        "    END IF;\n"
        "    IF v_ftid <> '' AND v_ftcode <> '' THEN\n"
        "      IF upper(v_term_by_id.term_id) <> upper(v_term_by_code.term_id) THEN\n"
        "        RAISE EXCEPTION 'POLARITA_TERM_MISMATCH: Rozpor mezi failed_term_id (%) a failed_term_code (%) — patří různým termínům (% vs. %).', v_ftid, v_ftcode, v_term_by_id.term_id, v_term_by_code.term_id;\n"
        "      END IF;\n"
        "      v_term := v_term_by_id;\n"
        "    ELSIF v_ftid <> '' THEN\n"
        "      v_term := v_term_by_id;\n"
        "    ELSE\n"
        "      v_term := v_term_by_code;\n"
        "    END IF;\n"
        "    IF coalesce(v_term.exam_date, '') <> v_dt THEN\n"
        "      RAISE EXCEPTION 'POLARITA_TERM_MISMATCH: Datum termínu % (%) neodpovídá datu neúspěšné zkoušky (%).', v_term.term_id, coalesce(v_term.exam_date, ''), v_dt;\n"
        "    END IF;\n"
        "    IF v_cc <> '' AND upper(coalesce(v_term.course_code, '')) <> upper(v_cc) THEN\n"
        "      RAISE EXCEPTION 'POLARITA_TERM_MISMATCH: Kurz termínu % (%) neodpovídá kurzu neúspěšné zkoušky (%).', v_term.term_id, coalesce(v_term.course_code, ''), v_cc;\n"
        "    END IF;\n"
        "    v_ftid := coalesce(v_term.term_id, v_ftid);\n"
        "    v_ftcode := coalesce(v_term.term_code, v_ftcode);\n"
        "    v_fstart := coalesce(v_term.start_time, '');\n"
        "  END IF;\n"
        # 1:1 kolizní kontrola identity
        "  IF v_email <> '' AND v_uc <> '' THEN\n"
        "    IF v_has_wl_uc THEN\n"
        f"      EXECUTE 'SELECT min(lower(em)) FROM ("
        f"        SELECT participant_email AS em FROM {sch}.skoleni_waitlist WHERE lower(ucastnik_kod) = lower($1) AND participant_email <> '''' AND lower(participant_email) NOT LIKE ''ucastnik:%'' AND lower(participant_email) <> lower($2) "
        f"        UNION SELECT participant_email AS em FROM {sch}.skoleni_neuspesne_pokusy WHERE lower(ucastnik_kod) = lower($1) AND participant_email <> '''' AND lower(participant_email) NOT LIKE ''ucastnik:%'' AND lower(participant_email) <> lower($2)"
        f"      ) u' INTO v_conflict USING v_uc, v_email;\n"
        "    ELSE\n"
        f"      SELECT min(lower(participant_email)) INTO v_conflict FROM {sch}.skoleni_neuspesne_pokusy\n"
        "      WHERE lower(ucastnik_kod) = lower(v_uc) AND participant_email <> '' AND lower(participant_email) NOT LIKE 'ucastnik:%' AND lower(participant_email) <> lower(v_email);\n"
        "    END IF;\n"
        "    IF coalesce(v_conflict, '') <> '' THEN\n"
        "      RAISE EXCEPTION 'POLARITA_IDENTITY_CONFLICT: kód % je již svázán s e-mailem %, nelze jej přiřadit k jinému e-mailu %.', v_uc, v_conflict, lower(v_email);\n"
        "    END IF;\n"
        "    IF v_has_wl_uc THEN\n"
        f"      EXECUTE 'SELECT min(uc) FROM ("
        f"        SELECT ucastnik_kod AS uc FROM {sch}.skoleni_waitlist WHERE lower(participant_email) = lower($1) AND ucastnik_kod <> '''' AND lower(ucastnik_kod) <> lower($2) "
        f"        UNION SELECT ucastnik_kod AS uc FROM {sch}.skoleni_neuspesne_pokusy WHERE lower(participant_email) = lower($1) AND ucastnik_kod <> '''' AND lower(ucastnik_kod) <> lower($2)"
        f"      ) u' INTO v_conflict USING v_email, v_uc;\n"
        "    ELSE\n"
        f"      SELECT min(ucastnik_kod) INTO v_conflict FROM {sch}.skoleni_neuspesne_pokusy\n"
        "      WHERE lower(participant_email) = lower(v_email) AND ucastnik_kod <> '' AND lower(ucastnik_kod) <> lower(v_uc);\n"
        "    END IF;\n"
        "    IF coalesce(v_conflict, '') <> '' THEN\n"
        "      RAISE EXCEPTION 'POLARITA_IDENTITY_CONFLICT: e-mail % je již svázán s kódem %, nelze jej tiše přepsat na %.', lower(v_email), v_conflict, v_uc;\n"
        "    END IF;\n"
        "  END IF;\n"
        # Doplnění chybějícího identifikátoru při jednoznačné 1:1 vazbě
        "  IF v_email = '' AND v_uc <> '' THEN\n"
        "    IF v_has_wl_uc THEN\n"
        f"      EXECUTE 'SELECT count(DISTINCT lower(em)), min(lower(em)) FROM ("
        f"        SELECT participant_email AS em FROM {sch}.skoleni_waitlist WHERE lower(ucastnik_kod) = lower($1) AND participant_email <> '''' AND lower(participant_email) NOT LIKE ''ucastnik:%'' "
        f"        UNION SELECT participant_email AS em FROM {sch}.skoleni_neuspesne_pokusy WHERE lower(ucastnik_kod) = lower($1) AND participant_email <> '''' AND lower(participant_email) NOT LIKE ''ucastnik:%''"
        f"      ) u' INTO v_cnt, v_found USING v_uc;\n"
        "    ELSE\n"
        f"      SELECT count(DISTINCT lower(participant_email)), min(lower(participant_email)) INTO v_cnt, v_found\n"
        f"      FROM {sch}.skoleni_neuspesne_pokusy\n"
        "      WHERE lower(ucastnik_kod) = lower(v_uc) AND participant_email <> '' AND lower(participant_email) NOT LIKE 'ucastnik:%';\n"
        "    END IF;\n"
        "    IF v_cnt = 1 AND coalesce(v_found, '') <> '' THEN\n"
        "      v_email := v_found;\n"
        "    END IF;\n"
        "  END IF;\n"
        "  IF v_uc = '' AND v_email <> '' THEN\n"
        "    IF v_has_wl_uc THEN\n"
        f"      EXECUTE 'SELECT count(DISTINCT lower(uc)), min(uc) FROM ("
        f"        SELECT ucastnik_kod AS uc FROM {sch}.skoleni_waitlist WHERE lower(participant_email) = lower($1) AND ucastnik_kod <> '''' "
        f"        UNION SELECT ucastnik_kod AS uc FROM {sch}.skoleni_neuspesne_pokusy WHERE lower(participant_email) = lower($1) AND ucastnik_kod <> ''''"
        f"      ) u' INTO v_cnt, v_found USING v_email;\n"
        "    ELSE\n"
        f"      SELECT count(DISTINCT lower(ucastnik_kod)), min(ucastnik_kod) INTO v_cnt, v_found\n"
        f"      FROM {sch}.skoleni_neuspesne_pokusy\n"
        "      WHERE lower(participant_email) = lower(v_email) AND ucastnik_kod <> '';\n"
        "    END IF;\n"
        "    IF v_cnt = 1 AND coalesce(v_found, '') <> '' THEN\n"
        "      v_uc := v_found;\n"
        "    END IF;\n"
        "  END IF;\n"
        "  IF v_email = '' AND v_uc = '' THEN\n"
        "    RAISE EXCEPTION 'POLARITA_IDENTITY_CONFLICT: E-mail účastníka nebo pseudokód účastníka je povinný.';\n"
        "  END IF;\n"
        "  v_eff_email := CASE WHEN v_email <> '' THEN lower(v_email) ELSE 'ucastnik:' || lower(v_uc) END;\n"
        # In-place deduplikace syntetického záznamu ucastnik:<kod>
        "  IF v_email <> '' AND v_uc <> '' THEN\n"
        "    v_synth := 'ucastnik:' || lower(v_uc);\n"
        f"    DELETE FROM {sch}.skoleni_neuspesne_pokusy\n"
        "    WHERE course_code = v_cc AND failed_exam_date = v_dt\n"
        "      AND (lower(participant_email) = v_synth OR (lower(ucastnik_kod) = lower(v_uc) AND lower(participant_email) LIKE 'ucastnik:%'))\n"
        f"      AND EXISTS (SELECT 1 FROM {sch}.skoleni_neuspesne_pokusy e\n"
        "                  WHERE e.course_code = v_cc AND e.failed_exam_date = v_dt AND lower(e.participant_email) = lower(v_email));\n"
        f"    UPDATE {sch}.skoleni_neuspesne_pokusy\n"
        "    SET participant_email = lower(v_email),\n"
        "        ucastnik_kod = v_uc,\n"
        "        protocol_no = CASE WHEN v_proto <> '' THEN v_proto ELSE protocol_no END,\n"
        "        failed_term_id = CASE WHEN v_ftid <> '' THEN v_ftid ELSE failed_term_id END,\n"
        "        failed_term_code = CASE WHEN v_ftcode <> '' THEN v_ftcode ELSE failed_term_code END,\n"
        "        failed_start_time = CASE WHEN v_fstart <> '' THEN v_fstart ELSE failed_start_time END\n"
        "    WHERE course_code = v_cc AND failed_exam_date = v_dt\n"
        "      AND (lower(participant_email) = v_synth OR (lower(ucastnik_kod) = lower(v_uc) AND lower(participant_email) LIKE 'ucastnik:%'));\n"
        "  END IF;\n"
        f"  INSERT INTO {sch}.skoleni_neuspesne_pokusy (participant_email, ucastnik_kod, course_code, failed_exam_date, protocol_no, failed_term_id, failed_term_code, failed_start_time)\n"
        "  VALUES (v_eff_email, v_uc, v_cc, v_dt, v_proto, v_ftid, v_ftcode, v_fstart)\n"
        "  ON CONFLICT (participant_email, course_code, failed_exam_date) DO UPDATE SET\n"
        f"    ucastnik_kod = CASE WHEN EXCLUDED.ucastnik_kod <> '' THEN EXCLUDED.ucastnik_kod ELSE {sch}.skoleni_neuspesne_pokusy.ucastnik_kod END,\n"
        f"    protocol_no = CASE WHEN EXCLUDED.protocol_no <> '' THEN EXCLUDED.protocol_no ELSE {sch}.skoleni_neuspesne_pokusy.protocol_no END,\n"
        f"    failed_term_id = CASE WHEN EXCLUDED.failed_term_id <> '' THEN EXCLUDED.failed_term_id ELSE {sch}.skoleni_neuspesne_pokusy.failed_term_id END,\n"
        f"    failed_term_code = CASE WHEN EXCLUDED.failed_term_code <> '' THEN EXCLUDED.failed_term_code ELSE {sch}.skoleni_neuspesne_pokusy.failed_term_code END,\n"
        f"    failed_start_time = CASE WHEN EXCLUDED.failed_start_time <> '' THEN EXCLUDED.failed_start_time ELSE {sch}.skoleni_neuspesne_pokusy.failed_start_time END;\n"
        # Zpětné storno kolidujících aktivních rezervací: dny +1..+14 vždy; týž den VÝHRADNĚ při známém failed_term_id pro pozdější jiný termín!
        "  IF v_has_terminy THEN\n"
        "    v_reason := 'Zrušeno automaticky: porušení povinného 15denního odstupu od neúspěšné zkoušky (' || v_dt || ').';\n"
        "    CREATE TEMP TABLE IF NOT EXISTS _retro_targets ("
        "      id BIGINT, term_id TEXT, term_code TEXT, prev_status TEXT"
        "    ) ON COMMIT DROP;\n"
        "    TRUNCATE _retro_targets;\n"
        "    IF v_has_wl_uc THEN\n"
        f"      EXECUTE '\n"
        "        INSERT INTO _retro_targets (id, term_id, term_code, prev_status)\n"
        "        SELECT w.id, coalesce(nullif(w.term_id, ''''), t.term_id) AS term_id, t.term_code, upper(w.status) AS prev_status\n"
        f"        FROM {sch}.skoleni_waitlist w\n"
        f"        JOIN {sch}.skoleni_terminy t ON ((coalesce(w.term_id, '''') <> '''' AND t.term_id = w.term_id) OR t.term_code = w.term_code)\n"
        "        WHERE (($1 <> '''' AND lower(w.participant_email) = lower($1)) OR ($2 <> '''' AND lower(coalesce(w.ucastnik_kod, '''')) = lower($2)))\n"
        f"          AND upper(w.status) IN {_SQL_ACTIVE_WL_IN.replace(chr(39), chr(39)*2)}\n"
        "          AND upper(t.course_code) = upper($4)\n"
        "          AND t.exam_date ~ ''^[0-9]{4}-[0-9]{2}-[0-9]{2}$''\n"
        "          AND (\n"
        f"            ((t.exam_date::date - $3::date) > 0 AND (t.exam_date::date - $3::date) < {MIN_RETEST_GAP_DAYS})\n"
        "            OR (\n"
        "              t.exam_date::date = $3::date\n"
        "              AND ($5 <> '''' OR $6 <> '''')\n"
        "              AND $7 <> ''''\n"
        "              AND ($5 = '''' OR upper(t.term_id) <> upper($5))\n"
        "              AND ($6 = '''' OR upper(t.term_code) <> upper($6))\n"
        "              AND t.start_time > $7\n"
        "            )\n"
        "          )' USING v_email, v_uc, v_dt, v_cc, v_ftid, v_ftcode, v_fstart;\n"
        "    ELSIF v_email <> '' THEN\n"
        f"      EXECUTE '\n"
        "        INSERT INTO _retro_targets (id, term_id, term_code, prev_status)\n"
        "        SELECT w.id, coalesce(nullif(w.term_id, ''''), t.term_id) AS term_id, t.term_code, upper(w.status) AS prev_status\n"
        f"        FROM {sch}.skoleni_waitlist w\n"
        f"        JOIN {sch}.skoleni_terminy t ON ((coalesce(w.term_id, '''') <> '''' AND t.term_id = w.term_id) OR t.term_code = w.term_code)\n"
        "        WHERE lower(w.participant_email) = lower($1)\n"
        f"          AND upper(w.status) IN {_SQL_ACTIVE_WL_IN.replace(chr(39), chr(39)*2)}\n"
        "          AND upper(t.course_code) = upper($3)\n"
        "          AND t.exam_date ~ ''^[0-9]{4}-[0-9]{2}-[0-9]{2}$''\n"
        "          AND (\n"
        f"            ((t.exam_date::date - $2::date) > 0 AND (t.exam_date::date - $2::date) < {MIN_RETEST_GAP_DAYS})\n"
        "            OR (\n"
        "              t.exam_date::date = $2::date\n"
        "              AND ($4 <> '''' OR $5 <> '''')\n"
        "              AND $6 <> ''''\n"
        "              AND ($4 = '''' OR upper(t.term_id) <> upper($4))\n"
        "              AND ($5 = '''' OR upper(t.term_code) <> upper($5))\n"
        "              AND t.start_time > $6\n"
        "            )\n"
        "          )' USING v_email, v_dt, v_cc, v_ftid, v_ftcode, v_fstart;\n"
        "    END IF;\n"
        "    FOR v_term IN SELECT DISTINCT term_id, term_code FROM _retro_targets ORDER BY term_id, term_code LOOP\n"
        "      v_lock_ref := coalesce(nullif(v_term.term_id, ''), v_term.term_code);\n"
        "      PERFORM pg_advisory_xact_lock(hashtext('skoleni_waitlist:' || v_lock_ref));\n"
        f"      PERFORM 1 FROM {sch}.skoleni_terminy t WHERE (v_term.term_id <> '' AND t.term_id = v_term.term_id) OR t.term_code = v_term.term_code FOR UPDATE;\n"
        f"      PERFORM 1 FROM {sch}.skoleni_waitlist w WHERE (v_term.term_id <> '' AND w.term_id = v_term.term_id) OR w.term_code = v_term.term_code FOR UPDATE;\n"
        "    END LOOP;\n"
        "    IF v_has_wl_rev THEN\n"
        f"      EXECUTE 'UPDATE {sch}.skoleni_waitlist w SET status = ''zruseno_odstupem_15d'', cancelled_at = COALESCE(w.cancelled_at, NOW()), cancel_reason = $1, manual_review_required = FALSE, review_reason = '''' WHERE w.id IN (SELECT id FROM _retro_targets)' USING v_reason;\n"
        "    ELSE\n"
        f"      UPDATE {sch}.skoleni_waitlist w\n"
        "      SET status = 'zruseno_odstupem_15d',\n"
        "          cancelled_at = COALESCE(w.cancelled_at, NOW()),\n"
        "          cancel_reason = v_reason\n"
        "      WHERE w.id IN (SELECT id FROM _retro_targets);\n"
        "    END IF;\n"
        "    SELECT coalesce(json_agg(id ORDER BY id), '[]'::json) INTO v_cancelled_ids FROM _retro_targets;\n"
        # Atomické FIFO povýšení pro každý aktivní dotčený termín v téže transakci!
        "    FOR v_term IN\n"
        "      SELECT DISTINCT rt.term_id, rt.term_code, t.capacity, t.exam_date, t.course_code\n"
        "      FROM _retro_targets rt\n"
        f"      JOIN {sch}.skoleni_terminy t ON ((rt.term_id <> '' AND t.term_id = rt.term_id) OR t.term_code = rt.term_code)\n"
        "      WHERE upper(t.status) IN ('ACTIVE', 'AKTIVNI')\n"
        "      ORDER BY rt.term_id, rt.term_code\n"
        "    LOOP\n"
        f"      SELECT GREATEST(0, v_term.capacity - count(*)::int) INTO v_free_seats\n"
        f"      FROM {sch}.skoleni_waitlist c\n"
        "      WHERE ((v_term.term_id <> '' AND c.term_id = v_term.term_id) OR c.term_code = v_term.term_code)\n"
        f"        AND upper(c.status) IN {_SQL_CONFIRMED_IN};\n"
        "      IF v_free_seats > 0 THEN\n"
        "        FOR v_prom IN\n"
        f"          SELECT w.id, w.participant_email FROM {sch}.skoleni_waitlist w\n"
        "          WHERE ((v_term.term_id <> '' AND w.term_id = v_term.term_id) OR w.term_code = v_term.term_code)\n"
        f"            AND upper(w.status) IN {_SQL_WAITLISTED_IN}\n"
        "            AND NOT EXISTS (\n"
        f"              SELECT 1 FROM {sch}.skoleni_neuspesne_pokusy p\n"
        "              WHERE upper(p.course_code) = upper(v_term.course_code)\n"
        "                AND p.failed_exam_date ~ '^[0-9]{4}-[0-9]{2}-[0-9]{2}$'\n"
        "                AND v_term.exam_date ~ '^[0-9]{4}-[0-9]{2}-[0-9]{2}$'\n"
        "                AND (v_term.exam_date::date - p.failed_exam_date::date) >= 0\n"
        f"                AND (v_term.exam_date::date - p.failed_exam_date::date) < {MIN_RETEST_GAP_DAYS}\n"
        "                AND (lower(p.participant_email) = lower(w.participant_email)\n"
        "                     OR (coalesce(w.ucastnik_kod, '') <> '' AND (lower(p.ucastnik_kod) = lower(w.ucastnik_kod) OR lower(p.participant_email) = 'ucastnik:' || lower(w.ucastnik_kod))))\n"
        "            )\n"
        "          ORDER BY w.created_at ASC, w.id ASC\n"
        "          LIMIT v_free_seats\n"
        "          FOR UPDATE SKIP LOCKED\n"
        "        LOOP\n"
        f"          UPDATE {sch}.skoleni_waitlist SET status = 'CONFIRMED' WHERE id = v_prom.id;\n"
        "          v_promoted_emails := array_append(v_promoted_emails, v_prom.participant_email);\n"
        "        END LOOP;\n"
        "      END IF;\n"
        "    END LOOP;\n"
        "  END IF;\n"
        "  INSERT INTO _polarita_rec_out VALUES (v_eff_email, v_uc, v_cancelled_ids, coalesce(to_json(v_promoted_emails), '[]'::json));\n"
        "END;\n"
        "$$;\n"
        "SELECT json_build_object("
        "  'participant_email', participant_email,"
        "  'ucastnik_kod', ucastnik_kod,"
        "  'cancelled_waitlist_ids', cancelled_ids,"
        "  'promoted_emails', promoted_emails"
        ")::text FROM _polarita_rec_out LIMIT 1;\n"
        "COMMIT;\n"
    )


class InMemoryTerminyService:
    """In-memory implementace životního cyklu zkouškových termínů a FIFO waitlistu."""

    def __init__(self, state: dict[str, Any], lock: threading.RLock) -> None:
        self.state = state
        self._lock = lock
        self.state.setdefault("skoleni_terminy", load_canonical_exam_terms_2027())
        self.state.setdefault("skoleni_waitlist", [])
        self.state.setdefault("skoleni_neuspesne_pokusy", [])

    def _resolve_unique_identity_unlocked(
        self,
        *,
        participant_email: str = "",
        ucastnik_kod: str = "",
        enforce_no_conflict: bool = False,
    ) -> tuple[str, str]:
        """Jednoznačně doplní a ověří vazbu participant_email <-> ucastnik_kod (NIKDY podle jména)."""
        norm_email = str(participant_email or "").strip().lower()
        clean_uc = str(ucastnik_kod or "").strip()
        norm_uc = clean_uc.lower()

        if norm_email.startswith("ucastnik:"):
            if not clean_uc:
                clean_uc = norm_email.split(":", 1)[1].strip()
                norm_uc = clean_uc.lower()
            norm_email = ""

        all_sources = list(self.state.get("skoleni_waitlist", [])) + list(self.state.get("skoleni_neuspesne_pokusy", []))
        emails_for_uc = (
            {
                str(r.get("participant_email") or "").strip().lower()
                for r in all_sources
                if str(r.get("ucastnik_kod") or "").strip().lower() == norm_uc
                and str(r.get("participant_email") or "").strip()
                and not str(r.get("participant_email") or "").strip().lower().startswith("ucastnik:")
            }
            if norm_uc
            else set()
        )
        codes_for_email = (
            {
                str(r.get("ucastnik_kod") or "").strip()
                for r in all_sources
                if str(r.get("participant_email") or "").strip().lower() == norm_email
                and str(r.get("ucastnik_kod") or "").strip()
            }
            if norm_email
            else set()
        )

        if enforce_no_conflict:
            if norm_email and norm_uc:
                other_emails = {em for em in emails_for_uc if em != norm_email}
                if other_emails:
                    raise ValueError(
                        f"Konflikt identity účastníka: kód '{clean_uc}' je již svázán s e-mailem "
                        f"'{sorted(other_emails)[0]}', nelze jej přiřadit k jinému e-mailu '{norm_email}'."
                    )
                other_codes = [c for c in codes_for_email if c.lower() != norm_uc]
                if other_codes:
                    raise ValueError(
                        f"Konflikt identity účastníka: e-mail '{norm_email}' je již svázán s kódem "
                        f"'{sorted(other_codes)[0]}', nelze jej tiše přepsat na '{clean_uc}'."
                    )

        if not norm_email and len(emails_for_uc) == 1:
            norm_email = next(iter(emails_for_uc))
        if not clean_uc and len({c.lower() for c in codes_for_email}) == 1:
            clean_uc = next(iter(codes_for_email))
        return norm_email, clean_uc

    def _cancel_conflicting_retest_bookings_unlocked(
        self,
        *,
        participant_email: str,
        ucastnik_kod: str,
        course_code: str,
        failed_exam_date: str,
        failed_term_id: str = "",
        failed_term_code: str = "",
        failed_start_time: str = "",
        exclude_term_id: str = "",
        exclude_term_code: str = "",
    ) -> list[int]:
        """Zruší aktivní rezervace v porušení 15denního odstupu (+1..+14 dnů vždy; týž den jen při známém failed_term_id pro pozdější jiný termín)."""
        fail_dt = date.fromisoformat(failed_exam_date)
        norm_email = str(participant_email or "").strip().lower()
        norm_uc = str(ucastnik_kod or "").strip().lower()
        norm_cc = normalize_exam_course_code(course_code)
        ftid_up = str(failed_term_id or "").strip().upper()
        ftcode_up = str(failed_term_code or "").strip().upper()
        fstart = str(failed_start_time or "").strip()
        ex_tid_up = str(exclude_term_id or "").strip().upper()
        ex_tcode_up = str(exclude_term_code or "").strip().upper()
        all_terms = list(self.state.get("skoleni_terminy", []))
        terms_by_id = {str(t["term_id"]): t for t in all_terms}
        terms_by_code = {str(t["term_code"]).upper(): t for t in all_terms}
        if (ftid_up or ftcode_up) and not fstart:
            ft_obj = (
                (terms_by_id.get(failed_term_id) or next((t for t in all_terms if str(t.get("term_id") or "").upper() == ftid_up), None))
                if ftid_up
                else None
            ) or (terms_by_code.get(ftcode_up) if ftcode_up else None)
            if ft_obj is not None:
                fstart = str(ft_obj.get("start_time") or "").strip()
                if not ftid_up:
                    ftid_up = str(ft_obj.get("term_id") or "").strip().upper()
                if not ftcode_up:
                    ftcode_up = str(ft_obj.get("term_code") or "").strip().upper()
        cancelled_ids: list[int] = []
        affected_terms: list[tuple[str, str, int]] = []
        now_iso = datetime.now(timezone.utc).isoformat()

        for wl in self.state.get("skoleni_waitlist", []):
            if str(wl.get("status") or "").strip().upper() not in ACTIVE_WAITLIST_STATUSES:
                continue
            wl_email = str(wl.get("participant_email") or "").strip().lower()
            wl_uc = str(wl.get("ucastnik_kod") or "").strip().lower()
            if not (
                (norm_email and not norm_email.startswith("ucastnik:") and wl_email == norm_email)
                or (norm_uc and wl_uc == norm_uc)
            ):
                continue
            linked = (
                terms_by_id.get(str(wl.get("term_id") or ""))
                or terms_by_code.get(str(wl.get("term_code") or "").upper())
            )
            wl_tid_up = str((linked or wl).get("term_id") or "").strip().upper()
            wl_tcode_up = str((linked or wl).get("term_code") or "").strip().upper()
            if (ex_tid_up and wl_tid_up == ex_tid_up) or (ex_tcode_up and wl_tcode_up == ex_tcode_up):
                continue
            wl_cc = normalize_exam_course_code(str((linked or wl).get("course_code") or ""))
            if norm_cc and wl_cc and wl_cc != norm_cc:
                continue
            ex_date_str = str((linked or wl).get("exam_date") or "").strip()
            if not _DATE_RE.match(ex_date_str):
                continue
            gap = (date.fromisoformat(ex_date_str) - fail_dt).days
            if not (0 <= gap < MIN_RETEST_GAP_DAYS):
                continue
            start_t = str((linked or wl).get("start_time") or "")
            should_cancel = gap > 0
            if gap == 0 and (ftid_up or ftcode_up) and fstart:
                is_same_failed = (ftid_up and wl_tid_up == ftid_up) or (ftcode_up and wl_tcode_up == ftcode_up)
                should_cancel = (not is_same_failed) and bool(start_t) and (start_t > fstart)
            if should_cancel:
                was_conf = str(wl.get("status") or "").strip().upper() in CONFIRMED_WAITLIST_STATUSES
                wl["status"] = "zruseno_odstupem_15d"
                wl["cancelled_at"] = now_iso
                wl["cancel_reason"] = (
                    f"Zrušeno automaticky: porušení povinného {MIN_RETEST_GAP_DAYS}denního odstupu "
                    f"od neúspěšné zkoušky ({failed_exam_date}, odstup {gap} dnů)."
                )
                wl["manual_review_required"] = False
                wl["review_reason"] = ""
                cancelled_ids.append(int(wl["id"]))
                if was_conf and linked is not None and is_term_active(linked.get("status")):
                    affected_terms.append((str(linked["term_id"]), str(linked["term_code"]), int(linked["capacity"])))
        for tid, tcode, cap in affected_terms:
            self._promote_waitlist_to_capacity_unlocked(tid, tcode, cap)
        return cancelled_ids

    def record_failed_exam_attempt(
        self,
        *,
        participant_email: str = "",
        ucastnik_kod: str = "",
        course_code: str,
        failed_exam_date: str,
        protocol_no: str = "",
        failed_term_id: str = "",
        failed_term_code: str = "",
    ) -> dict[str, Any]:
        norm_cc = normalize_exam_course_code(course_code)
        clean_date = str(failed_exam_date or "").strip().split("T", 1)[0]
        if not norm_cc:
            raise ValueError("Kód kurzu je povinný.")
        if not _DATE_RE.match(clean_date):
            raise ValueError(f"Neplatné datum neúspěšné zkoušky: {failed_exam_date!r}")
        date.fromisoformat(clean_date)
        with self._lock:
            resolved_email, resolved_uc = self._resolve_unique_identity_unlocked(
                participant_email=participant_email,
                ucastnik_kod=ucastnik_kod,
                enforce_no_conflict=True,
            )
            eff_email = resolved_email or (f"ucastnik:{resolved_uc.lower()}" if resolved_uc else "")
            if not eff_email:
                raise ValueError("E-mail účastníka nebo pseudokód účastníka je povinný.")
            eff_ftid = str(failed_term_id or "").strip()
            eff_ftcode = str(failed_term_code or "").strip()
            eff_fstart = ""
            if eff_ftid or eff_ftcode:
                all_terms = list(self.state.get("skoleni_terminy", []))
                by_id = [t for t in all_terms if str(t.get("term_id") or "").strip().upper() == eff_ftid.upper()] if eff_ftid else []
                by_code = [t for t in all_terms if str(t.get("term_code") or "").strip().upper() == eff_ftcode.upper()] if eff_ftcode else []
                if eff_ftid and len(by_id) != 1:
                    raise ValueError(
                        f"POLARITA_TERM_MISMATCH: Zadaný termín failed_term_id='{eff_ftid}' nebyl jednoznačně nalezen v rozpisu (nalezeno {len(by_id)})."
                    )
                if eff_ftcode and len(by_code) != 1:
                    raise ValueError(
                        f"POLARITA_TERM_MISMATCH: Zadaný termín failed_term_code='{eff_ftcode}' nebyl jednoznačně nalezen v rozpisu (nalezeno {len(by_code)})."
                    )
                if eff_ftid and eff_ftcode and str(by_id[0].get("term_id") or "").upper() != str(by_code[0].get("term_id") or "").upper():
                    raise ValueError(
                        f"POLARITA_TERM_MISMATCH: Rozpor mezi failed_term_id='{eff_ftid}' a failed_term_code='{eff_ftcode}' — patří různým termínům."
                    )
                ft_obj = by_id[0] if by_id else by_code[0]
                ft_date = str(ft_obj.get("exam_date") or "").strip()
                if ft_date != clean_date:
                    raise ValueError(
                        f"POLARITA_TERM_MISMATCH: Datum termínu {ft_obj.get('term_id')} ({ft_date}) neodpovídá datu neúspěšné zkoušky ({clean_date})."
                    )
                ft_cc = normalize_exam_course_code(str(ft_obj.get("course_code") or ""))
                if norm_cc and ft_cc != norm_cc:
                    raise ValueError(
                        f"POLARITA_TERM_MISMATCH: Kurz termínu {ft_obj.get('term_id')} ({ft_cc}) neodpovídá kurzu neúspěšné zkoušky ({norm_cc})."
                    )
                eff_ftid = str(ft_obj.get("term_id") or eff_ftid)
                eff_ftcode = str(ft_obj.get("term_code") or eff_ftcode)
                eff_fstart = str(ft_obj.get("start_time") or "")
            rows = self.state.setdefault("skoleni_neuspesne_pokusy", [])
            norm_uc = resolved_uc.lower()
            # Deduplikace in-place: najdi existující řádek pro stejný kurz a datum podle e-mailu NEBO ucastnik_kod.
            target_rec: dict[str, Any] | None = None
            for existing in rows:
                if existing["course_code"] != norm_cc or existing["failed_exam_date"] != clean_date:
                    continue
                ex_email = str(existing.get("participant_email") or "").strip().lower()
                ex_uc = str(existing.get("ucastnik_kod") or "").strip().lower()
                same_email = ex_email == eff_email or (resolved_email and ex_email == resolved_email)
                same_uc = bool(norm_uc) and (ex_uc == norm_uc or ex_email == f"ucastnik:{norm_uc}")
                if same_email or same_uc:
                    if resolved_email and (ex_email.startswith("ucastnik:") or not ex_email):
                        existing["participant_email"] = resolved_email
                    if resolved_uc and not existing.get("ucastnik_kod"):
                        existing["ucastnik_kod"] = resolved_uc
                    if protocol_no:
                        existing["protocol_no"] = str(protocol_no).strip()
                    if eff_ftid:
                        existing["failed_term_id"] = eff_ftid
                    if eff_ftcode:
                        existing["failed_term_code"] = eff_ftcode
                    if eff_fstart:
                        existing["failed_start_time"] = eff_fstart
                    target_rec = existing
                    break
            if target_rec is None:
                target_rec = {
                    "participant_email": eff_email,
                    "ucastnik_kod": resolved_uc,
                    "course_code": norm_cc,
                    "failed_exam_date": clean_date,
                    "protocol_no": str(protocol_no or "").strip(),
                    "failed_term_id": eff_ftid,
                    "failed_term_code": eff_ftcode,
                    "failed_start_time": eff_fstart,
                    "created_at": datetime.now(timezone.utc).isoformat(),
                }
                rows.append(target_rec)
            cancelled_wl = self._cancel_conflicting_retest_bookings_unlocked(
                participant_email=resolved_email,
                ucastnik_kod=resolved_uc,
                course_code=norm_cc,
                failed_exam_date=clean_date,
                failed_term_id=eff_ftid,
                failed_term_code=eff_ftcode,
                failed_start_time=eff_fstart,
            )
            out = deepcopy(target_rec)
            out["cancelled_waitlist_ids"] = cancelled_wl
            return out

    def list_failed_exam_attempts(
        self,
        *,
        participant_email: str = "",
        ucastnik_kod: str = "",
        course_code: str = "",
    ) -> list[dict[str, Any]]:
        norm_cc = normalize_exam_course_code(course_code) if course_code else ""
        with self._lock:
            resolved_email, resolved_uc = self._resolve_unique_identity_unlocked(
                participant_email=participant_email,
                ucastnik_kod=ucastnik_kod,
            )
            norm_email = resolved_email or str(participant_email or "").strip().lower()
            norm_uc = (resolved_uc or str(ucastnik_kod or "").strip()).lower()
            candidate_emails: set[str] = set()
            if norm_email:
                candidate_emails.add(norm_email)
            if norm_uc:
                candidate_emails.add(f"ucastnik:{norm_uc}")
            matched: list[dict[str, Any]] = []
            for row in self.state.get("skoleni_neuspesne_pokusy", []):
                row_cc = normalize_exam_course_code(str(row.get("course_code") or ""))
                if norm_cc and row_cc != norm_cc:
                    continue
                row_email = str(row.get("participant_email") or "").strip().lower()
                row_uc = str(row.get("ucastnik_kod") or "").strip().lower()
                if (
                    (candidate_emails and row_email in candidate_emails)
                    or (norm_uc and row_uc == norm_uc)
                ):
                    matched.append(deepcopy(row))
            matched.sort(key=lambda r: str(r.get("failed_exam_date") or ""))
            return matched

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
                or str(raw.get("legacy_moodle_uid") or "").upper() == key_up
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
        ucastnik_kod: str = "",
        course_code: str = "",
        last_failed_exam_date: str = "",
        previous_failed_dates: Sequence[str] = (),
    ) -> dict[str, Any]:
        norm_email = participant_email.strip().lower()
        clean_ucastnik = str(ucastnik_kod or "").strip()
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
            _, resolved_uc = self._resolve_unique_identity_unlocked(
                participant_email=norm_email,
                ucastnik_kod=clean_ucastnik,
                enforce_no_conflict=True,
            )
            eff_uc = clean_ucastnik or resolved_uc
            existing_for_review = next(
                (r for r in term_rows if str(r.get("participant_email") or "").strip().lower() == norm_email
                 and str(r.get("status") or "").strip().upper() in ACTIVE_WAITLIST_STATUSES),
                None,
            )
            if existing_for_review is not None and bool(existing_for_review.get("manual_review_required")):
                raise TermConflictError(
                    str(existing_for_review.get("review_reason") or "").strip()
                    or f"Rezervace pro {norm_email} je pozastavena k ručnímu ověření identity a 15denního odstupu.",
                    reason="identity_conflict_review",
                    current_term=_attach_term_version(deepcopy(auth_term)) if auth_term is not None else None,
                )
            if auth_term is not None:
                cand_emails = {norm_email}
                if eff_uc:
                    cand_emails.add(f"ucastnik:{eff_uc.lower()}")
                stored_fails = [
                    str(r["failed_exam_date"])
                    for r in self.state.get("skoleni_neuspesne_pokusy", [])
                    if (
                        str(r.get("participant_email") or "").lower() in cand_emails
                        or (eff_uc and str(r.get("ucastnik_kod") or "").strip().lower() == eff_uc.lower())
                    )
                    and (not resolved_cc or normalize_exam_course_code(str(r.get("course_code") or "")) == resolved_cc)
                ]
                try:
                    _validate_retest_cooldown_for_booking(
                        str(auth_term.get("exam_date") or ""),
                        last_failed_exam_date=last_failed_exam_date,
                        prior_failed_dates=list(previous_failed_dates) + stored_fails,
                        current_term=_attach_term_version(deepcopy(auth_term)),
                    )
                except TermConflictError as exc:
                    if existing_for_review is not None and not str(existing_for_review.get("ucastnik_kod") or "").strip() and clean_ucastnik:
                        existing_for_review["manual_review_required"] = True
                        existing_for_review["review_reason"] = (
                            f"Nahlášený souběh identity (ucastnik_kod={clean_ucastnik}) s porušením "
                            f"15denního odstupu — vyžaduje ruční ověření identity před potvrzením."
                        )
                    raise
            # Při vzniku/doplnění vazby (participant_email <-> ucastnik_kod) sjednotit syntetické záznamy neúspěchů
            # a zpětně stornovat případné dřívější kolidující rezervace ve 15denním okně (+ FIFO povýšení)!
            if norm_email and eff_uc:
                synth = f"ucastnik:{eff_uc.lower()}"
                for fr in self.state.get("skoleni_neuspesne_pokusy", []):
                    fr_em = str(fr.get("participant_email") or "").strip().lower()
                    fr_uc = str(fr.get("ucastnik_kod") or "").strip().lower()
                    if fr_em == synth or (fr_uc == eff_uc.lower() and fr_em.startswith("ucastnik:")):
                        fr["participant_email"] = norm_email
                        fr["ucastnik_kod"] = eff_uc
                    elif fr_em == norm_email and not fr_uc:
                        fr["ucastnik_kod"] = eff_uc
                for fr in list(self.state.get("skoleni_neuspesne_pokusy", [])):
                    fr_em = str(fr.get("participant_email") or "").strip().lower()
                    fr_uc = str(fr.get("ucastnik_kod") or "").strip().lower()
                    if fr_em == norm_email or fr_uc == eff_uc.lower():
                        f_cc = normalize_exam_course_code(str(fr.get("course_code") or ""))
                        f_dt = str(fr.get("failed_exam_date") or "").strip()
                        if f_cc and _DATE_RE.match(f_dt):
                            self._cancel_conflicting_retest_bookings_unlocked(
                                participant_email=norm_email,
                                ucastnik_kod=eff_uc,
                                course_code=f_cc,
                                failed_exam_date=f_dt,
                                failed_term_id=str(fr.get("failed_term_id") or ""),
                                failed_term_code=str(fr.get("failed_term_code") or ""),
                                failed_start_time=str(fr.get("failed_start_time") or ""),
                                exclude_term_id=resolved_tid,
                                exclude_term_code=effective_code,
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
                if eff_uc:
                    existing["ucastnik_kod"] = eff_uc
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
                "ucastnik_kod": eff_uc,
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
                # P2-05: stav CANCELLED ověřit PŘED kontrolou term_version — opakované odhlášení
                # ze zrušeného termínu vrací čistou idempotentní informaci bez zavádějícího TermConflictError.
                if is_term_active(auth_term.get("status")):
                    actual_ver = compute_exam_term_version(auth_term)
                    term_with_ver = {**deepcopy(auth_term), "term_version": actual_ver}
                    if clean_exp_ver and clean_exp_ver != actual_ver:
                        raise TermConflictError(
                            f"Termín zkoušky {auth_term['term_id']} byl mezi otevřením a odesláním formuláře změněn "
                            f"(aktuálně {auth_term['exam_date']} {auth_term['start_time']}, {auth_term['term_code']}). "
                            "Potvrďte prosím odhlášení na aktuálním termínu.",
                            reason="term_changed",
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
                    "status": "CANCELLED" if (term_is_cancelled or already_cancelled) else "NOT_FOUND",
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
        existing_term = self.get_exam_term(key_up)
        cancelled_ver = (
            compute_exam_term_version({**existing_term, "status": "CANCELLED"})
            if existing_term is not None
            else ""
        )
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
            f"  term_version = {_sql_lit(cancelled_ver)},\n"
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
            "w.participant_email, w.participant_name, coalesce(w.ucastnik_kod, '') AS ucastnik_kod, "
            "w.status, w.cancelled_at, w.cancel_reason, "
            "coalesce(w.manual_review_required, FALSE) AS manual_review_required, "
            "coalesce(w.review_reason, '') AS review_reason, w.created_at "
            f"FROM {sch}.skoleni_waitlist w "
            f"LEFT JOIN {sch}.skoleni_terminy t "
            "  ON (w.term_id <> '' AND t.term_id = w.term_id) OR t.term_code = w.term_code"
            + where
            + " ORDER BY w.id ASC"
        )

    def _resolve_unique_identity_pg(
        self,
        *,
        participant_email: str = "",
        ucastnik_kod: str = "",
        enforce_no_conflict: bool = False,
    ) -> tuple[str, str]:
        """Jednoznačně doplní a ověří vazbu participant_email <-> ucastnik_kod z PG (NIKDY podle jména)."""
        sch = self.schema
        norm_email = str(participant_email or "").strip().lower()
        clean_uc = str(ucastnik_kod or "").strip()
        if norm_email.startswith("ucastnik:"):
            if not clean_uc:
                clean_uc = norm_email.split(":", 1)[1].strip()
            norm_email = ""

        emails_for_uc: list[str] = []
        if clean_uc:
            rows = self._query_json(
                "SELECT DISTINCT lower(em) AS email FROM ("
                f"  SELECT participant_email AS em FROM {sch}.skoleni_waitlist "
                f"  WHERE lower(ucastnik_kod) = {_sql_lit(clean_uc.lower())} AND participant_email <> '' AND lower(participant_email) NOT LIKE 'ucastnik:%' "
                "  UNION "
                f"  SELECT participant_email AS em FROM {sch}.skoleni_neuspesne_pokusy "
                f"  WHERE lower(ucastnik_kod) = {_sql_lit(clean_uc.lower())} AND participant_email <> '' AND lower(participant_email) NOT LIKE 'ucastnik:%' "
                ") u ORDER BY 1"
            )
            emails_for_uc = [str(r.get("email") or "").strip().lower() for r in rows if r.get("email")]

        codes_for_email: list[str] = []
        if norm_email:
            rows = self._query_json(
                "SELECT DISTINCT ucastnik_kod AS uc FROM ("
                f"  SELECT ucastnik_kod FROM {sch}.skoleni_waitlist "
                f"  WHERE lower(participant_email) = {_sql_lit(norm_email)} AND ucastnik_kod <> '' "
                "  UNION "
                f"  SELECT ucastnik_kod FROM {sch}.skoleni_neuspesne_pokusy "
                f"  WHERE lower(participant_email) = {_sql_lit(norm_email)} AND ucastnik_kod <> '' "
                ") u ORDER BY 1"
            )
            codes_for_email = [str(r.get("uc") or "").strip() for r in rows if r.get("uc")]

        if enforce_no_conflict and norm_email and clean_uc:
            other_emails = [em for em in emails_for_uc if em != norm_email]
            if other_emails:
                raise ValueError(
                    f"Konflikt identity účastníka: kód '{clean_uc}' je již svázán s e-mailem "
                    f"'{other_emails[0]}', nelze jej přiřadit k jinému e-mailu '{norm_email}'."
                )
            other_codes = [c for c in codes_for_email if c.lower() != clean_uc.lower()]
            if other_codes:
                raise ValueError(
                    f"Konflikt identity účastníka: e-mail '{norm_email}' je již svázán s kódem "
                    f"'{other_codes[0]}', nelze jej tiše přepsat na '{clean_uc}'."
                )

        if not norm_email and len(emails_for_uc) == 1:
            norm_email = emails_for_uc[0]
        if not clean_uc and len({c.lower() for c in codes_for_email}) == 1:
            clean_uc = codes_for_email[0]

        return norm_email, clean_uc

    def record_failed_exam_attempt(
        self,
        *,
        participant_email: str = "",
        ucastnik_kod: str = "",
        course_code: str,
        failed_exam_date: str,
        protocol_no: str = "",
        failed_term_id: str = "",
        failed_term_code: str = "",
    ) -> dict[str, Any]:
        self.ensure_schema()
        norm_cc = normalize_exam_course_code(course_code)
        clean_date = str(failed_exam_date or "").strip().split("T", 1)[0]
        if not norm_cc:
            raise ValueError("Kód kurzu je povinný.")
        if not _DATE_RE.match(clean_date):
            raise ValueError(f"Neplatné datum neúspěšné zkoušky: {failed_exam_date!r}")
        date.fromisoformat(clean_date)

        clean_proto = str(protocol_no or "").strip()
        sql = build_record_failed_attempt_pg_sql(
            self.schema,
            participant_email=participant_email,
            ucastnik_kod=ucastnik_kod,
            course_code=norm_cc,
            failed_exam_date=clean_date,
            protocol_no=clean_proto,
            failed_term_id=failed_term_id,
            failed_term_code=failed_term_code,
        )
        try:
            out = self._run_sql(sql)
        except RuntimeError as exc:
            msg = str(exc)
            if "POLARITA_IDENTITY_CONFLICT:" in msg:
                raise ValueError(msg.split("POLARITA_IDENTITY_CONFLICT:", 1)[1].strip()) from exc
            if "POLARITA_TERM_MISMATCH:" in msg:
                raise ValueError(msg.split("POLARITA_TERM_MISMATCH:", 1)[1].strip()) from exc
            raise
        jline = next((ln.strip() for ln in reversed(out.splitlines()) if ln.strip().startswith("{")), "{}")
        res_meta = json.loads(jline) if jline else {}
        return {
            "participant_email": str(res_meta.get("participant_email") or ""),
            "ucastnik_kod": str(res_meta.get("ucastnik_kod") or ""),
            "course_code": norm_cc,
            "failed_exam_date": clean_date,
            "protocol_no": clean_proto,
            "cancelled_waitlist_ids": [int(x) for x in (res_meta.get("cancelled_waitlist_ids") or []) if x is not None],
            "promoted_emails": [str(x) for x in (res_meta.get("promoted_emails") or []) if x],
        }

    def list_failed_exam_attempts(
        self,
        *,
        participant_email: str = "",
        ucastnik_kod: str = "",
        course_code: str = "",
    ) -> list[dict[str, Any]]:
        self.ensure_schema()
        resolved_email, resolved_uc = self._resolve_unique_identity_pg(
            participant_email=participant_email,
            ucastnik_kod=ucastnik_kod,
        )
        norm_email = resolved_email or str(participant_email or "").strip().lower()
        norm_ucastnik = (resolved_uc or str(ucastnik_kod or "").strip()).lower()
        norm_cc = normalize_exam_course_code(course_code) if course_code else ""
        sch = self.schema
        match_clauses: list[str] = []
        if norm_email:
            match_clauses.append(f"lower(p.participant_email) = {_sql_lit(norm_email)}")
        if norm_ucastnik:
            match_clauses.append(f"lower(p.ucastnik_kod) = {_sql_lit(norm_ucastnik)}")
            match_clauses.append(f"lower(p.participant_email) = {_sql_lit('ucastnik:' + norm_ucastnik)}")
        if not match_clauses:
            return []
        where_parts = ["(" + " OR ".join(match_clauses) + ")"]
        if norm_cc:
            where_parts.append(f"upper(p.course_code) = {_sql_lit(norm_cc)}")
        return self._query_json(
            "SELECT p.participant_email, p.ucastnik_kod, p.course_code, p.failed_exam_date, p.protocol_no, "
            "coalesce(p.failed_term_id, '') AS failed_term_id, coalesce(p.failed_term_code, '') AS failed_term_code, "
            "coalesce(p.failed_start_time, '') AS failed_start_time, p.created_at "
            f"FROM {sch}.skoleni_neuspesne_pokusy p "
            "WHERE " + " AND ".join(where_parts) + " "
            "ORDER BY p.failed_exam_date ASC, p.id ASC"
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
        ucastnik_kod: str = "",
        course_code: str = "",
        last_failed_exam_date: str = "",
        previous_failed_dates: Sequence[str] = (),
    ) -> dict[str, Any]:
        norm_email = participant_email.strip().lower()
        clean_ucastnik = str(ucastnik_kod or "").strip()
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
        _, resolved_uc = self._resolve_unique_identity_pg(
            participant_email=norm_email,
            ucastnik_kod=clean_ucastnik,
            enforce_no_conflict=True,
        )
        eff_uc = clean_ucastnik or resolved_uc
        def _flag_existing_email_booking_for_review(reason_detail: str) -> None:
            if not clean_ucastnik or not norm_email or not (resolved_tid or effective_code):
                return
            flag_reason = (
                f"Nahlášený souběh identity (ucastnik_kod={clean_ucastnik}) s porušením "
                f"15denního odstupu ({reason_detail}) — vyžaduje ruční ověření identity před potvrzením."
            )
            flag_sql = (
                f"UPDATE {sch}.skoleni_waitlist w "
                "SET manual_review_required = TRUE, "
                f"    review_reason = {_sql_lit(flag_reason)} "
                f"WHERE (({tid_sql} <> '' AND w.term_id = {tid_sql}) OR w.term_code = {t_sql}) "
                f"  AND lower(w.participant_email) = {_sql_lit(norm_email)} "
                "  AND coalesce(w.ucastnik_kod, '') = '' "
                f"  AND upper(w.status) IN {_SQL_ACTIVE_WL_IN};"
            )
            self._run_sql(flag_sql)

        resolved_version = compute_exam_term_version(auth_term) if auth_term is not None else ""
        eff_cap = int(auth_term["capacity"]) if auth_term is not None else int(capacity or resolved_cap)
        eff_course = resolved_cname or course_name or effective_code
        t_sql = _sql_id(effective_code)
        tid_sql = _sql_lit(resolved_tid)
        ver_sql = _sql_lit(resolved_version)
        lock_key = resolved_tid or effective_code

        if auth_term is not None:
            stored_fail_rows = self.list_failed_exam_attempts(
                participant_email=norm_email,
                ucastnik_kod=eff_uc,
                course_code=resolved_cc,
            )
            stored_fails = [str(r["failed_exam_date"]) for r in stored_fail_rows if r.get("failed_exam_date")]
            try:
                _validate_retest_cooldown_for_booking(
                    str(auth_term.get("exam_date") or ""),
                    last_failed_exam_date=last_failed_exam_date,
                    prior_failed_dates=list(previous_failed_dates) + stored_fails,
                    current_term=_attach_term_version(dict(auth_term)),
                )
            except TermConflictError as exc:
                _flag_existing_email_booking_for_review(str(exc))
                raise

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

        id_locks: list[str] = []
        if norm_email:
            id_locks.append(f"skoleni_identity:email:{norm_email}")
        if eff_uc:
            id_locks.append(f"skoleni_identity:uc:{eff_uc.lower()}")
        id_locks.sort()
        id_lock_sql = "".join(
            f"SELECT pg_advisory_xact_lock(hashtext({_sql_lit(k)}));\n" for k in id_locks
        )
        target_exam_date_sql = _sql_lit(str(auth_term.get("exam_date") or "")) if auth_term is not None else "''"
        has_auth_term_sql = "TRUE" if auth_term is not None else "FALSE"

        in_tx_guard_sql = (
            "CREATE TEMP TABLE _polarita_enroll_id (uc TEXT) ON COMMIT DROP;\n"
            "DO $$\n"
            "DECLARE\n"
            f"  v_email TEXT := {_sql_lit(norm_email)};\n"
            f"  v_uc TEXT := {_sql_lit(clean_ucastnik or eff_uc)};\n"
            f"  v_cc TEXT := {_sql_lit(resolved_cc)};\n"
            f"  v_exam_dt TEXT := {target_exam_date_sql};\n"
            f"  v_has_auth BOOLEAN := {has_auth_term_sql};\n"
            f"  v_cur_tid TEXT := {tid_sql};\n"
            f"  v_cur_tcode TEXT := {t_sql};\n"
            "  v_conflict TEXT := '';\n"
            "  v_cnt INT := 0;\n"
            "  v_found TEXT := '';\n"
            "  v_fail_date TEXT := '';\n"
            "  v_gap INT := 0;\n"
            "  v_rev_reason TEXT := '';\n"
            "  v_synth TEXT := '';\n"
            "  v_term RECORD;\n"
            "  v_prom RECORD;\n"
            "  v_lock_ref TEXT;\n"
            "  v_free_seats INT;\n"
            "BEGIN\n"
            # Kontrola, zda existující aktivní rezervace pro tento termín není pozastavena k ručnímu ověření identity!
            f"  SELECT coalesce(nullif(w.review_reason, ''), 'Rezervace je pozastavena k ručnímu ověření identity a 15denního odstupu.')\n"
            "    INTO v_rev_reason\n"
            f"  FROM {sch}.skoleni_waitlist w\n"
            f"  WHERE {wl_match}\n"
            "    AND lower(w.participant_email) = lower(v_email)\n"
            f"    AND upper(w.status) IN {_SQL_ACTIVE_WL_IN}\n"
            "    AND coalesce(w.manual_review_required, FALSE) = TRUE\n"
            "  LIMIT 1;\n"
            "  IF FOUND THEN\n"
            "    RAISE EXCEPTION 'POLARITA_IDENTITY_REVIEW: %', v_rev_reason;\n"
            "  END IF;\n"
            # 1:1 kolizní kontrola identity UVNITŘ transakce pod zámkem (řeší i souběh 2 prvních rezervací na různé termíny!)
            "  IF v_email <> '' AND v_uc <> '' THEN\n"
            f"    SELECT min(lower(em)) INTO v_conflict FROM (\n"
            f"      SELECT participant_email AS em FROM {sch}.skoleni_waitlist WHERE lower(ucastnik_kod) = lower(v_uc) AND participant_email <> '' AND lower(participant_email) NOT LIKE 'ucastnik:%' AND lower(participant_email) <> lower(v_email)\n"
            f"      UNION SELECT participant_email AS em FROM {sch}.skoleni_neuspesne_pokusy WHERE lower(ucastnik_kod) = lower(v_uc) AND participant_email <> '' AND lower(participant_email) NOT LIKE 'ucastnik:%' AND lower(participant_email) <> lower(v_email)\n"
            "    ) u;\n"
            "    IF coalesce(v_conflict, '') <> '' THEN\n"
            "      RAISE EXCEPTION 'POLARITA_IDENTITY_CONFLICT: kód % je již svázán s e-mailem %, nelze jej přiřadit k jinému e-mailu %.', v_uc, v_conflict, lower(v_email);\n"
            "    END IF;\n"
            f"    SELECT min(uc) INTO v_conflict FROM (\n"
            f"      SELECT ucastnik_kod AS uc FROM {sch}.skoleni_waitlist WHERE lower(participant_email) = lower(v_email) AND ucastnik_kod <> '' AND lower(ucastnik_kod) <> lower(v_uc)\n"
            f"      UNION SELECT ucastnik_kod AS uc FROM {sch}.skoleni_neuspesne_pokusy WHERE lower(participant_email) = lower(v_email) AND ucastnik_kod <> '' AND lower(ucastnik_kod) <> lower(v_uc)\n"
            "    ) u;\n"
            "    IF coalesce(v_conflict, '') <> '' THEN\n"
            "      RAISE EXCEPTION 'POLARITA_IDENTITY_CONFLICT: e-mail % je již svázán s kódem %, nelze jej tiše přepsat na %.', lower(v_email), v_conflict, v_uc;\n"
            "    END IF;\n"
            "  END IF;\n"
            # Doplnění ucastnik_kod z aktuální zamčené DB (pokud nebyl zadán)
            "  IF v_uc = '' AND v_email <> '' THEN\n"
            f"    SELECT count(DISTINCT lower(uc)), min(uc) INTO v_cnt, v_found FROM (\n"
            f"      SELECT ucastnik_kod AS uc FROM {sch}.skoleni_waitlist WHERE lower(participant_email) = lower(v_email) AND ucastnik_kod <> ''\n"
            f"      UNION SELECT ucastnik_kod AS uc FROM {sch}.skoleni_neuspesne_pokusy WHERE lower(participant_email) = lower(v_email) AND ucastnik_kod <> ''\n"
            "    ) u;\n"
            "    IF v_cnt = 1 AND coalesce(v_found, '') <> '' THEN\n"
            "      v_uc := v_found;\n"
            "    END IF;\n"
            "  END IF;\n"
            # Transakční kontrola 15denního odstupu UVNITŘ transakce PO získání zámků (eliminuje race proti record_failed_exam_attempt!)
            "  IF v_has_auth AND v_exam_dt ~ '^[0-9]{4}-[0-9]{2}-[0-9]{2}$' THEN\n"
            f"    SELECT p.failed_exam_date, (v_exam_dt::date - p.failed_exam_date::date)::int\n"
            "      INTO v_fail_date, v_gap\n"
            f"    FROM {sch}.skoleni_neuspesne_pokusy p\n"
            "    WHERE (v_cc = '' OR upper(p.course_code) = upper(v_cc))\n"
            "      AND p.failed_exam_date ~ '^[0-9]{4}-[0-9]{2}-[0-9]{2}$'\n"
            "      AND (v_exam_dt::date - p.failed_exam_date::date) >= 0\n"
            f"      AND (v_exam_dt::date - p.failed_exam_date::date) < {MIN_RETEST_GAP_DAYS}\n"
            "      AND (\n"
            "        (v_email <> '' AND lower(p.participant_email) = lower(v_email))\n"
            "        OR (v_uc <> '' AND (lower(p.ucastnik_kod) = lower(v_uc) OR lower(p.participant_email) = 'ucastnik:' || lower(v_uc)))\n"
            "      )\n"
            "    ORDER BY p.failed_exam_date DESC\n"
            "    LIMIT 1;\n"
            "    IF FOUND THEN\n"
            "      RAISE EXCEPTION 'POLARITA_RETEST_COOLDOWN: Opakovanou zkoušku lze vykonat nejdříve po uplynutí 15 dnů od předchozího neúspěchu (neúspěch %, nový termín %, odstup % dnů < 15 dnů).', v_fail_date, v_exam_dt, v_gap;\n"
            "    END IF;\n"
            "  END IF;\n"
            # Při vzniku/propojení vazby (email <-> ucastnik_kod) v této transakci sjednotit syntetické neúspěchy
            # a zpětně stornovat starší kolidující rezervace ve 15denním okně + FIFO povýšit čekatele!
            "  IF v_email <> '' AND v_uc <> '' THEN\n"
            "    v_synth := 'ucastnik:' || lower(v_uc);\n"
            f"    DELETE FROM {sch}.skoleni_neuspesne_pokusy p\n"
            "    WHERE (lower(p.participant_email) = v_synth OR (lower(p.ucastnik_kod) = lower(v_uc) AND lower(p.participant_email) LIKE 'ucastnik:%'))\n"
            f"      AND EXISTS (SELECT 1 FROM {sch}.skoleni_neuspesne_pokusy e\n"
            "                  WHERE e.course_code = p.course_code AND e.failed_exam_date = p.failed_exam_date AND lower(e.participant_email) = lower(v_email));\n"
            f"    UPDATE {sch}.skoleni_neuspesne_pokusy\n"
            "    SET participant_email = lower(v_email), ucastnik_kod = v_uc\n"
            "    WHERE lower(participant_email) = v_synth OR (lower(ucastnik_kod) = lower(v_uc) AND lower(participant_email) LIKE 'ucastnik:%');\n"
            f"    UPDATE {sch}.skoleni_neuspesne_pokusy\n"
            "    SET ucastnik_kod = v_uc\n"
            "    WHERE lower(participant_email) = lower(v_email) AND ucastnik_kod = '';\n"
            "    CREATE TEMP TABLE IF NOT EXISTS _bind_retro (id BIGINT, term_id TEXT, term_code TEXT, fail_date TEXT) ON COMMIT DROP;\n"
            "    TRUNCATE _bind_retro;\n"
            "    INSERT INTO _bind_retro (id, term_id, term_code, fail_date)\n"
            "    SELECT DISTINCT ON (w.id) w.id, coalesce(nullif(w.term_id, ''), t.term_id) AS term_id, t.term_code, p.failed_exam_date\n"
            f"    FROM {sch}.skoleni_waitlist w\n"
            f"    JOIN {sch}.skoleni_terminy t ON ((coalesce(w.term_id, '') <> '' AND t.term_id = w.term_id) OR t.term_code = w.term_code)\n"
            f"    JOIN {sch}.skoleni_neuspesne_pokusy p ON upper(p.course_code) = upper(t.course_code)\n"
            "    WHERE (lower(w.participant_email) = lower(v_email) OR lower(coalesce(w.ucastnik_kod, '')) = lower(v_uc))\n"
            "      AND (lower(p.participant_email) = lower(v_email) OR lower(p.ucastnik_kod) = lower(v_uc))\n"
            f"      AND upper(w.status) IN {_SQL_ACTIVE_WL_IN}\n"
            "      AND NOT ((v_cur_tid <> '' AND t.term_id = v_cur_tid) OR t.term_code = v_cur_tcode)\n"
            "      AND t.exam_date ~ '^[0-9]{4}-[0-9]{2}-[0-9]{2}$'\n"
            "      AND p.failed_exam_date ~ '^[0-9]{4}-[0-9]{2}-[0-9]{2}$'\n"
            "      AND (\n"
            f"        ((t.exam_date::date - p.failed_exam_date::date) > 0 AND (t.exam_date::date - p.failed_exam_date::date) < {MIN_RETEST_GAP_DAYS})\n"
            "        OR (\n"
            "          t.exam_date::date = p.failed_exam_date::date\n"
            "          AND (coalesce(p.failed_term_id, '') <> '' OR coalesce(p.failed_term_code, '') <> '')\n"
            "          AND coalesce(p.failed_start_time, '') <> ''\n"
            "          AND (coalesce(p.failed_term_id, '') = '' OR upper(t.term_id) <> upper(p.failed_term_id))\n"
            "          AND (coalesce(p.failed_term_code, '') = '' OR upper(t.term_code) <> upper(p.failed_term_code))\n"
            "          AND t.start_time > p.failed_start_time\n"
            "        )\n"
            "      )\n"
            "    ORDER BY w.id, p.failed_exam_date DESC;\n"
            "    FOR v_term IN SELECT DISTINCT term_id, term_code FROM _bind_retro ORDER BY term_id, term_code LOOP\n"
            "      v_lock_ref := coalesce(nullif(v_term.term_id, ''), v_term.term_code);\n"
            "      PERFORM pg_advisory_xact_lock(hashtext('skoleni_waitlist:' || v_lock_ref));\n"
            f"      PERFORM 1 FROM {sch}.skoleni_terminy t WHERE (v_term.term_id <> '' AND t.term_id = v_term.term_id) OR t.term_code = v_term.term_code FOR UPDATE;\n"
            f"      PERFORM 1 FROM {sch}.skoleni_waitlist w WHERE (v_term.term_id <> '' AND w.term_id = v_term.term_id) OR w.term_code = v_term.term_code FOR UPDATE;\n"
            "    END LOOP;\n"
            f"    UPDATE {sch}.skoleni_waitlist w\n"
            "    SET status = 'zruseno_odstupem_15d',\n"
            "        cancelled_at = COALESCE(w.cancelled_at, NOW()),\n"
            "        cancel_reason = 'Zrušeno automaticky: porušení povinného 15denního odstupu od neúspěšné zkoušky (' || br.fail_date || ').',\n"
            "        manual_review_required = FALSE,\n"
            "        review_reason = ''\n"
            "    FROM _bind_retro br\n"
            "    WHERE w.id = br.id;\n"
            "    FOR v_term IN\n"
            "      SELECT DISTINCT br.term_id, br.term_code, t.capacity, t.exam_date, t.course_code\n"
            "      FROM _bind_retro br\n"
            f"      JOIN {sch}.skoleni_terminy t ON ((br.term_id <> '' AND t.term_id = br.term_id) OR t.term_code = br.term_code)\n"
            "      WHERE upper(t.status) IN ('ACTIVE', 'AKTIVNI')\n"
            "      ORDER BY br.term_id, br.term_code\n"
            "    LOOP\n"
            f"      SELECT GREATEST(0, v_term.capacity - count(*)::int) INTO v_free_seats\n"
            f"      FROM {sch}.skoleni_waitlist c\n"
            "      WHERE ((v_term.term_id <> '' AND c.term_id = v_term.term_id) OR c.term_code = v_term.term_code)\n"
            f"        AND upper(c.status) IN {_SQL_CONFIRMED_IN};\n"
            "      IF v_free_seats > 0 THEN\n"
            "        FOR v_prom IN\n"
            f"          SELECT w.id FROM {sch}.skoleni_waitlist w\n"
            "          WHERE ((v_term.term_id <> '' AND w.term_id = v_term.term_id) OR w.term_code = v_term.term_code)\n"
            f"            AND upper(w.status) IN {_SQL_WAITLISTED_IN}\n"
            "            AND NOT EXISTS (\n"
            f"              SELECT 1 FROM {sch}.skoleni_neuspesne_pokusy p\n"
            "              WHERE upper(p.course_code) = upper(v_term.course_code)\n"
            "                AND p.failed_exam_date ~ '^[0-9]{4}-[0-9]{2}-[0-9]{2}$'\n"
            "                AND v_term.exam_date ~ '^[0-9]{4}-[0-9]{2}-[0-9]{2}$'\n"
            "                AND (v_term.exam_date::date - p.failed_exam_date::date) >= 0\n"
            f"                AND (v_term.exam_date::date - p.failed_exam_date::date) < {MIN_RETEST_GAP_DAYS}\n"
            "                AND (lower(p.participant_email) = lower(w.participant_email)\n"
            "                     OR (coalesce(w.ucastnik_kod, '') <> '' AND (lower(p.ucastnik_kod) = lower(w.ucastnik_kod) OR lower(p.participant_email) = 'ucastnik:' || lower(w.ucastnik_kod))))\n"
            "            )\n"
            "          ORDER BY w.created_at ASC, w.id ASC\n"
            "          LIMIT v_free_seats\n"
            "          FOR UPDATE SKIP LOCKED\n"
            "        LOOP\n"
            f"          UPDATE {sch}.skoleni_waitlist SET status = 'CONFIRMED' WHERE id = v_prom.id;\n"
            "        END LOOP;\n"
            "      END IF;\n"
            "    END LOOP;\n"
            "  END IF;\n"
            "  INSERT INTO _polarita_enroll_id VALUES (v_uc);\n"
            "END;\n"
            "$$;\n"
        )

        sql = (
            "BEGIN;\n"
            f"SELECT pg_advisory_xact_lock(hashtext({_sql_lit('skoleni_identity_global:' + sch)}));\n"
            + id_lock_sql
            + "SELECT pg_advisory_xact_lock(hashtext(" + _sql_lit("skoleni_waitlist:" + lock_key) + "));\n"
            f"SELECT term_id, status, term_code, term_version, capacity FROM {sch}.skoleni_terminy "
            f"WHERE ({tid_sql} <> '' AND term_id = {tid_sql}) OR term_code = {t_sql} FOR UPDATE;\n"
            f"SELECT id FROM {sch}.skoleni_waitlist w WHERE {wl_match} FOR UPDATE;\n"
            + in_tx_guard_sql
            # Přísné FIFO: případné dřívější čekatele povýšit do volné kapacity dříve než nového zájemce
            + f"UPDATE {sch}.skoleni_waitlist SET status = 'CONFIRMED'\n"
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
            "    term_id, term_version, term_code, course_code, course_name, capacity, participant_email, participant_name, ucastnik_kod, status, cancelled_at, cancel_reason"
            "  ) "
            "  SELECT "
            f"    {tid_sql}, {ver_sql}, {t_sql}, {_sql_lit(resolved_cc)}, "
            "    meta.eff_course, meta.eff_cap, "
            f"    {_sql_lit(norm_email)}, {_sql_lit(participant_name)}, coalesce((SELECT uc FROM _polarita_enroll_id LIMIT 1), {_sql_lit(eff_uc)}), "
            "    CASE WHEN meta.confirmed_cnt < meta.eff_cap THEN 'CONFIRMED' ELSE 'WAITLISTED' END, NULL, '' "
            "  FROM meta "
            "  WHERE meta.term_ok "
            "  ON CONFLICT (term_code, participant_email) DO UPDATE SET "
            "    participant_name = EXCLUDED.participant_name, "
            f"    ucastnik_kod = CASE WHEN EXCLUDED.ucastnik_kod <> '' THEN EXCLUDED.ucastnik_kod ELSE {sch}.skoleni_waitlist.ucastnik_kod END, "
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
            "  RETURNING id, term_id, term_version, term_code, course_code, course_name, capacity, participant_email, participant_name, ucastnik_kod, status, created_at"
            ") SELECT coalesce(json_agg(ins), '[]'::json)::text FROM ins;\n"
            "COMMIT;\n"
        )
        try:
            out = self._run_sql(sql)
        except RuntimeError as exc:
            msg = str(exc)
            if "POLARITA_IDENTITY_CONFLICT:" in msg:
                raise ValueError(msg.split("POLARITA_IDENTITY_CONFLICT:", 1)[1].strip()) from exc
            if "POLARITA_IDENTITY_REVIEW:" in msg:
                detail = msg.split("POLARITA_IDENTITY_REVIEW:", 1)[1].strip().splitlines()[0].strip()
                raise TermConflictError(
                    detail,
                    reason="identity_conflict_review",
                    current_term=_attach_term_version(dict(auth_term)) if auth_term is not None else None,
                ) from exc
            if "POLARITA_RETEST_COOLDOWN:" in msg:
                detail = msg.split("POLARITA_RETEST_COOLDOWN:", 1)[1].strip().splitlines()[0].strip()
                _flag_existing_email_booking_for_review(detail)
                raise TermConflictError(
                    detail,
                    reason="retest_cooldown_15d",
                    current_term=_attach_term_version(dict(auth_term)) if auth_term is not None else None,
                ) from exc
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
                # P2-05: stav CANCELLED ověřit PŘED kontrolou term_version — opakované odhlášení
                # ze zrušeného termínu vrací čistou idempotentní informaci bez zavádějícího TermConflictError.
                actual_ver = compute_exam_term_version(auth_term)
                term_with_ver = {**auth_term, "term_version": actual_ver}
                if is_term_active(auth_term.get("status")):
                    if clean_exp_ver and clean_exp_ver != actual_ver:
                        raise TermConflictError(
                            f"Termín zkoušky {auth_term['term_id']} byl mezi otevřením a odesláním formuláře změněn "
                            f"(aktuálně {auth_term['exam_date']} {auth_term['start_time']}, {auth_term['term_code']}). "
                            "Potvrďte prosím odhlášení na aktuálním termínu.",
                            reason="term_changed",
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
            if (
                is_term_active(auth_term.get("status"))
                and (clean_exp_ver or (clean_ref and not _is_published_alias_for_term(clean_ref, auth_term)))
            ):
                # Pokud je termín v DB již ve stavu CANCELLED, nehlásíme konflikt verze, ale čistě vrátíme již zrušeno.
                tx_guard_sql = (
                    "NOT EXISTS ("
                    f"  SELECT 1 FROM {sch}.skoleni_terminy t "
                    f"  WHERE t.term_id = {tid_lit} "
                    "    AND ("
                    "      upper(t.status) NOT IN ('ACTIVE', 'AKTIVNI') "
                    "      OR ("
                    f"        t.term_code = {code_lit} "
                    f"        AND t.exam_date = {_sql_lit(auth_term['exam_date'])} "
                    f"        AND t.start_time = {_sql_lit(auth_term['start_time'])} "
                    f"        AND t.capacity = {_sql_int(auth_term['capacity'])} "
                    f"        AND t.room = {_sql_lit(auth_term['room'])} "
                    f"        AND (t.term_version = '' OR t.term_version = {_sql_lit(expected_tx_ver)})"
                    "      )"
                    "    )"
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
            if latest is not None and not is_term_active(latest.get("status")):
                return {
                    "found": False,
                    "already_cancelled": True,
                    "freed_seat": False,
                    "promoted_email": None,
                    "term_cancelled": True,
                    "status": "CANCELLED",
                }
            actual_ver = compute_exam_term_version(latest) if latest is not None else ""
            raise TermConflictError(
                f"Termín zkoušky {auth_term['term_id']} byl během odhlášení změněn"
                + (
                    f" na {latest['exam_date']} {latest['start_time']} ({latest['term_code']}). "
                    "Potvrďte prosím odhlášení na aktuálním termínu."
                    if latest is not None
                    else ". Obnovte prosím přehled termínů."
                ),
                reason="term_changed",
                current_term=latest,
                expected_version=clean_exp_ver or expected_tx_ver,
                actual_version=actual_ver,
            )
        if not payload.get("found") and (payload.get("term_cancelled") or payload.get("already_cancelled")):
            payload["status"] = "CANCELLED"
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
