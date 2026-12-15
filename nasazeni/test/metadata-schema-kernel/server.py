"""HTTP pro vlastní entity přes privátní unixový socket."""
from http.server import BaseHTTPRequestHandler
from hashlib import sha256
from html import escape
import json
from pathlib import Path
import re
import socketserver
import sys
from uuid import UUID
from urllib.parse import parse_qs, urlsplit

from projektove_vypocty import cast_karty
import hierarchie
import kalibrace_meridel
import kniha
import ocpp_cteni
import sqlite3
import vyhledavani_kpi
import vykop_api
from model import load, unique
from spisy import casova_osa, najdi, prevzate_sanony, zaloz
from zaznamy import Problem, query, read, write


def slozka_spisu(karta, oddil):
    return Path("/opt/polarita-inzenyring-test") / oddil / str(UUID(karta["pozadavek"])) / "current"


def pas_rozvadece(karta, serial, vydani="current"):
    base = slozka_spisu(karta, "pasy").parent / serial / vydani
    # Získat jedno neměnné vydání i během souběžné aktualizace ukazatele current.
    directory = base.resolve()
    info = directory / "prehled.json"
    if info.is_file():
        data = json.loads(info.read_bytes())
        if data["case_id"] == karta["case_id"] and data["vyrobni_cislo"] == serial:
            return directory, data
    return None


def remaining_days_or_expired(row):
    """Vrátí zbývající dny platnosti osvědčení bez falsy převodu nuly na -1."""
    if not isinstance(row, dict):
        return -1
    days = row.get("zbyva_dnu")
    if days is None or isinstance(days, bool):
        return -1
    try:
        return int(days)
    except (TypeError, ValueError):
        return -1


def je_osvedceni_platne(row):
    """Jednotné vyhodnocení platnosti osvědčení včetně posledního dne (zbyva_dnu == 0)."""
    if not isinstance(row, dict):
        return False
    return (row.get("stav") == "platne") and (remaining_days_or_expired(row) >= 0)


class Handler(BaseHTTPRequestHandler):
    def reply(self, status, payload, mime="application/json", tag=None):
        if mime == "application/json":
            payload = json.dumps(payload, ensure_ascii=False).encode()
        self.send_response(status)
        self.send_header("Content-Type", mime)
        self.send_header("Content-Length", str(len(payload)))
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Cache-Control", "no-store")
        if tag:
            self.send_header("ETag", f'"{tag}"')
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, fmt, *args):
        pass  # journald přijímá provozní chyby, záznamy obsahují údaje spisu.

    def request_body(self):
        if self.headers.get_content_type() != "application/json":
            raise Problem(415, "Očekáván JSON")
        size = self.headers.get("Content-Length", "")
        if not size.isdigit() or not 0 < int(size) <= 2**20:
            raise Problem(400, "Neplatná délka požadavku")
        return json.loads(self.rfile.read(int(size)), object_pairs_hook=unique)

    def dispatch(self):
        parsed = urlsplit(self.path)
        path = parsed.path
        qs = {k: v[0] for k, v in parse_qs(parsed.query, keep_blank_values=False).items() if v}
        data = self.server.data
        route = "/api/" + data["entity"]
        static = {"/": ("index.html", "text/html; charset=utf-8"),
                  "/spisy": ("spisy.html", "text/html; charset=utf-8"),
                  "/spisy.js": ("spisy.js", "text/javascript; charset=utf-8"),
                  "/formular.js": ("formular.js", "text/javascript; charset=utf-8"),
                  "/openapi.json": ("openapi.json", "application/json; charset=utf-8")}
        if self.command == "GET" and path in static:
            filename, mime = static[path]
            self.reply(200, (self.server.directory / filename).read_bytes(), mime)
            return
        if self.command == "GET" and path == "/api/zkousky":
            rows = query(data, """SELECT coalesce(json_agg(r ORDER BY platnost_do, spis),'[]') FROM
                (SELECT protokol, spis, druh, ucastnik_kod, cislo_osvedceni, overeni_kod, kurz_kod,
                        skore_pct, provedeno, platnost_do, stav, zbyva_dnu, semafor
                 FROM polarita_test_lhutnik.prehled_zkousek) r;""")
            for item in rows:
                item["platne"] = je_osvedceni_platne(item)
            self.reply(200, {"zkousky": rows, "pocet": len(rows)})
            return
        if self.command == "GET" and path == "/zkousky":
            rows = query(data, """SELECT coalesce(json_agg(r ORDER BY platnost_do, spis),'[]') FROM
                (SELECT spis, druh, ucastnik_kod, cislo_osvedceni, overeni_kod, kurz_kod,
                        skore_pct, provedeno, platnost_do, stav, zbyva_dnu, semafor
                 FROM polarita_test_lhutnik.prehled_zkousek) r;""")
            badge_css = {
                "ok": "background:#e6f4ea;color:#137333",
                "t90": "background:#e8f0fe;color:#1967d2",
                "t30": "background:#fef7e0;color:#b06000",
                "t7": "background:#fce8e6;color:#c5221f;font-weight:700",
                "expirovano": "background:#b31412;color:#fff;font-weight:700",
            }
            badge_lbl = {
                "ok": "PLATNÉ",
                "t90": "≤ 90 dnů",
                "t30": "≤ 30 dnů",
                "t7": "≤ 7 dnů",
                "expirovano": "EXPIROVÁNO",
            }
            trs = []
            for row in rows:
                sem = str(row.get("semafor") or "ok")
                cislo = escape(str(row.get("cislo_osvedceni") or row["spis"]))
                spis_val = escape(str(row["spis"]))
                druh_val = escape(str(row.get("druh") or "elektrotechnik"))
                kod_ov = str(row.get("overeni_kod") or "")
                ov_cell = (
                    f'<a href="https://akademie.polarita.cz/overeni?code={escape(kod_ov)}" target="_blank" rel="noopener">{escape(kod_ov)}</a>'
                    if kod_ov else "—"
                )
                pd = str(row["platnost_do"])
                pd_cz = f'{pd[8:]}.{pd[5:7]}.{pd[:4]}'
                zbyva = row.get("zbyva_dnu")
                zbyva_txt = f"{zbyva} d" if zbyva is not None else "—"
                trs.append(
                    f'<tr><td><strong>{cislo}</strong></td>'
                    f'<td><a href="/spisy?spis={spis_val}">{spis_val}</a></td>'
                    f'<td>{druh_val}</td>'
                    f'<td>{escape(str(row.get("ucastnik_kod") or "—"))}</td>'
                    f'<td><time datetime="{pd}">{pd_cz}</time> ({zbyva_txt})</td>'
                    f'<td><span style="padding:2px 8px;border-radius:10px;font-size:12px;{badge_css.get(sem, "")}">{badge_lbl.get(sem, sem)}</span></td>'
                    f'<td>{ov_cell}</td></tr>'
                )
            body_html = (
                '<table style="width:100%;border-collapse:collapse;font-size:14px">'
                '<thead><tr style="text-align:left;border-bottom:2px solid #d0d7de">'
                '<th>Osvědčení</th><th>Spis</th><th>Druh</th><th>Kód účastníka</th><th>Platnost do</th><th>Stav</th><th>QR ověření</th>'
                '</tr></thead><tbody>' + "".join(trs) + '</tbody></table>'
                if trs else "<p>Dosud nebyla potvrzena žádná zkouška.</p>"
            )
            page = (
                '<!doctype html><html lang="cs"><head><meta charset="utf-8"><meta name="viewport" '
                'content="width=device-width,initial-scale=1"><title>Termíny zkoušek Elektro Akademie Polarita</title>'
                '<style>body{font-family:system-ui,sans-serif;max-width:1100px;margin:24px auto;padding:0 16px;color:#1f2328}'
                'td,th{padding:8px 10px;border-bottom:1px solid #eaeef2}a{color:#0969da;text-decoration:none}</style></head>'
                '<body><main><p><a href="./">← Lhůtník</a> · <a href="./meridla">Měřidla a kalibrace</a> · <a href="/spisy">Spisy</a></p>'
                '<h1>Termíny zkoušek a osvědčení Elektro Akademie Polarita</h1>'
                '<p style="color:#57606a">Přehled 3leté platnosti zkoušek bez osobních údajů (GDPR Clean Room). Hlídání expirací: 90 / 30 / 7 dnů předem.</p>'
                + body_html + '</main></body></html>'
            )
            self.reply(200, page.encode(), "text/html; charset=utf-8")
            return
        if self.command == "GET" and path.startswith("/api/overeni/"):
            code = path.removeprefix("/api/overeni/").strip().upper()
            if not re.fullmatch(r"POL-AK-[A-Z0-9-]{6,32}", code):
                self.reply(400, {"nalezeno": False, "platne": False, "error": "Neplatný formát ověřovacího kódu (očekáváno POL-AK-...)."})
                return
            row = query(data, """SELECT to_jsonb(r) FROM (
                SELECT cislo_osvedceni, druh, kurz_kod, provedeno, platnost_do, stav, zbyva_dnu, semafor, overeni_kod
                FROM polarita_test_lhutnik.prehled_zkousek
                WHERE overeni_kod = :'code'
                LIMIT 1
            ) r;""", code=code)
            if not row:
                self.reply(404, {"nalezeno": False, "platne": False, "overeni_kod": code, "vydavatel": "Polarita s.r.o. (IČO 14180324)"})
                return
            is_valid = je_osvedceni_platne(row)
            row["nalezeno"] = True
            row["platne"] = is_valid
            row["vydavatel"] = "Polarita s.r.o. (IČO 14180324)"
            self.reply(200, row)
            return
        if self.command == "GET" and path == "/overeni":
            code = str(qs.get("code") or "").strip().upper()
            card_html = ""
            if code:
                if not re.fullmatch(r"POL-AK-[A-Z0-9-]{6,32}", code):
                    card_html = '<div style="padding:16px;border-radius:8px;background:#fce8e6;color:#c5221f"><strong>Neplatný formát ověřovacího kódu.</strong> Zadejte kód ve tvaru <code>POL-AK-XXXX-XXXX-XXXX</code>.</div>'
                else:
                    row = query(data, """SELECT to_jsonb(r) FROM (
                        SELECT cislo_osvedceni, druh, kurz_kod, provedeno, platnost_do, stav, zbyva_dnu, overeni_kod
                        FROM polarita_test_lhutnik.prehled_zkousek
                        WHERE overeni_kod = :'code'
                        LIMIT 1
                    ) r;""", code=code)
                    if not row:
                        card_html = f'<div style="padding:16px;border-radius:8px;background:#fce8e6;color:#c5221f"><strong>Osvědčení s kódem {escape(code)} nebylo nalezeno.</strong></div>'
                    else:
                        is_valid = je_osvedceni_platne(row)
                        druh_map = {
                            "pouceni": "Osoba poučená v elektrotechnice",
                            "elektrotechnik": "Elektrotechnik (E2A)",
                            "vedouci": "Vedoucí elektrotechnik (E2A)",
                        }
                        bg, fg, title = ("#e6f4ea", "#137333", "PLATNÉ OSVĚDČENÍ") if is_valid else ("#fce8e6", "#c5221f", "NEPLATNÉ / EXPIROVANÉ OSVĚDČENÍ")
                        pd = str(row["platnost_do"])
                        pr = str(row["provedeno"])
                        card_html = (
                            f'<div style="padding:20px;border-radius:10px;background:{bg};color:{fg};border:1px solid {fg}">'
                            f'<h2 style="margin:0 0 10px">{title}</h2>'
                            f'<p style="margin:4px 0"><strong>Evidenční číslo:</strong> {escape(str(row.get("cislo_osvedceni") or "—"))}</p>'
                            f'<p style="margin:4px 0"><strong>Kvalifikace:</strong> {escape(druh_map.get(str(row.get("druh")), str(row.get("druh"))))}</p>'
                            f'<p style="margin:4px 0"><strong>Datum zkoušky:</strong> {pr[8:]}.{pr[5:7]}.{pr[:4]}</p>'
                            f'<p style="margin:4px 0"><strong>Platnost do:</strong> {pd[8:]}.{pd[5:7]}.{pd[:4]}</p>'
                            f'<p style="margin:4px 0"><strong>Vydavatel:</strong> Polarita s.r.o. (IČO 14180324)</p>'
                            f'<p style="margin:8px 0 0;font-size:12px;opacity:.85">Veřejné ověření dle zásad GDPR neuvádí osobní údaje držitele.</p>'
                            f'</div>'
                        )
            page = (
                '<!doctype html><html lang="cs"><head><meta charset="utf-8"><meta name="viewport" '
                'content="width=device-width,initial-scale=1"><title>Ověření osvědčení | Elektro Akademie Polarita</title>'
                '<style>body{font-family:system-ui,sans-serif;max-width:680px;margin:32px auto;padding:0 16px;color:#1f2328}'
                'input{padding:10px 12px;font-size:16px;width:70%;border:1px solid #d0d7de;border-radius:6px}'
                'button{padding:10px 18px;font-size:16px;background:#0969da;color:#fff;border:0;border-radius:6px;cursor:pointer}</style></head>'
                '<body><main><h1>Ověření platnosti osvědčení</h1>'
                '<p>Elektro Akademie Polarita · <strong>Polarita s.r.o.</strong> (IČO 14180324)</p>'
                '<form method="get" action="/overeni" style="margin:20px 0;display:flex;gap:8px">'
                f'<input name="code" value="{escape(code)}" placeholder="POL-AK-XXXX-XXXX-XXXX" required>'
                '<button type="submit">Ověřit</button></form>'
                + card_html +
                '<p style="margin-top:24px"><a href="https://akademie.polarita.cz/">← Zpět na Elektro Akademii Polarita</a></p>'
                '</main></body></html>'
            )
            self.reply(200, page.encode(), "text/html; charset=utf-8")
            return
        if self.command == "GET" and path == "/meridla":
            self.reply(200, kalibrace_meridel.render_meridla_html(data).encode(), "text/html; charset=utf-8")
            return
        if self.command == "GET" and path == "/api/meridla":
            self.reply(200, kalibrace_meridel.seznam_meridel(data, qs.get("semafor", "")))
            return
        if self.command == "POST" and path == "/api/meridla":
            self.reply(201, kalibrace_meridel.uloz_meridlo(data, self.request_body()))
            return
        if self.command == "GET" and path == "/api/meridla/rezervace":
            self.reply(200, kalibrace_meridel.seznam_rezervaci(data, qs.get("spis", "")))
            return
        if self.command == "POST" and path == "/api/meridla/rezervace":
            self.reply(201, kalibrace_meridel.rezervuj_meridlo(data, self.request_body()))
            return
        if self.command == "POST" and path.startswith("/api/meridla/"):
            match = re.fullmatch(r"/api/meridla/([^/]+)/kalibracni-list", path)
            if match:
                self.reply(200, kalibrace_meridel.pripoj_kalibracni_list(data, match.group(1), self.request_body()))
                return
            raise Problem(404, "Neznámá cesta měřidel.")
        if self.command == "GET" and path == "/api/hledat":
            is_exec = str(qs.get("exec", "")).lower() in ("1", "true", "yes")
            lim = int(qs["limit"]) if qs.get("limit", "").isdigit() else 20
            self.reply(200, vyhledavani_kpi.hledat(
                data, qs.get("q", ""), offices_raw=qs.get("offices", ""), is_exec=is_exec, limit=lim
            ))
            return
        if self.command == "POST" and path == "/api/hledat/obnovit":
            self.reply(200, vyhledavani_kpi.obnovit_index(data))
            return
        if self.command == "POST" and path == "/api/hledat/vault":
            self.reply(200, vyhledavani_kpi.synchronizovat_vault(data, self.request_body()))
            return
        if self.command == "GET" and path == "/api/kpi":
            is_exec = str(qs.get("exec", "")).lower() in ("1", "true", "yes")
            self.reply(200, vyhledavani_kpi.obchodni_kpi(
                data, offices_raw=qs.get("offices", ""), is_exec=is_exec
            ))
            return
        if self.command == "POST" and path == "/api/kpi/mrr":
            self.reply(201, vyhledavani_kpi.vytvor_pausal_mrr(data, self.request_body()))
            return
        if self.command == "POST" and path == "/api/kpi/faktury":
            self.reply(201, vyhledavani_kpi.vytvor_fakturu(data, self.request_body()))
            return
        if self.command == "GET" and path == "/api/klienti":
            self.reply(200, hierarchie.seznam_klientu(data))
            return
        if self.command == "POST" and path == "/api/klienti":
            self.reply(201, hierarchie.vytvor_klienta(data, self.request_body()))
            return
        if self.command == "GET" and path.startswith("/api/klienti/"):
            self.reply(200, hierarchie.detail_klienta(data, path.removeprefix("/api/klienti/")))
            return
        if self.command == "POST" and path == "/api/objekty":
            self.reply(201, hierarchie.vytvor_objekt(data, self.request_body()))
            return
        if self.command == "POST" and path == "/api/zarizeni":
            self.reply(201, hierarchie.vytvor_zarizeni(data, self.request_body()))
            return
        if self.command == "GET" and path == "/api/spisy":
            self.reply(200, hierarchie.prehled_spisu(data, qs))
            return
        if self.command == "POST" and path == "/api/spisy/prehled":
            self.reply(200, hierarchie.prehled_spisu(data, self.request_body()))
            return
        if self.command == "POST" and path == "/api/spisy":
            self.reply(200, zaloz(data, self.request_body()))
            return
        if self.command == "GET" and path.startswith("/api/ocpp/"):
            case = najdi(data, path.removeprefix("/api/ocpp/"))["case_id"]
            try:
                states = ocpp_cteni.stav(case)
            except sqlite3.Error:
                raise Problem(503, "Příjem telemetrie je dočasně nedostupný.")
            self.reply(200, states)
            return
        if self.command == "GET" and path.startswith("/api/pasy/"):
            match = re.fullmatch(r"/api/pasy/([^/]+)/(RZ-[0-9]{4}-[0-9]{5})/(?:([0-9a-f]{64})/)?vyrobni-pas\.pdf", path)
            if not match:
                raise Problem(404, "Neznámý výrobní pas.")
            kod, serial, vydani = match.groups()
            karta = najdi(data, kod)
            cisla = query(data, """SELECT to_json(count(*)) FROM polarita_test_spisy.vyrobni_cisla
                          WHERE case_id=:'kod' AND vyrobni_cislo=:'serial';""", kod=karta["case_id"], serial=serial)
            pas = pas_rozvadece(karta, serial, vydani or "current") if cisla == 1 else None
            if not pas:
                raise Problem(404, "Ve spisu chybí vydání pasu pro tento kus.")
            directory, info = pas
            raw = (directory / "vyrobni-pas.pdf").read_bytes()
            if vydani and sha256((directory / "SHA256SUMS").read_bytes()).hexdigest() != vydani:
                raise Problem(409, "Manifest neodpovídá požadovanému vydání.")
            if sha256(raw).hexdigest() != info["pdf_sha256"]:
                raise Problem(409, "Obsah vydaného PDF se změnil.")
            self.reply(200, raw, "application/pdf")
            return
        if self.command == "GET" and path.startswith("/api/finance/"):
            match = re.fullmatch(r"/api/finance/(POL-[0-9]{4}-[0-9]{5})/((?:FAK|ORG-UOL)-[0-9]{4}-[0-9]{5})\.(isdoc|xml|pdf|ubl\.xml)", path)
            if not match:
                raise Problem(404, "Neznámý účetní soubor.")
            kod, cislo, druh = match.groups()
            if druh not in (("isdoc", "pdf", "ubl.xml") if cislo.startswith("FAK-") else ("xml",)):
                raise Problem(404, "Neznámý formát dokladu.")
            pohled = {"pdf":"tisk_spisu", "ubl.xml":"peppol_spisu"}.get(druh, "soubory_spisu")
            soubor = query(data, f"""SELECT json_build_object('obsah',encode(obsah,'hex'),'sha256',sha256)
                        FROM polarita_registr_test.{pohled} WHERE case_id=:'kod' AND cislo=:'cislo';""",
                        kod=kod,cislo=cislo)
            if soubor is None:
                raise Problem(404, "Ve spisu chybí tento účetní soubor.")
            raw = bytes.fromhex(soubor["obsah"])
            if sha256(raw).hexdigest() != soubor["sha256"]:
                raise Problem(409, "Nesouhlasí otisk účetního exportu.")
            self.reply(200, raw, "application/pdf" if druh == "pdf" else "application/xml")
            return
        if self.command == "GET" and path.startswith("/api/revize/"):
            parts = path.removeprefix("/api/revize/").split("/")
            if len(parts) == 2 and parts[1] == "hlavicka-meridel":
                self.reply(200, kalibrace_meridel.hlavicka_revize(data, parts[0]))
                return
            if len(parts) != 2 or parts[1] != "navrh.pdf":
                raise Problem(404, "Neznámý revizní doklad.")
            file = slozka_spisu(najdi(data, parts[0]), "revize") / "navrh.pdf"
            if not file.is_file():
                raise Problem(404, "Spis nemá návrh revizní zprávy.")
            self.reply(200, file.read_bytes(), "application/pdf")
            return
        if self.command == "POST" and path.startswith("/api/revize/"):
            parts = path.removeprefix("/api/revize/").split("/")
            if len(parts) == 2 and parts[1] == "meridla":
                self.reply(
                    201,
                    kalibrace_meridel.rezervuj_meridlo(
                        data,
                        self.request_body(),
                        vynuceny_ucel="revizni_zprava",
                        vynuceny_spis=parts[0],
                    ),
                )
                return
            raise Problem(404, "Neznámá cesta revize.")
        if self.command == "GET" and path.startswith("/api/rozpocty/"):
            parts = path.removeprefix("/api/rozpocty/").split("/")
            formats = {"nabidka.xc4": "application/octet-stream",
                       "nabidka.xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"}
            if len(parts) != 2 or parts[1] not in formats:
                raise Problem(404, "Neznámý formát nabídky.")
            karta = najdi(data, parts[0])
            file = slozka_spisu(karta, "rozpocty") / parts[1]
            if not file.is_file():
                raise Problem(404, "Spis nemá tuto nabídku.")
            self.reply(200, file.read_bytes(), formats[parts[1]])
            return
        if path.startswith("/api/vykopy/") and self.command in ("GET", "POST"):
            post = self.command == "POST"
            self.reply(200, vykop_api.kontrola(data, path.removeprefix("/api/vykopy/"),
                                               self.request_body() if post else None, uvolnit=post))
            return
        if path.startswith("/api/kniha/") and self.command in ("GET", "POST"):
            parts = path.removeprefix("/api/kniha/").split("/")
            if self.command == "GET" and len(parts) == 2 and parts[1] == "historie":
                self.reply(200, kniha.historie(data, parts[0]))
                return
            if len(parts) != 1:
                raise Problem(404, "Neznámá cesta knihy objektu.")
            rows = kniha.prehled(data, parts[0]) if self.command == "GET" else kniha.zaznam(data, parts[0], self.request_body())
            self.reply(200, rows)
            return
        if path.startswith("/api/sanony/"):
            parts = path.removeprefix("/api/sanony/").split("/")
            if self.command == "GET" and len(parts) == 1:
                self.reply(200, prevzate_sanony(data, parts[0]))
                return
            if self.command in ("POST", "PUT") and len(parts) == 3 and parts[2] == "druh":
                self.reply(200, kniha.potvrdit_druh(data, parts[0], parts[1], self.request_body()))
                return
            raise Problem(404, "Neznámá cesta šanonů.")
        if self.command == "PUT" and path.startswith("/api/spisy/"):
            parts = path.removeprefix("/api/spisy/").split("/")
            if len(parts) == 2 and parts[1] == "vazba":
                self.reply(200, hierarchie.uloz_vazbu(data, parts[0], self.request_body()))
                return
            raise Problem(404, "Neznámá cesta spisu.")
        if self.command == "POST" and path.startswith("/api/spisy/"):
            parts = path.removeprefix("/api/spisy/").split("/")
            if len(parts) == 2 and parts[1] == "stream":
                self.reply(201, hierarchie.pridej_do_streamu(data, parts[0], self.request_body()))
                return
            raise Problem(404, "Neznámá cesta spisu.")
        if self.command == "GET" and path.startswith("/api/spisy/"):
            parts = path.removeprefix("/api/spisy/").split("/")
            if len(parts) in (2, 3) and parts[1] == "osa":
                self.reply(200, casova_osa(data, parts[0], parts[2] if len(parts) == 3 else None))
            elif len(parts) == 2 and parts[1] == "stream":
                self.reply(200, hierarchie.stream_spisu(data, parts[0], qs.get("zdroj", "")))
            else:
                karta = najdi(data, parts[0] if len(parts) == 1 else "")
                vazba = hierarchie.vazba_spisu(data, karta["case_id"])
                if vazba:
                    karta["hierarchie"] = vazba
                if (slozka_spisu(karta, "rozpocty") / "SHA256SUMS").is_file():
                    karta["ma_rozpocet"] = True
                rozvadece = query(data, """SELECT coalesce(json_agg(r ORDER BY vyrobni_cislo),'[]') FROM
                    (SELECT oznaceni,vyrobni_cislo FROM polarita_test_spisy.vyrobni_cisla
                     WHERE case_id=:'kod') r;""", kod=karta["case_id"])
                if rozvadece:
                    for panel in rozvadece:
                        pas = pas_rozvadece(karta, panel["vyrobni_cislo"])
                        if pas:
                            panel["pas"] = pas[1]
                    karta["rozvadece"] = rozvadece
                prehled = slozka_spisu(karta, "revize") / "prehled.json"
                if prehled.is_file():
                    karta["revizni_navrh"] = json.loads(prehled.read_bytes())
                doklady = query(data, """SELECT coalesce(json_agg(r ORDER BY cislo),'[]') FROM
                    (SELECT d.cislo,d.druh,d.podklad_sha256,s.sha256 AS export_sha256,t.sha256 AS pdf_sha256,p.sha256 AS peppol_sha256
                     FROM polarita_registr_test.prehled_dokladu d LEFT JOIN polarita_registr_test.soubory_spisu s
                     USING(case_id,cislo) LEFT JOIN polarita_registr_test.tisk_spisu t USING(case_id,cislo)
                     LEFT JOIN polarita_registr_test.peppol_spisu p USING(case_id,cislo) WHERE d.case_id=:'kod') r;""", kod=karta["case_id"])
                if doklady:
                    karta["doklady_registru"] = doklady
                karta.update(cast_karty(karta["pozadavek"]))
                self.reply(200, karta)
            return
        if self.command == "POST" and path == route:
            row = write(data, self.request_body())
            self.reply(201, row, tag=row["version"])
            return
        if not path.startswith(route + "/"):
            raise Problem(404, "Neznámá cesta")
        key = path[len(route) + 1:]
        if self.command == "GET":
            row = read(data, key)
        elif self.command == "PUT":
            body = self.request_body()
            header = self.headers.get("If-Match")
            if header is None:
                raise Problem(428, "Pro změnu je nutná verze záznamu")
            if not re.fullmatch(r'"[1-9][0-9]{0,18}"', header) or int(header[1:-1]) >= 2**63:
                raise Problem(412, "Očekáván ETag načteného záznamu")
            row = write(data, body, key, int(header[1:-1]))
        else:
            raise Problem(405, "Nepodporovaná metoda")
        self.reply(200, row, tag=row["version"])

    def handle_request(self):
        try:
            self.dispatch()
        except Problem as error:
            payload = {"error": str(error), **(error.details or {})}
            self.reply(error.status, payload)
        except (ValueError, UnicodeError, RecursionError):
            self.reply(400, {"error": "Neplatný obsah požadavku"})
        except (OSError, RuntimeError, TimeoutError) as error:
            print(type(error).__name__, file=sys.stderr, flush=True)
            self.reply(503, {"error": "Databáze není dostupná"})

    do_GET = do_PUT = do_POST = handle_request


class Server(socketserver.ThreadingUnixStreamServer):
    daemon_threads = True

    def get_request(self):
        conn, address = super().get_request()
        conn.settimeout(20)
        return conn, address


if __name__ == "__main__":
    directory, socket = map(Path, sys.argv[1:])
    data = load(directory / "entity.json")
    if socket.is_socket():
        socket.unlink()
    with Server(str(socket), Handler) as server:
        server.directory = directory
        server.data = data
        try:
            vyhledavani_kpi.hledat(data, "POL", is_exec=True, limit=1)
        except Exception:
            pass
        server.serve_forever()
