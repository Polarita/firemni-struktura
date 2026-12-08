#!/usr/bin/env python3
"""CLI most pro idempotentní zápis externích elektrikářů do Moodle (krok A-03).

Běží na hostiteli ``polarita-hq`` a bezpečně komunikuje s kontejnerem
``akademie-test`` přes ``incus exec`` jako uživatel ``www-data`` (UID/GID 33).
Vstupy jsou deterministicky validovány v Pythonu a předávány statickému PHP
helperu výhradně přes JSON na ``stdin`` (bez skládání shellových řetězců).
"""

from __future__ import annotations

import argparse
import json
import re
import secrets
import subprocess
import sys
from typing import Any

ALLOWED_COURSES: tuple[str, ...] = (
    "AKAD-POUCENA",
    "AKAD-E2A-ELEKTRO",
    "AKAD-E2A-VEDOUCI",
    "AKAD-TRENAZER-RT",
)

DEFAULT_CONTAINER = "akademie-test"
DEFAULT_BASE_URL = "https://akademie.polarita.cz"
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
    if (!is_enrolled($context, $user->id, '', true)) {
        $plugin->enrol_user($manual, $user->id, $studentRoleId);
    }
    if (!is_enrolled($context, $user->id, '', true)) {
        throw new RuntimeException('Ověření aktivního zápisu do kurzu selhalo.');
    }

    $transaction->allow_commit();

    $out = [
        'user_id' => (int)$user->id,
        'username' => (string)$user->username,
        'email' => (string)$user->email,
        'course_shortname' => (string)$course->shortname,
        'course_url' => $courseUrl,
        'created_user' => $createdUser,
        'enrolled' => true,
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

    parser = argparse.ArgumentParser(
        description="CLI most pro idempotentní zápis externích elektrikářů do Moodle Akademie."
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
        else:
            raise InputValidationError(f"Neznámý příkaz: {args.command}")
    except (InputValidationError, BridgeExecutionError) as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 1

    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
