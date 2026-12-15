#!/usr/bin/env python3
"""Deterministický syntetický Incus E2E testovací server pro Balíček S6 (živá příručka).

Bezpečnostní pravidla (fail-closed):
- Poslouchá výhradně na lokální smyčce (`127.0.0.1` / `localhost` / `::1`).
- Používá výhradně dočasnou syntetickou databázi SQLite (0 produkčních dat, 0 PII, 0 tajemství).
- Každá stránka obsahuje povinný pruh `data-testid="env-banner"` s textem `TESTOVACÍ PROSTŘEDÍ`.
- Podatelna ISDS míří výhradně na testovací endpoint `https://czebox.cz/DS/dz`.
"""

from __future__ import annotations

import argparse
from html import escape
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import sqlite3
import tempfile
from typing import Any
from urllib.parse import parse_qs, urlsplit

ALLOWED_BIND_HOSTS: frozenset[str] = frozenset({"127.0.0.1", "localhost", "::1"})
TEST_ISDS_ENDPOINT = "https://czebox.cz/DS/dz"

_BASE_CSS = """
body { font-family: system-ui, sans-serif; margin: 0; background: #f8fafc; color: #0f172a; }
header.banner { background: #b45309; color: #fff; padding: 10px 20px; font-weight: 700; letter-spacing: 0.04em; }
main { max-width: 960px; margin: 24px auto; background: #fff; padding: 24px; border-radius: 10px; box-shadow: 0 2px 10px rgba(15,23,42,0.08); }
h1, h2 { margin-top: 0; color: #0f172a; }
.card { border: 1px solid #cbd5e1; border-radius: 8px; padding: 16px; margin: 14px 0; background: #f8fafc; }
label { display: block; font-weight: 600; margin-top: 10px; }
input, select, textarea { width: 100%; max-width: 520px; padding: 8px; margin-top: 4px; border: 1px solid #94a3b8; border-radius: 6px; box-sizing: border-box; }
button { margin-top: 12px; padding: 8px 16px; background: #0369a1; color: #fff; border: 0; border-radius: 6px; font-weight: 600; cursor: pointer; }
.badge { display: inline-block; padding: 4px 10px; border-radius: 999px; background: #e0f2fe; color: #075985; font-weight: 700; }
ul { padding-left: 20px; }
"""


def _render_page(title: str, body_html: str) -> bytes:
    doc = (
        "<!doctype html><html lang='cs'><head><meta charset='utf-8'>"
        f"<title>{escape(title)}</title><style>{_BASE_CSS}</style></head><body>"
        "<header class='banner' data-testid='env-banner'>"
        "TESTOVACÍ PROSTŘEDÍ · SYNTETICKÁ DATA S6 (BEZ PRODUKCE)"
        "</header>"
        f"<main>{body_html}</main></body></html>"
    )
    return doc.encode("utf-8")


class SyntheticS6Store:
    """Čistá SQLite vrstva se syntetickým seedem pro 6 procesů S6."""

    def __init__(self, sqlite_path: Path) -> None:
        self.sqlite_path = sqlite_path
        self._init_schema_and_seed()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.sqlite_path))
        conn.row_factory = sqlite3.Row
        return conn

    def _init_schema_and_seed(self) -> None:
        with self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS spisy (
                    cislo TEXT PRIMARY KEY,
                    nazev TEXT NOT NULL,
                    objekt TEXT NOT NULL,
                    draft_status TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS sub_zakazky (
                    kod TEXT PRIMARY KEY,
                    partner_email TEXT NOT NULL,
                    stav TEXT NOT NULL,
                    poznamka TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS wms_zasoby (
                    sklad TEXT NOT NULL,
                    sku TEXT NOT NULL,
                    mnozstvi INTEGER NOT NULL,
                    PRIMARY KEY (sklad, sku)
                );
                CREATE TABLE IF NOT EXISTS wms_pohyby (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    sklad TEXT NOT NULL,
                    spis TEXT NOT NULL,
                    sku TEXT NOT NULL,
                    mnozstvi INTEGER NOT NULL,
                    cil TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS denik_zaznamy (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    spis TEXT NOT NULL,
                    pocasi TEXT NOT NULL,
                    pracovnici INTEGER NOT NULL,
                    popis TEXT NOT NULL,
                    podpis_stav TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS decisions (
                    id TEXT PRIMARY KEY,
                    popis TEXT NOT NULL,
                    stav TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS isds_podani (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    prijemce TEXT NOT NULL,
                    predmet TEXT NOT NULL,
                    endpoint TEXT NOT NULL,
                    stav TEXT NOT NULL
                );
                """
            )
            conn.execute(
                "INSERT OR IGNORE INTO spisy (cislo, nazev, objekt, draft_status) VALUES (?, ?, ?, ?)",
                ("POL-2099-00001", "Syntetická zakázka rozváděče S6", "Objekt TEST-A", "NOVÝ"),
            )
            conn.execute(
                "INSERT OR IGNORE INTO sub_zakazky (kod, partner_email, stav, poznamka) VALUES (?, ?, ?, ?)",
                ("SUB-2099-00001", "partner-sub@example.test", "PŘIDĚLENO", ""),
            )
            conn.execute(
                "INSERT OR IGNORE INTO wms_zasoby (sklad, sku, mnozstvi) VALUES (?, ?, ?)",
                ("MAIN-101", "JISTIC-B16-TEST", 12),
            )
            conn.execute(
                "INSERT OR IGNORE INTO decisions (id, popis, stav) VALUES (?, ?, ?)",
                ("DEC-2099-00001", "Syntetický návrh schválení mutation_confirm (1001)", "pending"),
            )
            conn.commit()

    def get_spisy(self) -> list[dict[str, Any]]:
        with self._connect() as conn:
            return [dict(r) for r in conn.execute("SELECT * FROM spisy ORDER BY cislo").fetchall()]

    def get_spis(self, cislo: str) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM spisy WHERE cislo = ?", (cislo,)).fetchone()
            return dict(row) if row else None

    def mark_spis_draft(self, cislo: str) -> None:
        with self._connect() as conn:
            conn.execute("UPDATE spisy SET draft_status = 'DRAFT' WHERE cislo = ?", (cislo,))
            conn.commit()

    def get_sub_zakazky(self) -> list[dict[str, Any]]:
        with self._connect() as conn:
            return [dict(r) for r in conn.execute("SELECT * FROM sub_zakazky ORDER BY kod").fetchall()]

    def get_sub_zakazka(self, kod: str) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM sub_zakazky WHERE kod = ?", (kod,)).fetchone()
            return dict(row) if row else None

    def confirm_sub_zakazka(self, kod: str, poznamka: str) -> None:
        with self._connect() as conn:
            conn.execute(
                "UPDATE sub_zakazky SET stav = 'PŘEVZATO', poznamka = ? WHERE kod = ?",
                (poznamka.strip(), kod),
            )
            conn.commit()

    def get_wms_state(self, sklad: str) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        with self._connect() as conn:
            items = [
                dict(r)
                for r in conn.execute(
                    "SELECT * FROM wms_zasoby WHERE sklad = ? ORDER BY sku", (sklad,)
                ).fetchall()
            ]
            moves = [
                dict(r)
                for r in conn.execute(
                    "SELECT * FROM wms_pohyby WHERE sklad = ? ORDER BY id DESC", (sklad,)
                ).fetchall()
            ]
            return items, moves

    def issue_wms(self, sklad: str, spis: str, sku: str, mnozstvi: int, cil: str) -> None:
        if mnozstvi <= 0:
            return
        with self._connect() as conn:
            row = conn.execute(
                "SELECT mnozstvi FROM wms_zasoby WHERE sklad = ? AND sku = ?",
                (sklad, sku),
            ).fetchone()
            if row and int(row["mnozstvi"]) >= mnozstvi:
                conn.execute(
                    "UPDATE wms_zasoby SET mnozstvi = mnozstvi - ? WHERE sklad = ? AND sku = ?",
                    (mnozstvi, sklad, sku),
                )
                conn.execute(
                    "INSERT INTO wms_pohyby (sklad, spis, sku, mnozstvi, cil) VALUES (?, ?, ?, ?, ?)",
                    (sklad, spis, sku, mnozstvi, cil),
                )
                conn.commit()

    def get_denik(self, spis: str) -> list[dict[str, Any]]:
        with self._connect() as conn:
            return [
                dict(r)
                for r in conn.execute(
                    "SELECT * FROM denik_zaznamy WHERE spis = ? ORDER BY id DESC", (spis,)
                ).fetchall()
            ]

    def add_denik(self, spis: str, pocasi: str, pracovnici: int, popis: str) -> None:
        with self._connect() as conn:
            conn.execute(
                "INSERT INTO denik_zaznamy (spis, pocasi, pracovnici, popis, podpis_stav) VALUES (?, ?, ?, ?, ?)",
                (spis, pocasi.strip(), max(1, pracovnici), popis.strip(), "ČEKÁ"),
            )
            conn.commit()

    def preview_denik_signature(self, entry_id: int) -> None:
        with self._connect() as conn:
            conn.execute(
                "UPDATE denik_zaznamy SET podpis_stav = 'K PODPISU' WHERE id = ?",
                (entry_id,),
            )
            conn.commit()

    def get_decisions(self) -> list[dict[str, Any]]:
        with self._connect() as conn:
            return [dict(r) for r in conn.execute("SELECT * FROM decisions ORDER BY id").fetchall()]

    def confirm_decision(self, decision_id: str) -> None:
        with self._connect() as conn:
            conn.execute(
                "UPDATE decisions SET stav = 'SCHVÁLENO' WHERE id = ?",
                (decision_id,),
            )
            conn.commit()

    def get_isds_dispatches(self) -> list[dict[str, Any]]:
        with self._connect() as conn:
            return [dict(r) for r in conn.execute("SELECT * FROM isds_podani ORDER BY id DESC").fetchall()]

    def submit_isds(self, prijemce: str, predmet: str) -> None:
        with self._connect() as conn:
            conn.execute(
                "INSERT INTO isds_podani (prijemce, predmet, endpoint, stav) VALUES (?, ?, ?, ?)",
                (prijemce.strip(), predmet.strip(), TEST_ISDS_ENDPOINT, "PODÁNO"),
            )
            conn.commit()


def build_handler(store: SyntheticS6Store) -> type[BaseHTTPRequestHandler]:
    class S6Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

        def _send_html(self, title: str, body: str, status: int = HTTPStatus.OK) -> None:
            payload = _render_page(title, body)
            self.send_response(status)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def _send_redirect(self, location: str) -> None:
            self.send_response(HTTPStatus.SEE_OTHER)
            self.send_header("Location", location)
            self.end_headers()

        def _read_form(self) -> dict[str, str]:
            length = int(self.headers.get("Content-Length") or "0")
            raw = self.rfile.read(max(0, min(length, 65536))).decode("utf-8", errors="replace")
            parsed = parse_qs(raw, keep_blank_values=True)
            return {k: v[0] if v else "" for k, v in parsed.items()}

        def do_GET(self) -> None:  # noqa: N802
            path = urlsplit(self.path).path.rstrip("/") or "/"
            if path == "/healthz":
                payload = json.dumps({"ok": True, "env": "test-synthetic-s6"}).encode("utf-8")
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)
                return

            if path == "/spisy":
                rows = store.get_spisy()
                links = "".join(
                    f"<li><a href='/spisy/{escape(r['cislo'])}'>{escape(r['cislo'])} — {escape(r['nazev'])}</a></li>"
                    for r in rows
                )
                self._send_html("Přehled spisů", f"<h1>Přehled spisů</h1><ul>{links}</ul>")
                return

            if path.startswith("/spisy/"):
                cislo = path.split("/", 2)[2]
                spis = store.get_spis(cislo)
                if not spis:
                    self._send_html("Nenalezeno", "<h1>Spis nenalezen</h1>", HTTPStatus.NOT_FOUND)
                    return
                body = (
                    f"<h1>360° Karta spisu {escape(spis['cislo'])}</h1>"
                    f"<div class='card'><p>Objekt: {escape(spis['objekt'])}</p>"
                    f"<p>Stav konceptu: <span class='badge' data-testid='draft-status'>{escape(spis['draft_status'])}</span></p>"
                    f"<form method='post' action='/spisy/{escape(spis['cislo'])}/pracuj'>"
                    "<button type='submit'>Pracuj</button></form></div>"
                )
                self._send_html(f"Spis {spis['cislo']}", body)
                return

            if path == "/portal-spolupracovniku":
                orders = store.get_sub_zakazky()
                email = orders[0]["partner_email"] if orders else "partner-sub@example.test"
                items_html = "".join(
                    f"<li><a href='/portal-spolupracovniku/{escape(o['kod'])}'>{escape(o['kod'])}</a> ({escape(o['stav'])})</li>"
                    for o in orders
                )
                body = (
                    "<h1>Portál spolupracovníků</h1>"
                    f"<p>Přihlášený účet: <strong data-testid='sub-partner-account'>{escape(email)}</strong></p>"
                    f"<ul>{items_html}</ul>"
                )
                self._send_html("Portál spolupracovníků", body)
                return

            if path.startswith("/portal-spolupracovniku/"):
                kod = path.split("/", 2)[2]
                order = store.get_sub_zakazka(kod)
                if not order:
                    self._send_html("Nenalezeno", "<h1>Zakázka nenalezena</h1>", HTTPStatus.NOT_FOUND)
                    return
                body = (
                    "<h1>Detail zakázky SUB</h1>"
                    f"<div class='card'><p>Zakázka: <strong data-testid='sub-order-code'>{escape(order['kod'])}</strong></p>"
                    f"<p>Stav: <span class='badge' data-testid='sub-order-status'>{escape(order['stav'])}</span></p>"
                    f"<form method='post' action='/portal-spolupracovniku/{escape(order['kod'])}/prevzit'>"
                    "<label for='poznamka'>Poznámka k převzetí</label>"
                    f"<textarea id='poznamka' name='poznamka'>{escape(order['poznamka'])}</textarea>"
                    "<button type='submit'>Potvrdit převzetí</button></form></div>"
                )
                self._send_html(f"Zakázka {order['kod']}", body)
                return

            if path.startswith("/wms/"):
                sklad = path.split("/", 2)[2]
                items, moves = store.get_wms_state(sklad)
                balances = "".join(
                    f"<li>{escape(i['sku'])}: <strong data-testid='wms-balance-{escape(i['sku'])}'>{int(i['mnozstvi'])} ks</strong></li>"
                    for i in items
                )
                move_rows = "".join(
                    f"<li>{escape(m['spis'])} · {escape(m['sku'])} · {int(m['mnozstvi'])} ks → {escape(m['cil'])}</li>"
                    for m in moves
                )
                body = (
                    f"<h1>Elektro WMS — {escape(sklad)}</h1>"
                    f"<div class='card'><h2>Aktuální zůstatky</h2><ul>{balances}</ul></div>"
                    f"<div class='card'><h2>Výdej ze skladu</h2>"
                    f"<form method='post' action='/wms/{escape(sklad)}/vydej'>"
                    "<label for='spis'>Spis</label><input id='spis' name='spis' required>"
                    "<label for='sku'>Kód položky</label><input id='sku' name='sku' required>"
                    "<label for='mnozstvi'>Množství</label><input id='mnozstvi' name='mnozstvi' type='number' min='1' required>"
                    "<label for='cil'>Cílový sklad</label>"
                    "<select id='cil' name='cil'><option value='VAN-101-01'>VAN-101-01</option><option value='VAN-101-02'>VAN-101-02</option></select>"
                    "<button type='submit'>Potvrdit výdej</button></form></div>"
                    f"<div class='card'><h2>Poslední skladové pohyby</h2><ul data-testid='wms-movement-log'>{move_rows}</ul></div>"
                )
                self._send_html(f"WMS {sklad}", body)
                return

            if path.startswith("/stavebni-denik/"):
                spis = path.split("/", 2)[2]
                entries = store.get_denik(spis)
                sig_status = entries[0]["podpis_stav"] if entries else "DRAFT"
                entries_html = "".join(
                    "<div class='card' data-testid='diary-entry'>"
                    f"<p><strong>{escape(e['spis'])}</strong> · {escape(e['pocasi'])} · Pracovníci: {int(e['pracovnici'])}</p>"
                    f"<p>{escape(e['popis'])}</p>"
                    f"<form method='post' action='/stavebni-denik/{escape(spis)}/podpis/{int(e['id'])}'>"
                    "<button type='submit'>Náhled podpisu</button></form></div>"
                    for e in entries
                )
                body = (
                    "<h1>Elektronický stavební deník</h1>"
                    f"<p>Spis: <strong data-testid='diary-case-id'>{escape(spis)}</strong></p>"
                    f"<div class='card'><form method='post' action='/stavebni-denik/{escape(spis)}/ulozit'>"
                    "<label for='pocasi'>Počasí</label><input id='pocasi' name='pocasi' required>"
                    "<label for='pracovnici'>Počet pracovníků</label><input id='pracovnici' name='pracovnici' type='number' min='1' required>"
                    "<label for='popis'>Denní záznam</label><textarea id='popis' name='popis' required></textarea>"
                    "<button type='submit'>Uložit záznam</button></form></div>"
                    f"<div class='card' data-testid='diary-signature-block'>Stav podpisu: <strong>{escape(sig_status)}</strong></div>"
                    f"<section data-testid='diary-entries'>{entries_html}</section>"
                )
                self._send_html(f"Stavební deník {spis}", body)
                return

            if path == "/decisions":
                decisions = store.get_decisions()
                cards = "".join(
                    f"<div class='card' data-testid='decision-item-{escape(d['id'])}'>"
                    f"<p><strong>{escape(d['id'])}</strong> — {escape(d['popis'])}</p>"
                    f"<p>Stav: <span class='badge' data-testid='decision-status-{escape(d['id'])}'>{escape(d['stav'])}</span></p>"
                    f"<form method='post' action='/decisions/{escape(d['id'])}/confirm'>"
                    "<button type='submit'>Schválit (mutation_confirm)</button></form></div>"
                    for d in decisions
                )
                self._send_html("Decisions", f"<h1>Schvalovací fronta Decisions</h1>{cards}")
                return

            if path == "/podatelna/isds":
                dispatches = store.get_isds_dispatches()
                latest_status = dispatches[0]["stav"] if dispatches else "PŘIPRAVENO"
                log_rows = "".join(
                    f"<li>{escape(d['prijemce'])} · {escape(d['predmet'])} · {escape(d['endpoint'])} ({escape(d['stav'])})</li>"
                    for d in dispatches
                )
                body = (
                    "<h1>Podatelna ISDS</h1>"
                    f"<p>Testovací endpoint: <code data-testid='isds-endpoint'>{escape(TEST_ISDS_ENDPOINT)}</code></p>"
                    "<div class='card'><form method='post' action='/podatelna/isds/odeslat'>"
                    "<label for='prijemce'>ID datové schránky příjemce</label><input id='prijemce' name='prijemce' required>"
                    "<label for='predmet'>Předmět zprávy</label><input id='predmet' name='predmet' required>"
                    "<button type='submit'>Odeslat testovací zprávu</button></form></div>"
                    f"<div class='card'><p>Stav posledního podání: <strong data-testid='isds-dispatch-status'>{escape(latest_status)}</strong></p>"
                    f"<ul data-testid='isds-dispatch-log'>{log_rows}</ul></div>"
                )
                self._send_html("Podatelna ISDS", body)
                return

            self._send_html("Nenalezeno", "<h1>Stránka nenalezena</h1>", HTTPStatus.NOT_FOUND)

        def do_POST(self) -> None:  # noqa: N802
            path = urlsplit(self.path).path.rstrip("/") or "/"
            form = self._read_form()

            if path.startswith("/spisy/") and path.endswith("/pracuj"):
                cislo = path.split("/")[2]
                store.mark_spis_draft(cislo)
                self._send_redirect(f"/spisy/{cislo}")
                return

            if path.startswith("/portal-spolupracovniku/") and path.endswith("/prevzit"):
                kod = path.split("/")[2]
                store.confirm_sub_zakazka(kod, form.get("poznamka", ""))
                self._send_redirect(f"/portal-spolupracovniku/{kod}")
                return

            if path.startswith("/wms/") and path.endswith("/vydej"):
                sklad = path.split("/")[2]
                qty = int(form.get("mnozstvi") or "0")
                store.issue_wms(
                    sklad,
                    form.get("spis", ""),
                    form.get("sku", ""),
                    qty,
                    form.get("cil", "VAN-101-01"),
                )
                self._send_redirect(f"/wms/{sklad}")
                return

            if path.startswith("/stavebni-denik/") and path.endswith("/ulozit"):
                spis = path.split("/")[2]
                workers = int(form.get("pracovnici") or "1")
                store.add_denik(spis, form.get("pocasi", ""), workers, form.get("popis", ""))
                self._send_redirect(f"/stavebni-denik/{spis}")
                return

            if path.startswith("/stavebni-denik/") and "/podpis/" in path:
                parts = path.split("/")
                spis = parts[2]
                entry_id = int(parts[4])
                store.preview_denik_signature(entry_id)
                self._send_redirect(f"/stavebni-denik/{spis}")
                return

            if path.startswith("/decisions/") and path.endswith("/confirm"):
                decision_id = path.split("/")[2]
                store.confirm_decision(decision_id)
                self._send_redirect("/decisions")
                return

            if path == "/podatelna/isds/odeslat":
                store.submit_isds(form.get("prijemce", ""), form.get("predmet", ""))
                self._send_redirect("/podatelna/isds")
                return

            self._send_html("Nenalezeno", "<h1>Neplatná akce</h1>", HTTPStatus.NOT_FOUND)

    return S6Handler


def main() -> int:
    parser = argparse.ArgumentParser(description="Syntetický lokální Incus server pro S6 E2E testy")
    parser.add_argument("--bind", default="127.0.0.1", help="Povolen pouze loopback (127.0.0.1 / localhost / ::1)")
    parser.add_argument("--port", type=int, default=18180)
    parser.add_argument("--sqlite-path", default="", help="Volitelná cesta k dočasné SQLite databázi")
    args = parser.parse_args()

    if args.bind not in ALLOWED_BIND_HOSTS:
        raise SystemExit(f"Nepovolená bind adresa (fail-closed, pouze loopback): {args.bind}")

    if args.sqlite_path:
        sqlite_path = Path(args.sqlite_path)
        sqlite_path.parent.mkdir(parents=True, exist_ok=True)
        store = SyntheticS6Store(sqlite_path)
        server = ThreadingHTTPServer((args.bind, args.port), build_handler(store))
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            return 0
        finally:
            server.server_close()
    else:
        with tempfile.TemporaryDirectory(prefix="polarita-s6-e2e-") as tmp:
            store = SyntheticS6Store(Path(tmp) / "s6-synthetic.sqlite3")
            server = ThreadingHTTPServer((args.bind, args.port), build_handler(store))
            try:
                server.serve_forever()
            except KeyboardInterrupt:
                return 0
            finally:
                server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
