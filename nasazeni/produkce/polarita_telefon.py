"""Pravidla firemních hovorů sdílená profilem a hlasovou ústřednou."""
from __future__ import annotations

from contextlib import contextmanager, closing
from dataclasses import dataclass
import hashlib
import html
import json
from pathlib import Path
import re
import secrets
import sqlite3
import time
from urllib.parse import urlencode

RUNTIME = Path("/run/polarita-volani")
SETTINGS = Path("/etc/polarita/voice-hub/prijemci.json")
# Přidělené řady podle metodiky rozšiřování firmy. SUB, zařízení a servis sem nepatří.
STAFF = re.compile(r"(?:10(?!00)[0-9]{2}|2[0-9]{3}|5[0-4][0-9]{2})")
SIP_ID = re.compile(r"0000[0-9]{4}-[0-9]{4}-4000-8004-([0-9]{4})[0-9a-f]{8}")


@dataclass(frozen=True)
class Person:
    uid: str
    extension: str
    role: str

    @property
    def key(self):
        return hashlib.sha256(f"{self.uid}/{self.extension}/{self.role}".encode()).hexdigest()


def employee(extension):
    return bool(STAFF.fullmatch(extension)) and extension != "5000"


def resolve(pf, extension, *, token=None):
    """Keycloak je zdrojem totožnosti. Nejednoznačné, neaktivní či cizí přiřazení odmítni."""
    if not employee(extension):
        return None
    token = token or pf.kc_token()
    query = urlencode({"q": "employee_id:" + extension, "enabled": "true", "max": 2})
    users = pf.kc_api(token, "GET", "/users?" + query) or []
    if len(users) != 1:
        return None
    user = users[0]
    attrs = user.get("attributes") or {}
    roles = attrs.get("employment_type") or []
    if (user.get("enabled") is not True or not user.get("id")
            or attrs.get("employee_id") != [extension] or len(roles) != 1):
        return None
    role = roles[0]
    if role not in ("STAT", "EMP", "BRI") or (role == "BRI") != extension.startswith("5"):
        return None
    if not user.get("email"):
        return None
    try:
        consented = pf.get_consent(extension, user["email"])
    except TypeError:
        consented = pf.get_consent(extension)
    if not consented:
        return None
    return Person(user["id"], extension, role)


def recipient(pf, target):
    """Jednatele vyhledej podle aktuální role, při nejednoznačnosti vyžádej klapku."""
    if target != "STAT":
        return resolve(pf, target)
    query = urlencode({"q": "employment_type:STAT", "enabled": "true", "max": 2})
    token = pf.kc_token()
    users = pf.kc_api(token, "GET", "/users?" + query) or []
    if len(users) != 1:
        return None
    ids = (users[0].get("attributes") or {}).get("employee_id") or []
    if len(ids) != 1:
        return None
    person = resolve(pf, ids[0], token=token)
    if person and person.role == "STAT" and person.uid == users[0].get("id"):
        return person
    return None


def profile_person(profile):
    p = Person(profile.get("uid", ""), profile.get("employee_id", ""), profile.get("employment_type", ""))
    if (not p.uid or profile.get("is_partner") or not employee(p.extension or "")
            or p.role not in ("STAT", "EMP", "BRI")):
        raise PermissionError("Tato služba je dostupná aktivním zaměstnancům.")
    return p


def preferences(person):
    # Výjimky patří konkrétnímu držiteli, nepřecházejí na dalšího uživatele klapky.
    if not SETTINGS.exists():
        return {}
    policy = json.loads(SETTINGS.read_text(encoding="utf-8")).get(person.key, {})
    if not isinstance(policy, dict):
        raise ValueError("Chybná pravidla příjemce.")
    return policy


@contextmanager
def state():
    RUNTIME.mkdir(mode=0o700, exist_ok=True)
    with closing(sqlite3.connect(RUNTIME / "requests.db", timeout=4)) as db:
        db.execute("BEGIN IMMEDIATE")
        db.execute("""CREATE TABLE IF NOT EXISTS requests (
            id TEXT PRIMARY KEY, holder TEXT NOT NULL, ext TEXT NOT NULL,
            kind TEXT NOT NULL, expires INTEGER NOT NULL)""")
        db.execute("DELETE FROM requests WHERE expires<=?", (int(time.time()),))
        yield db
        db.commit()


def issue(person, kind, seconds=300, key=None):
    key = key or secrets.token_urlsafe(24)
    with state() as db:
        if kind in ("confirm", "hangup"):
            old = db.execute("SELECT id FROM requests WHERE holder=? AND kind=?",
                             (person.key, kind)).fetchone()
            if old:
                return old[0]
        db.execute("INSERT INTO requests VALUES(?,?,?,?,?)",
                   (key, person.key, person.extension, kind, int(time.time()) + seconds))
    return key


def pending(person):
    with state() as db:
        return [r[0] for r in db.execute(
            "SELECT id FROM requests WHERE holder=? AND kind='confirm'", (person.key,))]


def consume(key, holder, kind):
    with state() as db:
        return db.execute("DELETE FROM requests WHERE id=? AND holder=? AND kind=?",
                          (key, holder, kind)).rowcount == 1


def reserve(person, kind):
    with state() as db:
        return db.execute("INSERT OR IGNORE INTO requests VALUES(?,?,?,?,?)", (
            kind + ":" + person.extension, person.key, person.extension, kind, int(time.time()) + 45
        )).rowcount == 1


def reserve_screen(person, caller, *, is_live=None):
    """Opakovaný pokyn, i jinak formulovaný, nespustí nový pokus o totéž spojení."""
    digest = hashlib.sha256(caller.encode()).hexdigest()
    once = "attempt:" + person.extension + ":" + digest
    hold = "screen:" + person.extension
    now = int(time.time())
    with state() as db:
        if db.execute("SELECT id FROM requests WHERE id IN (?, ?)", (once, hold)).fetchone():
            return False
        # Při pomalém přechodu na zálohu může soukromý dotaz trvat déle než
        # běžná ochrana před opakováním. Zbylý záznam po zavěšení sám neblokuje.
        if is_live is not None:
            pending = db.execute("SELECT id FROM requests WHERE ext=? AND kind='screening'",
                                 (person.extension,))
            if any(is_live(key.split(":", 1)[0]) for key, in pending):
                return False
        for key, seconds in ((once, 1800), (hold, 45)):
            db.execute("INSERT INTO requests VALUES(?,?,?,?,?)",
                       (key, person.key, person.extension, "screen", now + seconds))
    return True


def revoke(extension):
    if (RUNTIME / "requests.db").exists():
        with state() as db:
            db.execute("DELETE FROM requests WHERE ext=?", (extension,))


def profile_page(profile, prefix, message=""):
    p = profile_person(profile)
    root = html.escape(prefix.rstrip("/"), quote=True)
    forms = []
    def button(kind, key, label):
        return (f'<form method="post" action="{root}/telefon/volani">'
                f'<input type="hidden" name="kind" value="{kind}">'
                f'<input type="hidden" name="key" value="{html.escape(key, quote=True)}">'
                f'<button type="submit">{label}</button></form>')
    for req in pending(p):
        forms.append('<section><h2>Žádost z recepce</h2>'
                     '<p>Potvrďte jen vlastní žádost z posledních pěti minut. '
                     'Pokud jste s recepcí nemluvili, žádost odmítněte.</p>'
                     + button("confirm", req, "Potvrdit a zavolat na mou klapku")
                     + button("reject", req, "Odmítnout žádost") + '</section>')
    forms.append(button("self", issue(p, "self"), "Zavolat na mou klapku"))
    return f"""<!doctype html><html lang="cs"><meta charset="utf-8">
    <meta name="viewport" content="width=device-width,initial-scale=1">
    <title>Volání na mou klapku · Polarita</title>
    <style>body{{margin:3rem auto;max-width:38rem;padding:0 1.2rem;font:17px/1.5 system-ui;color:#16293b}}
    section{{padding:1rem;background:#eff6fa;border-radius:12px;margin:1.5rem 0}}
    button{{background:#075775;color:white;font:inherit;border:0;border-radius:7px;padding:.7rem 1rem;margin:.4rem 0;cursor:pointer}}
    a{{color:#075775}}[role=status]{{font-weight:600}}</style>
    <a href="{root}/">Zpět do profilu</a><h1>Volání na klapku {p.extension}</h1>
    <p role="status">{html.escape(message)}</p>
    <p>Recepce vám zavolá do Linphonu. Nechte zapnutý Tailscale a zkontrolujte přihlášení telefonu.
    Tento hovor se nepřepojuje na mobil. Hlasová služba pořizuje záznam a přepis.</p>
    {''.join(forms)}<p><a href="{root}/telefon/volani">Obnovit přehled žádostí</a></p></html>"""


def profile_action(profile, form, dial):
    person = profile_person(profile)
    kind = form.get("kind")
    if kind not in ("self", "confirm", "reject") or set(form) != {"kind", "key"}:
        raise PermissionError("Neplatná žádost.")
    if not consume(form["key"], person.key, "confirm" if kind == "reject" else kind):
        raise PermissionError("Žádost již není platná. Otevřete přehled znovu.")
    if kind == "reject":
        return "Žádost byla odmítnuta."
    result = dial(person)
    return {
        "queued": "Ústředna přijala pokyn k volání. Zvednutí telefonu zatím není potvrzené.",
        "recent": "Nedávno už jste požádali o hovor. Zkuste to za 45 sekund.",
        "unavailable": "Telefon není dostupný. Zkontrolujte Tailscale a přihlášení Linphonu.",
    }.get(result, "Volání nyní nelze potvrdit. Zkontrolujte přiřazení klapky.")
