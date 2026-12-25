#!/usr/bin/env python3
"""CLI most pro idempotentní zápis externích elektrikářů do Moodle (krok A-03).

Běží na hostiteli ``polarita-hq`` a bezpečně komunikuje s kontejnerem
``akademie-test`` přes ``incus exec`` jako uživatel ``www-data`` (UID/GID 33).
Vstupy jsou deterministicky validovány v Pythonu a předávány statickému PHP
helperu výhradně přes JSON na ``stdin`` (bez skládání shellových řetězců).
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
import argparse
from email.message import EmailMessage
from email.utils import formatdate, make_msgid
import json
import os
from pathlib import Path
import re
import secrets
import smtplib
import ssl
import subprocess
import sys
from typing import Any
import urllib.parse

ALLOWED_COURSES: tuple[str, ...] = (
    "AKAD-POUCENA",
    "AKAD-E2A-ELEKTRO",
    "AKAD-E2A-VEDOUCI",
    "AKAD-TRENAZER-RT",
)

PAID_PAYMENT_STATUSES: frozenset[str] = frozenset(
    {"captured", "paid", "settled", "completed", "succeeded"}
)
UNPAID_PAYMENT_STATUSES: frozenset[str] = frozenset(
    {"not_paid", "awaiting", "pending", "canceled", "cancelled", "failed", "requires_action", "refunded"}
)

DEFAULT_CONTAINER = "akademie-test"
DEFAULT_BASE_URL = "https://akademie.polarita.cz"
SUPPORT_PHONE = "+420 217 217 314"
SUPPORT_EMAIL = "info@polarita.cz"
DEFAULT_SMTP_ENV_FILE = Path("/etc/polarita-mail-ocr/forpsi-info.env")
DEFAULT_SMTP_HOST = "smtp.forpsi.com"
DEFAULT_SMTP_PORT = 465
WWW_DATA_UID = "33"
WWW_DATA_GID = "33"

EMAIL_RE = re.compile(r"^[a-z0-9.!#$%&'*+/=?^_`{|}~-]+@[a-z0-9-]+(?:\.[a-z0-9-]+)+$")
CODE_RE = re.compile(r"^[A-Za-z0-9._:/-]+$")
ORDER_REF_RE = re.compile(r"^[A-Za-z0-9._:/ -]{1,128}$")
CONTROL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f]")

# Statický PHP helper spouštěný přes `php8.4 -r`; veškerá uživatelská data čte jen z JSON na STDIN.
PHP_HELPER = r"""
define('CLI_SCRIPT', true);
require '/opt/polarita-akademie/current/config.php';
require_once $CFG->libdir . '/moodlelib.php';
require_once $CFG->dirroot . '/user/lib.php';

try {
    $raw = stream_get_contents(STDIN);
    if ($raw === false || trim($raw) === '') {
        throw new RuntimeException('Chybí vstupní JSON na stdin.');
    }
    $input = json_decode($raw, true, 16, JSON_THROW_ON_ERROR);
    $action = (string)($input['action'] ?? '');
    $baseUrl = rtrim((string)($input['base_url'] ?? 'https://akademie.polarita.cz'), '/');
    $courseShortname = (string)($input['course'] ?? '');

    $admin = get_admin();
    if ($admin) {
        \core\session\manager::set_user($admin);
    }

    $course = $DB->get_record('course', ['shortname' => $courseShortname], '*', MUST_EXIST);
    $context = context_course::instance($course->id);
    $courseUrl = $baseUrl . '/course/view.php?id=' . (int)$course->id;

    if ($action === 'list-enrolled') {
        $users = get_enrolled_users(
            $context,
            '',
            0,
            'u.id, u.username, u.email, u.firstname, u.lastname, u.idnumber, u.suspended',
            'u.lastname ASC, u.firstname ASC, u.id ASC',
            0,
            0,
            true
        );
        $list = [];
        foreach ($users as $u) {
            $list[] = [
                'user_id' => (int)$u->id,
                'username' => (string)$u->username,
                'email' => (string)$u->email,
                'firstname' => (string)$u->firstname,
                'lastname' => (string)$u->lastname,
                'idnumber' => (string)$u->idnumber,
                'suspended' => (bool)$u->suspended,
            ];
        }
        echo json_encode([
            'course_id' => (int)$course->id,
            'course_shortname' => (string)$course->shortname,
            'course_url' => $courseUrl,
            'count' => count($list),
            'enrolled_users' => $list,
        ], JSON_UNESCAPED_UNICODE | JSON_THROW_ON_ERROR) . "\n";
        exit(0);
    }

    if ($action === 'check-enrolment') {
        $email = strtolower(trim((string)($input['email'] ?? '')));
        if ($email === '') {
            throw new RuntimeException('Chybí e-mail účastníka pro ověření zápisu.');
        }
        $matches = $DB->get_records_select(
            'user',
            'mnethostid = :mnet AND deleted = 0 AND ' . $DB->sql_equal('email', ':email', false),
            ['mnet' => (int)$CFG->mnet_localhost_id, 'email' => $email],
            'id ASC'
        );
        if (count($matches) > 1) {
            throw new RuntimeException('V Moodle existuje více aktivních účtů se stejným e-mailem.');
        }
        $user = $matches ? reset($matches) : false;
        if (!$user) {
            echo json_encode([
                'user_found' => false,
                'user_id' => null,
                'username' => null,
                'email' => $email,
                'suspended' => false,
                'course_id' => (int)$course->id,
                'course_shortname' => (string)$course->shortname,
                'course_fullname' => (string)$course->fullname,
                'course_url' => $courseUrl,
                'enrolled' => false,
                'enrolment_count' => 0,
            ], JSON_UNESCAPED_UNICODE | JSON_THROW_ON_ERROR) . "\n";
            exit(0);
        }
        $enrolmentCount = (int)$DB->count_records_sql(
            "SELECT COUNT(ue.id)
               FROM {user_enrolments} ue
               JOIN {enrol} e ON e.id = ue.enrolid
              WHERE e.courseid = :courseid
                AND ue.userid = :userid
                AND ue.status = 0
                AND e.status = 0",
            ['courseid' => (int)$course->id, 'userid' => (int)$user->id]
        );
        $activeEnrolled = ((int)$user->suspended === 0) && is_enrolled($context, $user->id, '', true);
        echo json_encode([
            'user_found' => true,
            'user_id' => (int)$user->id,
            'username' => (string)$user->username,
            'email' => (string)$user->email,
            'suspended' => (bool)$user->suspended,
            'course_id' => (int)$course->id,
            'course_shortname' => (string)$course->shortname,
            'course_fullname' => (string)$course->fullname,
            'course_url' => $courseUrl,
            'enrolled' => $activeEnrolled,
            'enrolment_count' => $activeEnrolled ? max(1, $enrolmentCount) : 0,
        ], JSON_UNESCAPED_UNICODE | JSON_THROW_ON_ERROR) . "\n";
        exit(0);
    }

    if ($action !== 'enroll') {
        throw new RuntimeException('Nepodporovaná akce: ' . $action);
    }

    $email = strtolower(trim((string)($input['email'] ?? '')));
    $firstname = trim((string)($input['firstname'] ?? ''));
    $lastname = trim((string)($input['lastname'] ?? ''));
    $idnumber = trim((string)($input['idnumber'] ?? ''));
    $orderRef = trim((string)($input['order_ref'] ?? ''));
    $password = (string)($input['password'] ?? '');
    $forcePasswordChange = (bool)($input['force_password_change'] ?? true);

    if ($email === '' || $firstname === '' || $lastname === '') {
        throw new RuntimeException('Chybí povinné údaje účastníka (email, firstname, lastname).');
    }

    $transaction = $DB->start_delegated_transaction();

    $matches = $DB->get_records_select(
        'user',
        'mnethostid = :mnet AND deleted = 0 AND ' . $DB->sql_equal('email', ':email', false),
        ['mnet' => (int)$CFG->mnet_localhost_id, 'email' => $email],
        'id ASC'
    );
    if (count($matches) > 1) {
        throw new RuntimeException('V Moodle existuje více aktivních účtů se stejným e-mailem.');
    }

    $user = $matches ? reset($matches) : false;
    $createdUser = false;

    if ($user) {
        if ((int)$user->suspended === 1) {
            throw new RuntimeException('Existující účet účastníka je pozastaven (suspended).');
        }
        if ($idnumber !== '' && trim((string)$user->idnumber) === '') {
            $DB->set_field('user', 'idnumber', $idnumber, ['id' => $user->id]);
            $user->idnumber = $idnumber;
        }
    } else {
        if ($password === '') {
            throw new RuntimeException('Pro vytvoření nového účtu chybí heslo.');
        }
        $baseUsername = preg_replace('/[^a-z0-9._@-]+/', '', $email);
        if ($baseUsername === '' || $baseUsername === null) {
            $baseUsername = 'ucastnik';
        }
        $baseUsername = substr($baseUsername, 0, 90);
        $username = $baseUsername;
        $suffix = 1;
        while ($DB->record_exists('user', ['mnethostid' => (int)$CFG->mnet_localhost_id, 'username' => $username])) {
            $suffix++;
            $username = substr($baseUsername, 0, 88) . '-' . $suffix;
        }
        $userObj = (object)[
            'auth' => 'manual',
            'confirmed' => 1,
            'mnethostid' => 1,
            'username' => $username,
            'password' => $password,
            'email' => $email,
            'firstname' => $firstname,
            'lastname' => $lastname,
            'idnumber' => $idnumber,
            'lang' => 'cs',
        ];
        $uid = user_create_user($userObj, true, false);
        if ($forcePasswordChange) {
            set_user_preference('auth_forcepasswordchange', 1, $uid);
        }
        $user = $DB->get_record('user', ['id' => $uid], '*', MUST_EXIST);
        $createdUser = true;
    }

    $manual = $DB->get_record('enrol', [
        'courseid' => $course->id,
        'enrol' => 'manual',
        'status' => ENROL_INSTANCE_ENABLED,
    ]);
    if (!$manual) {
        throw new RuntimeException('Kurz ' . $course->shortname . ' nemá aktivní instanci enrol_manual.');
    }
    $plugin = enrol_get_plugin('manual');
    if (!$plugin) {
        throw new RuntimeException('Moodle plugin enrol_manual není dostupný.');
    }
    $studentRoleId = (int)$DB->get_field('role', 'id', ['shortname' => 'student'], MUST_EXIST);
    $alreadyEnrolled = is_enrolled($context, $user->id, '', true);
    $createdEnrolment = false;
    if (!$alreadyEnrolled) {
        $plugin->enrol_user($manual, $user->id, $studentRoleId);
        $createdEnrolment = true;
    }
    if (!is_enrolled($context, $user->id, '', true)) {
        throw new RuntimeException('Ověření aktivního zápisu do kurzu selhalo.');
    }
    $enrolmentCount = (int)$DB->count_records_sql(
        "SELECT COUNT(ue.id)
           FROM {user_enrolments} ue
           JOIN {enrol} e ON e.id = ue.enrolid
          WHERE e.courseid = :courseid
            AND ue.userid = :userid
            AND ue.status = 0
            AND e.status = 0",
        ['courseid' => (int)$course->id, 'userid' => (int)$user->id]
    );
    if ($enrolmentCount < 1) {
        $enrolmentCount = 1;
    }

    $transaction->allow_commit();

    $out = [
        'user_id' => (int)$user->id,
        'username' => (string)$user->username,
        'email' => (string)$user->email,
        'course_id' => (int)$course->id,
        'course_shortname' => (string)$course->shortname,
        'course_fullname' => (string)$course->fullname,
        'course_url' => $courseUrl,
        'created_user' => $createdUser,
        'created_enrolment' => $createdEnrolment,
        'already_enrolled' => $alreadyEnrolled,
        'idempotent_replay' => (!$createdUser && $alreadyEnrolled),
        'enrolled' => true,
        'enrolment_count' => $enrolmentCount,
        'login_hint' => $createdUser
            ? 'Nový účet: přihlaste se e-mailem a dočasným heslem (po prvním přihlášení si nastavíte vlastní heslo) a otevře se přímo váš zakoupený kurz.'
            : 'Existující účet: přihlaste se svým stávajícím heslem (případně využijte obnovu hesla) a otevře se přímo váš zakoupený kurz.',
    ];
    if ($createdUser) {
        $out['temp_password'] = $password;
    }
    if ($orderRef !== '') {
        $out['order_ref'] = $orderRef;
    }
    if (trim((string)$user->idnumber) !== '') {
        $out['idnumber'] = (string)$user->idnumber;
    }

    echo json_encode($out, JSON_UNESCAPED_UNICODE | JSON_THROW_ON_ERROR) . "\n";
} catch (Throwable $e) {
    fwrite(STDERR, $e->getMessage() . "\n");
    exit(1);
}
""".strip()


class InputValidationError(ValueError):
    """Chyba deterministické validace vstupních parametrů."""


class BridgeExecutionError(RuntimeError):
    """Chyba při spuštění nebo odpovědi PHP helperu v Moodle."""


class SmtpConfigurationError(RuntimeError):
    """Chybějící nebo neplatná konfigurace SMTP odesílače."""


class SmtpDeliveryError(RuntimeError):
    """Chyba při skutečném předání e-mailové zprávy SMTP přepravci."""


def validate_course(raw: str) -> str:
    """Ověří, že kurz patří mezi 4 povolené kurzy Elektro Akademie."""
    course = raw.strip().upper()
    if course not in ALLOWED_COURSES:
        allowed = ", ".join(ALLOWED_COURSES)
        raise InputValidationError(f"Nepovolený kurz '{raw}'. Povolené hodnoty: {allowed}.")
    return course


def validate_email(raw: str) -> str:
    """Ověří formát a délku e-mailové adresy."""
    email = raw.strip().lower()
    if not email or len(email) > 100 or CONTROL_CHARS_RE.search(email) or not EMAIL_RE.fullmatch(email):
        raise InputValidationError(f"Neplatná e-mailová adresa: {raw!r}")
    return email


def validate_person_name(raw: str, field: str) -> str:
    """Ověří jméno nebo příjmení účastníka bez řídicích znaků a HTML značek."""
    cleaned = " ".join(raw.strip().split())
    if not cleaned or len(cleaned) > 100 or CONTROL_CHARS_RE.search(cleaned) or "<" in cleaned or ">" in cleaned:
        raise InputValidationError(f"Neplatná hodnota pole '{field}': {raw!r}")
    return cleaned


def validate_idnumber(raw: str | None) -> str:
    """Ověří volitelný kód účastníka (`idnumber`)."""
    if raw is None or not raw.strip():
        return ""
    val = raw.strip()
    if len(val) > 64 or not CODE_RE.fullmatch(val):
        raise InputValidationError(f"Neplatný kód účastníka (--idnumber): {raw!r}")
    return val


def validate_order_ref(raw: str | None) -> str:
    """Ověří volitelnou referenci objednávky (`order_ref`)."""
    if raw is None or not raw.strip():
        return ""
    val = raw.strip()
    if CONTROL_CHARS_RE.search(val) or not ORDER_REF_RE.fullmatch(val):
        raise InputValidationError(f"Neplatná reference objednávky (--order-ref): {raw!r}")
    return val


def validate_password(raw: str | None) -> str | None:
    """Ověří volitelné heslo předané pro testovací účely."""
    if raw is None:
        return None
    if len(raw) < 8 or len(raw) > 128 or CONTROL_CHARS_RE.search(raw):
        raise InputValidationError("Heslo (--password) musí mít 8–128 znaků bez řídicích znaků.")
    return raw


def validate_container(raw: str) -> str:
    """Ověří bezpečný název Incus kontejneru."""
    name = raw.strip()
    if not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,62}", name):
        raise InputValidationError(f"Neplatný název kontejneru: {raw!r}")
    return name


def validate_base_url(raw: str) -> str:
    """Ověří veřejnou HTTPS/HTTP adresu Akademie."""
    url = raw.strip().rstrip("/")
    if not re.fullmatch(r"https?://[A-Za-z0-9._:-]{1,200}", url):
        raise InputValidationError(f"Neplatná základní adresa (--base-url): {raw!r}")
    return url


def build_direct_course_url(
    base_url: str = DEFAULT_BASE_URL,
    *,
    course_id: int | None = None,
    course_shortname: str | None = None,
) -> str:
    """Sestaví přímou URL zakoupeného kurzu v Moodle (po přihlášení vrátí studenta přímo do kurzu)."""
    clean_base = validate_base_url(base_url)
    if course_id is not None:
        if isinstance(course_id, bool) or int(course_id) <= 0:
            raise InputValidationError(f"Neplatné Moodle ID kurzu: {course_id!r}")
        return f"{clean_base}/course/view.php?id={int(course_id)}"
    if course_shortname:
        clean_course = validate_course(course_shortname)
        return f"{clean_base}/course/view.php?shortname={urllib.parse.quote(clean_course, safe='')}"
    raise InputValidationError("Pro sestavení přímé URL kurzu zadejte course_id nebo course_shortname.")


def normalize_payment_status(raw: str | None) -> str:
    """Normalizuje stav úhrady objednávky pro vyhodnocení zápisu a opakovaného odeslání přístupu."""
    return str(raw or "").strip().lower()


def is_payment_confirmed(payment_status: str | None) -> bool:
    """Vrátí True pouze pro potvrzenou úhradu objednávky."""
    status = normalize_payment_status(payment_status)
    return status in PAID_PAYMENT_STATUSES and status not in UNPAID_PAYMENT_STATUSES


def generate_temp_password(length: int = 16) -> str:
    """Vygeneruje bezpečné náhodné 16znakové dočasné heslo splňující politiku Moodle."""
    if length < 12:
        raise ValueError("Minimální délka dočasného hesla je 12 znaků.")
    upper = "ABCDEFGHJKLMNPQRSTUVWXYZ"
    lower = "abcdefghijkmnopqrstuvwxyz"
    digits = "23456789"
    symbols = "!@#$%&*+-=?"
    all_chars = upper + lower + digits + symbols

    chars = [
        secrets.choice(upper),
        secrets.choice(upper),
        secrets.choice(lower),
        secrets.choice(lower),
        secrets.choice(digits),
        secrets.choice(digits),
        secrets.choice(symbols),
        secrets.choice(symbols),
    ]
    chars.extend(secrets.choice(all_chars) for _ in range(length - len(chars)))
    secrets.SystemRandom().shuffle(chars)
    return "".join(chars)


def run_moodle_php(container: str, payload: dict[str, Any], timeout: int = 90) -> dict[str, Any]:
    """Spustí statický PHP helper uvnitř kontejneru přes stdin JSON bez shellu."""
    cmd = [
        "incus",
        "exec",
        "-T",
        container,
        "--user",
        WWW_DATA_UID,
        "--group",
        WWW_DATA_GID,
        "--",
        "php8.4",
        "-d",
        "zend.exception_ignore_args=1",
        "-r",
        PHP_HELPER,
    ]
    stdin_bytes = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    try:
        proc = subprocess.run(
            cmd,
            input=stdin_bytes,
            capture_output=True,
            check=False,
            timeout=timeout,
        )
    except FileNotFoundError as exc:
        raise BridgeExecutionError("Příkaz 'incus' není na hostiteli dostupný.") from exc
    except subprocess.SubprocessError as exc:
        raise BridgeExecutionError(f"Selhalo volání incus exec pro '{container}': {exc}") from exc

    stdout = proc.stdout.decode("utf-8", errors="replace").strip()
    stderr = proc.stderr.decode("utf-8", errors="replace").strip()
    if proc.returncode != 0:
        detail = stderr or stdout or f"návratový kód {proc.returncode}"
        raise BridgeExecutionError(f"Moodle helper selhal: {detail}")
    try:
        result = json.loads(stdout)
    except json.JSONDecodeError as exc:
        raise BridgeExecutionError(f"Moodle helper nevrátil platný JSON: {stdout!r}") from exc
    if not isinstance(result, dict):
        raise BridgeExecutionError(f"Neočekávaný formát JSON výstupu: {result!r}")
    return result


def build_enroll_payload(args: argparse.Namespace) -> tuple[str, dict[str, Any]]:
    """Zvaliduje vstupní argumenty pro `enroll` a sestaví payload pro PHP helper."""
    container = validate_container(args.container)
    base_url = validate_base_url(args.base_url)
    email = validate_email(args.email)
    firstname = validate_person_name(args.firstname, "firstname")
    lastname = validate_person_name(args.lastname, "lastname")
    course = validate_course(args.course)
    idnumber = validate_idnumber(args.idnumber)
    order_ref = validate_order_ref(args.order_ref)
    explicit_password = validate_password(args.password)

    if explicit_password is not None:
        password = explicit_password
        force_password_change = False
    else:
        password = generate_temp_password(16)
        force_password_change = True

    payload: dict[str, Any] = {
        "action": "enroll",
        "base_url": base_url,
        "email": email,
        "firstname": firstname,
        "lastname": lastname,
        "course": course,
        "idnumber": idnumber,
        "order_ref": order_ref,
        "password": password,
        "force_password_change": force_password_change,
    }
    return container, payload


def build_list_payload(args: argparse.Namespace) -> tuple[str, dict[str, Any]]:
    """Zvaliduje vstupní argumenty pro `list-enrolled`."""
    container = validate_container(args.container)
    base_url = validate_base_url(args.base_url)
    course = validate_course(args.course)
    return container, {
        "action": "list-enrolled",
        "base_url": base_url,
        "course": course,
    }


def build_check_enrolment_payload(
    *,
    container: str = DEFAULT_CONTAINER,
    base_url: str = DEFAULT_BASE_URL,
    email: str,
    course: str,
) -> tuple[str, dict[str, Any]]:
    """Zvaliduje vstupy a sestaví read-only payload `check-enrolment` pro ověření zápisu v Moodle."""
    clean_container = validate_container(container)
    clean_base = validate_base_url(base_url)
    clean_email = validate_email(email)
    clean_course = validate_course(course)
    return clean_container, {
        "action": "check-enrolment",
        "base_url": clean_base,
        "email": clean_email,
        "course": clean_course,
    }


def enroll_participant_idempotent(
    *,
    email: str,
    firstname: str,
    lastname: str,
    course: str,
    order_ref: str = "",
    idnumber: str | None = None,
    password: str | None = None,
    payment_status: str = "paid",
    container: str = DEFAULT_CONTAINER,
    base_url: str = DEFAULT_BASE_URL,
    executor: Callable[[str, dict[str, Any]], dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Idempotentně zapíše účastníka po potvrzené úhradě a vždy vrátí přímou URL kurzu."""
    if not is_payment_confirmed(payment_status):
        norm_status = normalize_payment_status(payment_status) or "unknown"
        raise InputValidationError(
            f"Nelze zapsat účastníka bez potvrzené úhrady objednávky (stav platby: {norm_status})."
        )
    ns = argparse.Namespace(
        container=container,
        base_url=base_url,
        email=email,
        firstname=firstname,
        lastname=lastname,
        course=course,
        idnumber=idnumber,
        order_ref=order_ref,
        password=password,
    )
    clean_container, payload = build_enroll_payload(ns)
    runner = executor or run_moodle_php
    result = dict(runner(clean_container, payload))
    course_url = str(result.get("course_url") or "").strip()
    if not course_url:
        course_url = build_direct_course_url(
            payload["base_url"],
            course_id=result.get("course_id"),
            course_shortname=payload["course"],
        )
        result["course_url"] = course_url
    result.setdefault("course_shortname", payload["course"])
    result.setdefault("email", payload["email"])
    if payload["order_ref"] and not result.get("order_ref"):
        result["order_ref"] = payload["order_ref"]
    return result


def build_access_email_payload(
    *,
    order_ref: str,
    email: str,
    course_shortname: str,
    course_url: str,
    username: str | None = None,
    course_fullname: str | None = None,
    existing_account: bool = True,
    temp_password: str | None = None,
    base_url: str = DEFAULT_BASE_URL,
) -> dict[str, Any]:
    """Sestaví obsah přístupového e-mailu s přímým odkazem do zakoupeného kurzu."""
    clean_base = validate_base_url(base_url)
    course_label = course_fullname or course_shortname
    login_name = username or email
    reset_url = f"{clean_base}/login/forgot_password.php"

    if existing_account:
        login_line = (
            f"Přihlaste se svým stávajícím účtem ({login_name}). "
            f"Pokud heslo neznáte, obnovíte jej na adrese {reset_url}."
        )
    else:
        if temp_password:
            pwd_part = f" Dočasné heslo: {temp_password} (po prvním přihlášení si zvolíte vlastní heslo)."
        else:
            pwd_part = (
                f" První heslo pro přihlášení nastavíte okamžitě na adrese {reset_url} "
                f"(zadáním přihlašovacího jména nebo e-mailu {email})."
            )
        login_line = f"Přihlašovací jméno: {login_name}.{pwd_part}"

    subject = f"Přístup do Akademie Polarita — {course_label} (objednávka {order_ref})"
    body = (
        f"Dobrý den,\n\n"
        f"potvrzujeme aktivní přístup ke kurzu {course_label} ({course_shortname}) "
        f"k objednávce {order_ref}.\n\n"
        f"Otevřít můj kurz přímo: {course_url}\n"
        f"{login_line}\n\n"
        f"Po přihlášení budete přesměrováni přímo do zakoupeného kurzu.\n"
        f"Potřebujete-li pomoc, obraťte se na podporu Akademie Polarita: "
        f"{SUPPORT_PHONE} · {SUPPORT_EMAIL}.\n"
    )
    return {
        "to": email,
        "subject": subject,
        "body": body,
        "order_ref": order_ref,
        "course_shortname": course_shortname,
        "course_url": course_url,
        "username": login_name,
        "existing_account": existing_account,
    }


def _parse_env_file(env_path: Path) -> dict[str, str]:
    """Bezpečně načte KEY=VALUE proměnné z env souboru (komentáře a uvozovky ignoruje)."""
    values: dict[str, str] = {}
    if not env_path.is_file():
        return values
    for raw_line in env_path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, val = line.split("=", 1)
        key = key.strip()
        val = val.strip()
        if len(val) >= 2 and val[0] == val[-1] and val[0] in {"'", '"'}:
            val = val[1:-1]
        values[key] = val
    return values


def _redact_secret(text: str, secret: str) -> str:
    if not secret:
        return text
    return text.replace(secret, "***REDACTED***")


def load_forpsi_smtp_config(
    env_file: Path | str | None = DEFAULT_SMTP_ENV_FILE,
    *,
    environ: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Načte SMTP konfiguraci Forpsi z env souboru, OpenBao RAM nebo prostředí."""
    file_vals: dict[str, str] = {}
    resolved_path: str | None = None
    p = Path(env_file) if env_file is not None else None
    if p is not None:
        resolved_path = str(p)
        if p.is_file():
            file_vals = _parse_env_file(p)

    env_map = dict(os.environ) if environ is None else dict(environ)
    if (
        not file_vals
        and p == DEFAULT_SMTP_ENV_FILE
        and environ is None
        and not str(env_map.get("FORPSI_MAIL_PASS") or "").strip()
    ):
        import polarita_smtp_relay  # noqa: PLC0415

        file_vals = polarita_smtp_relay.load_forpsi_credentials_from_openbao()
        resolved_path = "openbao:test/data/stalwart-mx"

    def _pick(key: str, default: str) -> str:
        val = env_map.get(key)
        if val is not None and val.strip() != "":
            return val.strip()
        val_f = file_vals.get(key)
        if val_f is not None and val_f.strip() != "":
            return val_f.strip()
        return default

    port_raw = _pick("FORPSI_SMTP_PORT", str(DEFAULT_SMTP_PORT))
    try:
        port = int(port_raw)
    except ValueError as exc:
        raise SmtpConfigurationError(f"Neplatný FORPSI_SMTP_PORT: {port_raw!r}") from exc
    if port <= 0 or port > 65535:
        raise SmtpConfigurationError(f"Neplatný rozsah FORPSI_SMTP_PORT: {port}")

    starttls_raw = _pick("FORPSI_SMTP_STARTTLS", "").lower()
    use_starttls = starttls_raw in {"1", "true", "yes", "on"} or (port == 587 and starttls_raw not in {"0", "false", "no", "off"})

    return {
        "env_file": resolved_path,
        "user": _pick("FORPSI_MAIL_USER", SUPPORT_EMAIL),
        "password": _pick("FORPSI_MAIL_PASS", ""),
        "smtp_host": _pick("FORPSI_SMTP_HOST", DEFAULT_SMTP_HOST),
        "smtp_port": port,
        "use_starttls": use_starttls,
    }


def build_forpsi_smtp_sender(
    env_file: Path | str | None = DEFAULT_SMTP_ENV_FILE,
    *,
    environ: Mapping[str, str] | None = None,
    smtp_factory: Callable[..., Any] | None = None,
    timeout: int = 20,
) -> Callable[[dict[str, Any]], dict[str, Any]]:
    """Sestaví skutečný SMTP odesílač přes Forpsi (SMTP_SSL / STARTTLS + login + send_message).

    Nikdy netvrdí úspěch bez potvrzeného převzetí zprávy SMTP serverem.
    """
    cfg = load_forpsi_smtp_config(env_file=env_file, environ=environ)
    user = str(cfg["user"]).strip()
    password = str(cfg["password"])
    host = str(cfg["smtp_host"]).strip()
    port = int(cfg["smtp_port"])
    use_starttls = bool(cfg["use_starttls"])

    if not user or not host:
        raise SmtpConfigurationError("Chybí konfigurace SMTP hostitele nebo odesílatele (FORPSI_SMTP_HOST / FORPSI_MAIL_USER).")
    if not password and smtp_factory is None:
        raise SmtpConfigurationError(
            f"Chybí přihlašovací heslo FORPSI_MAIL_PASS v {cfg['env_file'] or 'prostředí'} pro skutečné SMTP odeslání."
        )

    def _send(mail_payload: dict[str, Any]) -> dict[str, Any]:
        to_addr = validate_email(str(mail_payload.get("to") or ""))
        subject = str(mail_payload.get("subject") or "").replace("\r", " ").replace("\n", " ").strip()
        if not subject:
            raise SmtpDeliveryError("Předmět přístupového e-mailu nesmí být prázdný.")
        body = str(mail_payload.get("body") or "").strip()
        if not body:
            raise SmtpDeliveryError("Tělo přístupového e-mailu nesmí být prázdné.")

        msg_id = make_msgid(domain="polarita.cz")
        msg = EmailMessage()
        msg["From"] = f"Akademie Polarita <{user}>"
        msg["To"] = to_addr
        msg["Subject"] = subject
        msg["Date"] = formatdate(localtime=True)
        msg["Message-ID"] = msg_id
        msg.set_content(body, subtype="plain", charset="utf-8")

        ssl_ctx = ssl.create_default_context()
        try:
            if smtp_factory is not None:
                client = smtp_factory(host, port, context=ssl_ctx, timeout=timeout, use_starttls=use_starttls)
            elif use_starttls:
                client = smtplib.SMTP(host, port, timeout=timeout)
            else:
                client = smtplib.SMTP_SSL(host, port, context=ssl_ctx, timeout=timeout)

            data_phase_verified = False
            observed_data_response = ""
            try:
                if use_starttls:
                    client.ehlo()
                    client.starttls(context=ssl_ctx)
                    client.ehlo()
                client.login(user, password)
                orig_data = getattr(client, "data", None)
                if callable(orig_data):
                    def _wrapped_data(msg_data: Any) -> tuple[int, bytes]:
                        nonlocal data_phase_verified, observed_data_response
                        d_code, d_msg = orig_data(msg_data)
                        msg_txt = (
                            d_msg.decode("utf-8", errors="replace").strip()
                            if isinstance(d_msg, (bytes, bytearray))
                            else str(d_msg or "").strip()
                        )
                        if int(d_code) != 250:
                            raise SmtpDeliveryError(
                                f"SMTP server nepotvrdil dokončení fáze DATA kódem 250: {d_code} {msg_txt}"
                            )
                        data_phase_verified = True
                        observed_data_response = f"250 {msg_txt}" if msg_txt else "250 OK"
                        return d_code, d_msg

                    client.data = _wrapped_data
                refused = client.send_message(msg)
                if not isinstance(refused, Mapping):
                    raise SmtpDeliveryError(
                        f"SMTP přepravce vrátil neplatný výsledek doručení: {refused!r}"
                    )
                if refused:
                    raise SmtpDeliveryError(f"SMTP server odmítl příjemce: {sorted(refused.keys())}")
                if callable(orig_data) and not data_phase_verified:
                    raise SmtpDeliveryError(
                        "SMTP klient neprovedl dokončení fáze DATA (chybí potvrzení 250 po přenosu těla zprávy)."
                    )
                smtp_response = observed_data_response or "250 OK"
            finally:
                try:
                    client.quit()
                except Exception:
                    pass
        except SmtpDeliveryError:
            raise
        except Exception as exc:
            safe_err = _redact_secret(str(exc), password)[:600]
            raise SmtpDeliveryError(f"SMTP odeslání přes {host}:{port} selhalo: {safe_err}") from exc

        return {
            "ok": True,
            "accepted": True,
            "sent": True,
            "relay_accepted": True,
            "mailbox_delivered": False,
            "delivery_stage": "relay_accepted_data_250",
            "transport_confirmed": True,
            "data_completed": True,
            "transport": "forpsi_smtp_starttls" if use_starttls else "forpsi_smtp_ssl",
            "host": host,
            "port": port,
            "from": user,
            "to": to_addr,
            "accepted_recipients": [to_addr],
            "refused_recipients": [],
            "error": None,
            "smtp_phase": "DATA",
            "smtp_code": 250,
            "smtp_response": smtp_response,
            "message_id": msg_id,
        }

    return _send


_LOCAL_ONLY_TRANSPORTS = frozenset({
    "",
    "none",
    "local",
    "local_only",
    "spool",
    "local_spool",
    "queue",
    "local_queue",
    "stub",
    "mock",
    "noop",
    "dry_run",
    "memory",
    "file",
    "maildir",
})
_QUEUED_LOCAL_TRANSPORTS = frozenset({
    "local",
    "local_only",
    "spool",
    "local_spool",
    "queue",
    "local_queue",
    "file",
    "maildir",
})
_QUEUED_LOCAL_STATUSES = frozenset({
    "queued",
    "queued_local",
    "queued_local_only",
    "spooled",
    "local_only",
})
_UNCONFIRMED_STATUSES = frozenset({
    "draft",
    "prepared",
    "dry_run",
    "stub",
    "not_sent",
    "not_sent_no_transport",
    "not_sent_unconfirmed_transport",
})


_FAILED_DELIVERY_STATUSES = frozenset({
    "failed",
    "send_failed",
    "error",
    "rejected",
    "refused",
    "deferred",
    "bounced",
    "tempfail",
    "permfail",
    "undelivered",
    "not_delivered",
    "cancelled",
    "canceled",
    "timeout",
})
# RFC 5321 Section 4.2 & DATA (Section 4.1.1.4):
# - Řádek SMTP odpovědi má na začátku 3ciferný kód následovaný '-' (pokračování) nebo ' ' (finální řádek).
# - Přijetí dat zprávy po příkazu DATA potvrzuje VÝHRADNĚ dokončená odpověď '250 ' (nikoli 220/221/235 ani neukončená '250-...').
# - Chybové kódy 4xx/5xx se vyhodnocují přísně jako SMTP stavový kód na začátku řádku, nikoli uvnitř textu ID fronty.
_SMTP_ACCEPTED_DATA_CODES = frozenset({250})
_SMTP_NON_DATA_2XX_REASONS: dict[int, str] = {
    220: "pozdrav SMTP serveru (220 Service ready), nikoli potvrzení přijetí zprávy (250)",
    221: "ukončení SMTP relace (221 Closing), nikoli potvrzení přijetí zprávy (250)",
    235: "pouhé přihlášení AUTH (235 Authentication successful), nikoli potvrzení přijetí zprávy (250)",
}
_SMTP_LINE_CODE_RE = re.compile(r"^([1-5]\d{2})(?:([ -])|$)")
_SMTP_NEG_LINE_CODE_RE = re.compile(r"^([45]\d{2})(?:[ -]|$)")
_SMTP_ENHANCED_CODE_RE = re.compile(r"(?:^|\s)([245])\.(\d{1,3})\.(\d{1,3})(?:\s|$)")
_SMTP_NEGATIVE_TEXT_RE = re.compile(
    r"\b(?:user\s+unknown|mailbox\s+unavailable|try\s+again|temp(?:orary)?\s+fail(?:ure)?|"
    r"perm(?:anent)?\s+fail(?:ure)?|rejected|refused|deferred|bounced|greylist(?:ed)?|"
    r"relay\s+access\s+denied|undeliverable|not\s+delivered|delivery\s+failed|denied)\b",
    re.IGNORECASE,
)
_SMTP_ACCEPTED_PHASES = frozenset({
    "data",
    "data_end",
    "end_of_data",
    "data_complete",
    "data_completed",
    "message_accepted",
})
_SMTP_TRANSCRIPT_CMD_RE = re.compile(
    r"^(?:[CS]\s*:\s*|>{1,2}\s*|<{1,2}\s*)?"
    r"(HELO|EHLO|MAIL\s+FROM|RCPT\s+TO|DATA|STARTTLS|AUTH|RSET|NOOP|VRFY|EXPN|QUIT)\b",
    re.IGNORECASE,
)
_SMTP_TRANSCRIPT_PREFIX_RE = re.compile(r"^(?:[CS]\s*:\s*|<{1,2}\s*|>{1,2}\s*)")
_SMTP_PRE_DATA_250_TEXT_RE = re.compile(
    r"(?:"
    r"\b(?:hello|helo|ehlo|pleased\s+to\s+meet|at\s+your\s+service)\b|"
    r"\b(?:pipelining|starttls|8bitmime|smtputf8|enhancedstatuscodes|chunking|etrn|vrfy|expn)\b|"
    r"^250[ -](?:SIZE(?:\s+\d+)?|AUTH(?:[ =].*)?|DSN|HELP)\b|"
    r"\b(?:sender\s+ok|originator\s+ok|mail\s+from|recipient\s+ok|rcpt\s+to|reset\s+state|noop\s+ok|rset\s+ok)\b|"
    r"(?:^|\s)2\.1\.\d{1,3}(?:\s|$)"
    r")",
    re.IGNORECASE,
)


def _parse_smtp_int_code(raw: Any) -> int | None:
    if isinstance(raw, bool) or raw is None:
        return None
    if isinstance(raw, int):
        return raw
    if isinstance(raw, str):
        text = raw.strip()
        if re.fullmatch(r"\d{3}", text):
            return int(text)
    return None


def _reject_non_data_smtp_code(code_val: int) -> str | None:
    if code_val in _SMTP_ACCEPTED_DATA_CODES:
        return None
    if code_val in _SMTP_NON_DATA_2XX_REASONS:
        return f"SMTP kód {code_val} je {_SMTP_NON_DATA_2XX_REASONS[code_val]}."
    return f"SMTP kód {code_val} není platné potvrzení přijetí zprávy po DATA (očekáváno 250)."


def _inspect_smtp_transcript_lines(lines: Sequence[str]) -> tuple[int | None, list[int], str | None]:
    """Ověří SMTP transkript dle RFC 5321 Section 4.1.1.4: vyžaduje průchod fází DATA (DATA / 354) a finální '250 '."""
    line_codes: list[int] = []
    saw_data_cmd = False
    saw_354 = False
    in_data_reply = False
    data_final_250 = False
    post_data_unterminated = False

    for raw_ln in lines:
        ln = _SMTP_TRANSCRIPT_PREFIX_RE.sub("", str(raw_ln or "").lstrip(" \t")).strip()
        if not ln:
            continue
        if ln == ".":
            continue
        m_cmd = _SMTP_TRANSCRIPT_CMD_RE.match(ln)
        if m_cmd:
            cmd = re.sub(r"\s+", " ", m_cmd.group(1).upper())
            if cmd == "DATA":
                saw_data_cmd = True
                in_data_reply = True
                data_final_250 = False
                post_data_unterminated = False
            elif cmd == "QUIT":
                # QUIT smí následovat až po dokončeném 250 po DATA.
                continue
            elif cmd in {"RSET", "HELO", "EHLO", "MAIL FROM", "RCPT TO"}:
                if saw_data_cmd and not data_final_250:
                    return None, line_codes, f"Příkaz {cmd} přerušil nedokončenou fázi SMTP DATA."
            continue

        m_neg = _SMTP_NEG_LINE_CODE_RE.match(ln)
        if m_neg:
            neg_code = int(m_neg.group(1))
            line_codes.append(neg_code)
            return neg_code, line_codes, f"SMTP transkript obsahuje chybový kód {neg_code}: {ln!r}"

        m_line = _SMTP_LINE_CODE_RE.match(ln)
        if not m_line:
            continue
        code_val = int(m_line.group(1))
        sep = m_line.group(2)
        line_codes.append(code_val)

        if code_val == 354:
            saw_354 = True
            in_data_reply = True
            data_final_250 = False
            post_data_unterminated = False
            continue

        if in_data_reply and (saw_data_cmd or saw_354):
            if code_val == 221 and data_final_250:
                continue
            if code_val != 250:
                return code_val, line_codes, f"SMTP odpověď po fázi DATA musí být 250, nikoli {code_val} ({ln!r})."
            for m_enh in _SMTP_ENHANCED_CODE_RE.finditer(ln):
                if m_enh.group(1) in {"4", "5"}:
                    enh = f"{m_enh.group(1)}.{m_enh.group(2)}.{m_enh.group(3)}"
                    return None, line_codes, f"SMTP DATA odpověď obsahuje chybový rozšířený kód {enh}: {ln!r}"
            if _SMTP_NEGATIVE_TEXT_RE.search(ln):
                return None, line_codes, f"SMTP DATA odpověď hlásí odmítnutí nebo selhání doručení: {ln!r}"
            if sep == "-":
                post_data_unterminated = True
                data_final_250 = False
            elif sep == " ":
                if _SMTP_PRE_DATA_250_TEXT_RE.search(ln):
                    return None, line_codes, f"SMTP odpověď '250 ' odpovídá před-DATA fázi, nikoli přijetí zprávy po DATA: {ln!r}"
                post_data_unterminated = False
                data_final_250 = True
            else:
                return None, line_codes, f"SMTP odpověď po DATA musí mít dokončený tvar '250 ' s mezerou: {ln!r}"

    if not (saw_data_cmd or saw_354):
        return (
            None,
            line_codes,
            "SMTP přenos nedoložil fázi DATA (chybí příkaz DATA / odpověď 354; potvrzení z fáze HELO/EHLO/MAIL/RCPT nestačí).",
        )
    if post_data_unterminated or not data_final_250:
        return (
            None,
            line_codes,
            "SMTP fáze DATA nebyla řádně dokončena finálním řádkem '250 ' (RFC 5321 Section 4.1.1.4).",
        )
    return 250, line_codes, None


def _inspect_smtp_response_text(text: str) -> tuple[int | None, list[int], str | None]:
    """Analyzuje text odpovědi vzdáleného SMTP serveru dle RFC 5321 DATA a vrátí (finální_kód, všechny_kódy, důvod_odmítnutí)."""
    raw_lines = [ln.lstrip(" \t") for ln in re.split(r"\r\n|\r|\n", text)]
    lines = [ln for ln in raw_lines if ln.strip()]
    if not lines:
        return None, [], "Prázdná odpověď vzdáleného SMTP serveru."

    # Pokud text obsahuje SMTP příkazy (HELO/EHLO/MAIL FROM/RCPT TO/DATA/QUIT) nebo stav 354,
    # vyhodnoť jej jako celý transkript a vyžaduj průchod fází DATA -> finální '250 '.
    has_transcript_markers = any(
        _SMTP_TRANSCRIPT_CMD_RE.match(_SMTP_TRANSCRIPT_PREFIX_RE.sub("", ln))
        or re.match(r"^(?:[CS]\s*:\s*|<{1,2}\s*|>{1,2}\s*)?354(?:[ -]|$)", ln)
        for ln in lines
    )
    if has_transcript_markers:
        return _inspect_smtp_transcript_lines(lines)

    line_codes: list[int] = []
    final_is_completed_250 = False
    for idx, ln in enumerate(lines):
        is_last = idx == (len(lines) - 1)
        m_neg = _SMTP_NEG_LINE_CODE_RE.match(ln)
        if m_neg:
            neg_code = int(m_neg.group(1))
            line_codes.append(neg_code)
            return neg_code, line_codes, f"SMTP odpověď obsahuje chybový kód {neg_code} na začátku řádku: {ln!r}"

        m_line = _SMTP_LINE_CODE_RE.match(ln)
        if not m_line:
            return None, line_codes, f"Řádek SMTP odpovědi postrádá platný 3ciferný stavový kód na začátku řádku: {ln!r}"

        code_val = int(m_line.group(1))
        sep = m_line.group(2)
        line_codes.append(code_val)

        non_data_reason = _reject_non_data_smtp_code(code_val)
        if non_data_reason is not None:
            return code_val, line_codes, f"{non_data_reason} ({ln!r})"

        if _SMTP_PRE_DATA_250_TEXT_RE.search(ln):
            return (
                None,
                line_codes,
                f"SMTP odpověď 250 pochází z před-DATA fáze (HELO/EHLO/MAIL/RCPT), nikoli z dokončení DATA: {ln!r}",
            )

        if sep == "-":
            if is_last:
                return (
                    None,
                    line_codes,
                    f"Víceřádková SMTP odpověď '250-' nebyla řádně ukončena finálním řádkem '250 ': {ln!r}",
                )
        elif sep == " ":
            if not is_last:
                return (
                    None,
                    line_codes,
                    f"Více samostatných '250 ' řádků bez předchozí fáze DATA/354 nelze přijmout jako potvrzení DATA: {ln!r}",
                )
            final_is_completed_250 = True
        else:
            return (
                None,
                line_codes,
                f"SMTP odpověď po DATA musí obsahovat dokončený tvar '250 ' s mezerou po kódu: {ln!r}",
            )

        for m_enh in _SMTP_ENHANCED_CODE_RE.finditer(ln):
            if m_enh.group(1) in {"4", "5"}:
                enh = f"{m_enh.group(1)}.{m_enh.group(2)}.{m_enh.group(3)}"
                return None, line_codes, f"SMTP odpověď obsahuje chybový rozšířený kód {enh}: {ln!r}"
        if _SMTP_NEGATIVE_TEXT_RE.search(ln):
            return None, line_codes, f"SMTP odpověď hlásí odmítnutí nebo selhání doručení: {ln!r}"

    if not final_is_completed_250:
        return None, line_codes, f"Chybí dokončený finální řádek '250 ' po předání dat: {lines[-1]!r}"
    return 250, line_codes, None


def _evaluate_sender_confirmation(
    sender_res: Any,
    *,
    expected_recipient: str | None = None,
) -> tuple[bool, str, str]:
    """Fail-closed ověření skutečného vzdáleného SMTP/API doručení pro libovolný (i výměnný) adaptér.

    Nikdy nepřijímá pouhé lokální přidělení ``message_id``, lokální spool/frontu,
    libovolný neprázdný text odpovědi bez kladného SMTP kódu ``200..299`` ani protichůdné příznaky.
    """
    if not isinstance(sender_res, Mapping):
        return False, "send_failed", "Přepravce nevrátil strukturované potvrzení převzetí zprávy."

    if (
        sender_res.get("ok") is False
        or sender_res.get("sent") is False
        or sender_res.get("accepted") is False
        or ("delivered" in sender_res and sender_res.get("delivered") is not True)
    ):
        return False, "send_failed", "Přepravce výslovně nepotvrdil odeslání nebo doručení zprávy."

    for neg_flag in ("failed", "rejected", "refused", "deferred", "bounced", "partial_failure", "error_flag", "timeout"):
        if sender_res.get(neg_flag) is True:
            return False, "send_failed", f"Přepravce hlásí protichůdný chybový příznak ({neg_flag}=True)."

    for err_key in ("error", "errors", "smtp_error", "error_message", "exception", "failure_reason", "last_error"):
        err_val = sender_res.get(err_key)
        if err_val not in (None, "", [], {}, False):
            return False, "send_failed", f"Přepravce vrátil chybu v poli '{err_key}': {err_val!r}"

    for refused_key in (
        "refused",
        "refused_recipients",
        "rejected_recipients",
        "failed_recipients",
        "deferred_recipients",
        "bounced_recipients",
    ):
        refused_val = sender_res.get(refused_key)
        if refused_val:
            return False, "send_failed", f"Přepravce odmítl nebo odložil příjemce ({refused_key})."

    raw_status = str(sender_res.get("status") or "").strip().lower()
    raw_transport = str(sender_res.get("transport") or sender_res.get("mode") or "").strip().lower()

    if raw_status in _FAILED_DELIVERY_STATUSES:
        return False, "send_failed", f"Přepravce hlásí neúspěšný stav doručení ({raw_status})."

    if (
        sender_res.get("local_only") is True
        or sender_res.get("queued") is True
        or sender_res.get("spooled") is True
        or raw_status in _QUEUED_LOCAL_STATUSES
        or raw_transport in _QUEUED_LOCAL_TRANSPORTS
    ):
        return (
            False,
            "queued_local_only",
            "Adaptér zprávu pouze zařadil lokálně/do spoolu bez potvrzeného vzdáleného SMTP přenosu.",
        )

    if sender_res.get("dry_run") is True or sender_res.get("transport_confirmed") is False or raw_status in _UNCONFIRMED_STATUSES:
        return (
            False,
            "not_sent_unconfirmed_transport",
            "Adaptér nepotvrdil vzdálený přenos zprávy (transport_confirmed není potvrzen).",
        )

    if raw_transport in _LOCAL_ONLY_TRANSPORTS:
        return (
            False,
            "not_sent_unconfirmed_transport",
            "Adaptér nedoložil vzdálený přepravní kanál (pouhé přidělení lokálního ID zprávy nestačí).",
        )

    if (
        sender_res.get("transport_confirmed") is not True
        or sender_res.get("accepted") is not True
        or sender_res.get("sent") is not True
        or ("ok" in sender_res and sender_res.get("ok") is not True)
    ):
        return (
            False,
            "not_sent_unconfirmed_transport",
            "Chybí konzistentní kladné potvrzení vzdáleného přenosu (ok=True, transport_confirmed=True, accepted=True, sent=True).",
        )

    accepted_rcpts = sender_res.get("accepted_recipients")
    if not isinstance(accepted_rcpts, (list, tuple, set)) or not accepted_rcpts:
        return (
            False,
            "not_sent_unconfirmed_transport",
            "Chybí potvrzený seznam přijatých příjemců (accepted_recipients) ze vzdáleného serveru.",
        )
    norm_rcpts = {str(r).strip().lower() for r in accepted_rcpts if str(r).strip()}
    if not norm_rcpts:
        return (
            False,
            "not_sent_unconfirmed_transport",
            "Seznam přijatých příjemců (accepted_recipients) je prázdný.",
        )
    expected_norm = expected_recipient.strip().lower() if expected_recipient is not None else None
    if expected_norm is not None:
        if expected_norm not in norm_rcpts:
            return (
                False,
                "send_failed",
                f"Vzdálený server nepotvrdil cílového příjemce {expected_recipient}.",
            )
        for to_key in ("to", "recipient"):
            raw_to = sender_res.get(to_key)
            if isinstance(raw_to, str) and raw_to.strip() and raw_to.strip().lower() != expected_norm:
                return (
                    False,
                    "send_failed",
                    f"Potvrzený příjemce v poli '{to_key}' ({raw_to}) neodpovídá cílovému příjemci {expected_recipient}.",
                )

    # Kontrola případné per-recipient mapy odpovědí (pokud ji výměnný adaptér předal).
    for per_rcpt_key in ("recipient_responses", "per_recipient_status", "rcpt_responses"):
        per_map = sender_res.get(per_rcpt_key)
        if isinstance(per_map, Mapping):
            norm_map = {str(k).strip().lower(): v for k, v in per_map.items()}
            targets = [expected_norm] if expected_norm is not None else list(norm_rcpts)
            for target in targets:
                if target not in norm_map:
                    return False, "send_failed", f"V poli '{per_rcpt_key}' chybí potvrzení pro příjemce {target}."
                entry = norm_map[target]
                if isinstance(entry, (tuple, list)) and entry:
                    r_code = _parse_smtp_int_code(entry[0])
                    if r_code is None or r_code not in _SMTP_ACCEPTED_DATA_CODES:
                        return False, "send_failed", f"Příjemce {target} nemá platný SMTP kód 250 ({entry!r})."
                elif isinstance(entry, int) and not isinstance(entry, bool):
                    if entry not in _SMTP_ACCEPTED_DATA_CODES:
                        return False, "send_failed", f"Příjemce {target} nemá platný SMTP kód 250 ({entry})."
                elif isinstance(entry, str):
                    r_final, _, r_err = _inspect_smtp_response_text(entry)
                    if r_err or r_final not in _SMTP_ACCEPTED_DATA_CODES:
                        return False, "send_failed", f"Příjemce {target} nemá dokončenou SMTP 250 odpověď: {r_err or entry!r}"

    # Kontrola explicitního příznaku fáze SMTP DATA (nikdy nepřijmout HELO/EHLO/MAIL FROM/RCPT TO).
    for data_flag_key in ("data_completed", "data_phase_completed", "data_sent"):
        if data_flag_key in sender_res and sender_res.get(data_flag_key) is not True:
            return (
                False,
                "send_failed",
                f"SMTP přenos nepotvrdil dokončení fáze DATA ({data_flag_key}={sender_res.get(data_flag_key)!r}).",
            )

    for phase_key in ("smtp_phase", "phase", "smtp_stage", "stage", "smtp_command", "last_command"):
        raw_phase = sender_res.get(phase_key)
        if raw_phase not in (None, ""):
            norm_phase = re.sub(r"[\s-]+", "_", str(raw_phase).strip().lower())
            if norm_phase not in _SMTP_ACCEPTED_PHASES:
                return (
                    False,
                    "send_failed",
                    f"SMTP potvrzení z fáze '{raw_phase}' (pole '{phase_key}') nestačí — vyžadováno dokončení fáze DATA (RFC 5321 Section 4.1.1.4).",
                )

    for transcript_key in ("smtp_transcript", "transcript", "session_log", "smtp_log"):
        raw_transcript = sender_res.get(transcript_key)
        if raw_transcript not in (None, "", []):
            if isinstance(raw_transcript, str):
                t_lines = [ln for ln in re.split(r"\r\n|\r|\n", raw_transcript) if ln.strip()]
            elif isinstance(raw_transcript, (list, tuple)):
                t_lines = [str(ln) for ln in raw_transcript if str(ln or "").strip()]
            else:
                return False, "send_failed", f"Neplatný formát SMTP transkriptu v poli '{transcript_key}'."
            t_code, _t_codes, t_err = _inspect_smtp_transcript_lines(t_lines)
            if t_err is not None or t_code not in _SMTP_ACCEPTED_DATA_CODES:
                return False, "send_failed", f"Neplatný SMTP transkript v poli '{transcript_key}': {t_err or 'chybí 250 po DATA'}"

    # Kontrola všech explicitních číselných polí SMTP kódu (dle RFC 5321 DATA výhradně 250, nikdy 220/221/235).
    explicit_codes: list[tuple[str, int]] = []
    for code_key in ("smtp_code", "smtp_status", "status_code", "response_code", "code"):
        if code_key in sender_res and sender_res.get(code_key) not in (None, ""):
            parsed_code = _parse_smtp_int_code(sender_res.get(code_key))
            if parsed_code is None:
                return (
                    False,
                    "send_failed",
                    f"Neplatný SMTP kód v poli '{code_key}': {sender_res.get(code_key)!r}",
                )
            non_data_reason = _reject_non_data_smtp_code(parsed_code)
            if non_data_reason is not None:
                return (
                    False,
                    "send_failed",
                    f"Vzdálený SMTP server vrátil neplatný kód v poli '{code_key}': {non_data_reason}",
                )
            explicit_codes.append((code_key, parsed_code))
    if len({c for _, c in explicit_codes}) > 1:
        return (
            False,
            "send_failed",
            f"Rozporné SMTP kódy v odpovědi adaptéru: {explicit_codes!r}",
        )
    explicit_code: int | None = explicit_codes[0][1] if explicit_codes else None

    # Kontrola všech textových odpovědí vzdáleného serveru (odmítne 4xx/5xx i prostý text bez 2xx důkazu).
    response_fields: list[tuple[str, str]] = []
    for resp_key in ("smtp_response", "server_response", "remote_response", "provider_receipt"):
        val = str(sender_res.get(resp_key) or "").strip()
        if val:
            response_fields.append((resp_key, val))

    if not response_fields:
        return (
            False,
            "not_sent_unconfirmed_transport",
            "Chybí odpověď vzdáleného SMTP/API serveru (smtp_response / server_response).",
        )

    text_final_codes: list[int] = []
    for resp_key, resp_text in response_fields:
        final_code, _all_codes, err_reason = _inspect_smtp_response_text(resp_text)
        if err_reason is not None:
            return False, "send_failed", f"Neplatná odpověď v poli '{resp_key}': {err_reason}"
        if final_code is not None:
            if explicit_code is not None and final_code != explicit_code:
                return (
                    False,
                    "send_failed",
                    f"Rozpor mezi explicitním SMTP kódem ({explicit_code}) a kódem v '{resp_key}' ({final_code}).",
                )
            text_final_codes.append(final_code)

    if len(set(text_final_codes)) > 1:
        return (
            False,
            "send_failed",
            f"Rozporné finální SMTP kódy v polích odpovědi: {text_final_codes!r}",
        )

    verified_code = explicit_code if explicit_code is not None else (text_final_codes[0] if text_final_codes else None)
    if verified_code not in _SMTP_ACCEPTED_DATA_CODES:
        return (
            False,
            "send_failed",
            "Chybí ověřený dokončený finální SMTP stavový kód '250 ' po předání dat (RFC 5321 DATA).",
        )

    return True, "access_resent", ""


def _sender_confirmed_delivery(
    sender_res: Any,
    *,
    expected_recipient: str | None = None,
) -> bool:
    """Ověří, že vzdálený přepravce výslovně potvrdil převzetí zprávy (strict fail-closed)."""
    confirmed, _, _ = _evaluate_sender_confirmation(sender_res, expected_recipient=expected_recipient)
    return confirmed


def classify_mail_delivery_result(
    sender_res: Any,
    *,
    expected_recipient: str | None = None,
) -> dict[str, Any]:
    """Fail-closed normalizace odpovědi libovolného mailového adaptéru.

    Rozlišuje převzetí SMTP přenašečem po dokončení fáze DATA (`relay_accepted=True`,
    `mailbox_delivered=False`, `delivery_stage='relay_accepted_data_250'`) od prokázaného
    doručení do cílové schránky (`mailbox_delivered=True`, `delivery_stage='mailbox_delivery_confirmed'`,
    vyžadující explicitní důkaz typu DSN / IMAP / mailbox proof).
    """
    confirmed, status, reason = _evaluate_sender_confirmation(
        sender_res,
        expected_recipient=expected_recipient,
    )
    if confirmed:
        resolved_code = _parse_smtp_int_code(sender_res.get("smtp_code"))
        if resolved_code is None:
            for resp_key in ("smtp_response", "server_response", "remote_response", "provider_receipt"):
                val = str(sender_res.get(resp_key) or "").strip()
                if val:
                    fc, _, _ = _inspect_smtp_response_text(val)
                    if fc is not None:
                        resolved_code = fc
                        break
        proof_type = str(sender_res.get("delivery_proof_type") or "").strip().lower()
        mailbox_delivered = bool(
            sender_res.get("mailbox_delivered") is True
            or sender_res.get("dsn_delivered") is True
            or sender_res.get("imap_delivery_confirmed") is True
            or proof_type in {"dsn", "imap", "mailbox"}
        )
        delivery_stage = "mailbox_delivery_confirmed" if mailbox_delivered else "relay_accepted_data_250"
        return {
            "ok": True,
            "sent": True,
            "accepted": True,
            "relay_accepted": True,
            "mailbox_delivered": mailbox_delivered,
            "delivered": mailbox_delivered,
            "delivery_stage": delivery_stage,
            "transport_confirmed": True,
            "status": "sent",
            "smtp_code": resolved_code,
            "accepted_recipients": list(sender_res.get("accepted_recipients") or []),
            "message_id": str(sender_res.get("message_id") or "").strip(),
            "result": dict(sender_res),
        }
    return {
        "ok": False,
        "sent": False,
        "accepted": False,
        "relay_accepted": False,
        "mailbox_delivered": False,
        "delivered": False,
        "delivery_stage": "failed",
        "transport_confirmed": False,
        "status": status,
        "error": reason,
        "result": dict(sender_res) if isinstance(sender_res, Mapping) else sender_res,
    }


def resend_access_for_order(
    *,
    order_ref: str,
    email: str,
    course: str,
    payment_status: str,
    container: str = DEFAULT_CONTAINER,
    base_url: str = DEFAULT_BASE_URL,
    dry_run: bool = False,
    enrolment_lookup: Callable[[str, str], dict[str, Any]] | None = None,
    email_sender: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Znovu doručí přístup pro 'E-mail nedorazil -> Poslat přístup znovu' bez nové objednávky ani duplicitního zápisu.

    Fail-closed chování — nikdy nevrací ``ok: True`` / ``status: "access_resent"`` bez skutečného
    přepravce potvrzujícího převzetí zprávy:
      a) ``unpaid_order`` — objednávka nemá potvrzenou úhradu,
      b) ``enrolment_missing`` / ``enrolment_failed`` — zápis v Moodle chybí nebo ověření selhalo,
      c) ``dry_run_prepared`` — režim ``dry_run=True`` (ověřen zápis a sestaven koncept, e-mail NEBYL odeslán),
      d) ``not_sent_no_transport`` — není připojen skutečný SMTP přepravce (``ok=False, sent=False, retryable=True``),
      e) ``send_failed`` — odeslání přes SMTP selhalo nebo nebylo potvrzeno (``ok=False, sent=False, retryable=True``),
      f) ``access_resent`` — skutečný přepravce potvrdil převzetí zprávy (``ok=True, sent=True``).
    """
    clean_order_ref = validate_order_ref(order_ref)
    if not clean_order_ref:
        raise InputValidationError("Pro opětovné odeslání přístupu je povinné číslo objednávky (--order-ref).")
    clean_email = validate_email(email)
    clean_course = validate_course(course)
    clean_container = validate_container(container)
    clean_base = validate_base_url(base_url)
    norm_status = normalize_payment_status(payment_status)

    if not is_payment_confirmed(norm_status):
        return {
            "ok": False,
            "status": "unpaid_order",
            "sent": False,
            "resend_performed": False,
            "retryable": False,
            "enrolment_verified": False,
            "creates_new_order": False,
            "creates_duplicate_enrolment": False,
            "order_ref": clean_order_ref,
            "email": clean_email,
            "course_shortname": clean_course,
            "payment_status": norm_status or "unknown",
            "message": (
                f"Objednávka {clean_order_ref} zatím nemá potvrzenou úhradu "
                f"(stav platby: {norm_status or 'neznámý'}). Dokončete prosím úhradu původní objednávky "
                f"nebo vyčkejte na spárování platby — nezakládejte novou objednávku."
            ),
            "support_contact": {"phone": SUPPORT_PHONE, "email": SUPPORT_EMAIL},
        }

    try:
        if enrolment_lookup is not None:
            enrolment_info = dict(enrolment_lookup(clean_email, clean_course))
        else:
            check_container, check_payload = build_check_enrolment_payload(
                container=clean_container,
                base_url=clean_base,
                email=clean_email,
                course=clean_course,
            )
            enrolment_info = dict(run_moodle_php(check_container, check_payload))
    except Exception as exc:
        return {
            "ok": False,
            "status": "enrolment_failed",
            "sent": False,
            "resend_performed": False,
            "retryable": True,
            "enrolment_verified": False,
            "creates_new_order": False,
            "creates_duplicate_enrolment": False,
            "order_ref": clean_order_ref,
            "email": clean_email,
            "course_shortname": clean_course,
            "payment_status": norm_status,
            "error": str(exc),
            "message": (
                f"Úhrada objednávky {clean_order_ref} je potvrzena, ale ověření zápisu v Moodle selhalo. "
                f"Nezakládejte novou objednávku — kontaktujte podporu Akademie ({SUPPORT_PHONE}, {SUPPORT_EMAIL}) "
                f"s číslem objednávky {clean_order_ref}."
            ),
            "support_contact": {"phone": SUPPORT_PHONE, "email": SUPPORT_EMAIL},
        }

    is_enrolled_ok = bool(enrolment_info.get("enrolled")) and not bool(enrolment_info.get("suspended"))
    enrolment_count = int(enrolment_info.get("enrolment_count") or (1 if is_enrolled_ok else 0))
    if not is_enrolled_ok or enrolment_count < 1:
        return {
            "ok": False,
            "status": "enrolment_missing",
            "sent": False,
            "resend_performed": False,
            "retryable": False,
            "enrolment_verified": False,
            "user_found": bool(enrolment_info.get("user_found", False)),
            "enrolment_count": enrolment_count,
            "creates_new_order": False,
            "creates_duplicate_enrolment": False,
            "order_ref": clean_order_ref,
            "email": clean_email,
            "course_shortname": clean_course,
            "payment_status": norm_status,
            "message": (
                f"Úhrada objednávky {clean_order_ref} je potvrzena, ale účastník {clean_email} "
                f"zatím nemá aktivní zápis v kurzu {clean_course}. Nezakládejte novou objednávku — "
                f"podpora dokončí zápis podle čísla objednávky {clean_order_ref} ({SUPPORT_PHONE}, {SUPPORT_EMAIL})."
            ),
            "support_contact": {"phone": SUPPORT_PHONE, "email": SUPPORT_EMAIL},
        }

    course_url = str(enrolment_info.get("course_url") or "").strip()
    if not course_url:
        course_url = build_direct_course_url(
            clean_base,
            course_id=enrolment_info.get("course_id"),
            course_shortname=clean_course,
        )

    mail_payload = build_access_email_payload(
        order_ref=clean_order_ref,
        email=clean_email,
        course_shortname=clean_course,
        course_url=course_url,
        username=enrolment_info.get("username"),
        course_fullname=enrolment_info.get("course_fullname"),
        existing_account=True,
        base_url=clean_base,
    )

    base_meta = {
        "enrolment_verified": True,
        "enrolment_count": enrolment_count,
        "creates_new_order": False,
        "creates_duplicate_enrolment": False,
        "order_ref": clean_order_ref,
        "email": clean_email,
        "user_id": enrolment_info.get("user_id"),
        "username": enrolment_info.get("username") or clean_email,
        "course_id": enrolment_info.get("course_id"),
        "course_shortname": clean_course,
        "course_fullname": enrolment_info.get("course_fullname"),
        "course_url": course_url,
        "payment_status": norm_status,
        "mail": mail_payload,
    }

    if dry_run:
        return {
            **base_meta,
            "ok": True,
            "status": "dry_run_prepared",
            "sent": False,
            "resend_performed": False,
            "retryable": True,
            "dry_run": True,
            "delivery": {"mode": "dry_run", "sent": False},
            "message": (
                f"Zápis ke kurzu {clean_course} pro objednávku {clean_order_ref} byl ověřen v režimu dry-run. "
                f"Přístupový e-mail na adresu {clean_email} NEBYL odeslán."
            ),
        }

    if email_sender is None:
        return {
            **base_meta,
            "ok": False,
            "status": "not_sent_no_transport",
            "sent": False,
            "resend_performed": False,
            "retryable": True,
            "dry_run": False,
            "delivery": {"mode": "none", "sent": False, "reason": "no_transport_configured"},
            "message": (
                f"Zápis ke kurzu {clean_course} pro objednávku {clean_order_ref} byl ověřen, "
                f"ale přístupový e-mail na adresu {clean_email} NEBYL odeslán, protože není připojen "
                f"skutečný SMTP přepravce. Pro skutečné odeslání spusťte příkaz s --send-live-email "
                f"a platnou konfigurací --smtp-env-file; opakování nevytvoří novou objednávku ani duplicitní zápis."
            ),
            "support_contact": {"phone": SUPPORT_PHONE, "email": SUPPORT_EMAIL},
        }

    try:
        sender_res = email_sender(mail_payload)
    except SmtpConfigurationError as exc:
        return {
            **base_meta,
            "ok": False,
            "status": "not_sent_no_transport",
            "sent": False,
            "resend_performed": False,
            "retryable": True,
            "dry_run": False,
            "error": str(exc),
            "delivery": {"mode": "none", "sent": False, "reason": "smtp_not_configured", "error": str(exc)},
            "message": (
                f"Zápis ke kurzu {clean_course} pro objednávku {clean_order_ref} byl ověřen, "
                f"ale přístupový e-mail na adresu {clean_email} NEBYL odeslán — chybí platná konfigurace SMTP "
                f"({exc}). Doplňte konfiguraci a bezpečně opakujte odeslání."
            ),
            "support_contact": {"phone": SUPPORT_PHONE, "email": SUPPORT_EMAIL},
        }
    except Exception as exc:
        return {
            **base_meta,
            "ok": False,
            "status": "send_failed",
            "sent": False,
            "resend_performed": False,
            "retryable": True,
            "dry_run": False,
            "error": str(exc),
            "delivery": {"mode": "sender", "sent": False, "error": str(exc)},
            "message": (
                f"Zápis ke kurzu {clean_course} pro objednávku {clean_order_ref} byl ověřen, "
                f"ale předání přístupového e-mailu přepravci na adresu {clean_email} selhalo ({exc}). "
                f"Opakujte odeslání po obnovení spojení — nový zápis ani objednávka se nevytváří."
            ),
            "support_contact": {"phone": SUPPORT_PHONE, "email": SUPPORT_EMAIL},
        }

    confirmed, fail_status, fail_reason = _evaluate_sender_confirmation(
        sender_res,
        expected_recipient=clean_email,
    )
    if not confirmed:
        return {
            **base_meta,
            "ok": False,
            "status": fail_status,
            "sent": False,
            "resend_performed": False,
            "retryable": True,
            "dry_run": False,
            "error": fail_reason or "Přepravce nepotvrdil převzetí zprávy.",
            "delivery": {
                "mode": "sender",
                "sent": False,
                "accepted": False,
                "transport_confirmed": False,
                "reason": fail_status,
                "result": sender_res,
            },
            "message": (
                f"Zápis ke kurzu {clean_course} pro objednávku {clean_order_ref} byl ověřen, "
                f"ale e-mailový přepravce nepotvrdil vzdálené převzetí zprávy pro {clean_email} "
                f"({fail_status}: {fail_reason}). Požadavek není vyřízen — bezpečně opakujte odeslání."
            ),
            "support_contact": {"phone": SUPPORT_PHONE, "email": SUPPORT_EMAIL},
        }

    return {
        **base_meta,
        "ok": True,
        "status": "access_resent",
        "sent": True,
        "resend_performed": True,
        "retryable": False,
        "dry_run": False,
        "delivery": {
            "mode": "sender",
            "sent": True,
            "accepted": True,
            "transport_confirmed": True,
            "accepted_recipients": list(sender_res.get("accepted_recipients") or [clean_email]),
            "result": sender_res,
        },
        "message": (
            f"Přístup ke kurzu {clean_course} pro objednávku {clean_order_ref} byl ověřen "
            f"a přístupový e-mail byl potvrzeně převzat přepravcem k doručení na adresu {clean_email}."
        ),
    }


class _AkademieArgumentParser(argparse.ArgumentParser):
    """Podporuje příkaz `resend-access` i zkrácený přepínač `--resend-access`."""

    def parse_args(self, args=None, namespace=None):  # type: ignore[override]
        raw = list(sys.argv[1:] if args is None else args)
        if "--resend-access" in raw:
            filtered = [tok for tok in raw if tok != "--resend-access"]
            if not filtered or filtered[0] != "resend-access":
                filtered = ["resend-access", *filtered]
            raw = filtered
        return super().parse_args(raw, namespace)


def build_parser() -> argparse.ArgumentParser:
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument(
        "--container",
        default=DEFAULT_CONTAINER,
        help=f"Název Incus kontejneru Moodle (výchozí: {DEFAULT_CONTAINER}).",
    )
    common.add_argument(
        "--base-url",
        default=DEFAULT_BASE_URL,
        help=f"Veřejná adresa Akademie pro course_url (výchozí: {DEFAULT_BASE_URL}).",
    )

    parser = _AkademieArgumentParser(
        description=(
            "CLI most pro idempotentní zápis externích elektrikářů do Moodle Akademie "
            "(podporuje také `--resend-access` pro opětovné doručení přístupu bez nové objednávky)."
        )
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_enroll = sub.add_parser(
        "enroll",
        parents=[common],
        help="Najde/vytvoří uživatele v Moodle a zapíše jej do zvoleného kurzu.",
    )
    p_enroll.add_argument("--email", required=True, help="E-mail účastníka.")
    p_enroll.add_argument("--firstname", required=True, help="Jméno účastníka.")
    p_enroll.add_argument("--lastname", required=True, help="Příjmení účastníka.")
    p_enroll.add_argument(
        "--course",
        required=True,
        help=f"Kód kurzu ({', '.join(ALLOWED_COURSES)}).",
    )
    p_enroll.add_argument("--order-ref", default=None, help="Volitelná reference objednávky.")
    p_enroll.add_argument("--idnumber", default=None, help="Volitelný kód účastníka (Moodle idnumber).")
    p_enroll.add_argument(
        "--password",
        default=None,
        help="Volitelné heslo pro testování (místo automaticky generovaného 16znakového hesla).",
    )
    p_enroll.add_argument(
        "--dry-run",
        action="store_true",
        help="Zvaliduje vstupy a vypíše plánovaný JSON bez volání kontejneru.",
    )

    p_list = sub.add_parser(
        "list-enrolled",
        parents=[common],
        help="Vypíše aktivně zapsané účastníky ve zvoleném kurzu.",
    )
    p_list.add_argument(
        "--course",
        required=True,
        help=f"Kód kurzu ({', '.join(ALLOWED_COURSES)}).",
    )

    p_resend = sub.add_parser(
        "resend-access",
        parents=[common],
        help="Ověří stav úhrady a zápisu v Moodle a znovu odešle přístupový e-mail (ekvivalent `--resend-access`).",
    )
    p_resend.add_argument("--order-ref", required=True, help="Číslo nebo reference objednávky.")
    p_resend.add_argument("--email", required=True, help="E-mail účastníka.")
    p_resend.add_argument(
        "--course",
        required=True,
        help=f"Kód kurzu ({', '.join(ALLOWED_COURSES)}).",
    )
    p_resend.add_argument(
        "--payment-status",
        required=True,
        help="Aktuální stav platby objednávky (např. paid, captured, awaiting, not_paid, failed).",
    )
    p_resend.add_argument(
        "--dry-run",
        action="store_true",
        help="Ověří úhradu a zápis a připraví zprávu bez odeslání e-mailu.",
    )
    p_resend.add_argument(
        "--send-live-email",
        action="store_true",
        help="Odešle přístupový e-mail přes skutečný Forpsi SMTP přepravce (bez tohoto přepínače příkaz fail-closed vrátí not_sent_no_transport).",
    )
    p_resend.add_argument(
        "--smtp-env-file",
        default=str(DEFAULT_SMTP_ENV_FILE),
        help=f"Cesta k souboru s SMTP přihlašovacími údaji (výchozí: {DEFAULT_SMTP_ENV_FILE}).",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        if args.command == "enroll":
            container, payload = build_enroll_payload(args)
            if args.dry_run:
                plan = {
                    "dry_run": True,
                    "container": container,
                    "action": "enroll",
                    "email": payload["email"],
                    "firstname": payload["firstname"],
                    "lastname": payload["lastname"],
                    "course_shortname": payload["course"],
                    "course_url": build_direct_course_url(payload["base_url"], course_shortname=payload["course"]),
                    "idnumber": payload["idnumber"],
                    "order_ref": payload["order_ref"],
                    "force_password_change": payload["force_password_change"],
                }
                print(json.dumps(plan, ensure_ascii=False, indent=2))
                return 0
            result = run_moodle_php(container, payload)
        elif args.command == "list-enrolled":
            container, payload = build_list_payload(args)
            result = run_moodle_php(container, payload)
        elif args.command == "resend-access":
            live_sender: Callable[[dict[str, Any]], dict[str, Any]] | None = None
            if not args.dry_run and bool(args.send_live_email):
                smtp_env_file = args.smtp_env_file

                def _lazy_forpsi_sender(mail_payload: dict[str, Any]) -> dict[str, Any]:
                    sender_fn = build_forpsi_smtp_sender(env_file=smtp_env_file)
                    return sender_fn(mail_payload)

                live_sender = _lazy_forpsi_sender

            result = resend_access_for_order(
                order_ref=args.order_ref,
                email=args.email,
                course=args.course,
                payment_status=args.payment_status,
                container=args.container,
                base_url=args.base_url,
                dry_run=bool(args.dry_run),
                email_sender=live_sender,
            )
            print(json.dumps(result, ensure_ascii=False, indent=2))
            return 0 if result.get("ok") else 1
        else:
            raise InputValidationError(f"Neznámý příkaz: {args.command}")
    except (InputValidationError, BridgeExecutionError) as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 1

    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
