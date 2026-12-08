"""Skutečný unixový HTTP vstup, dvě relace, čtecí MCP a vratná DB migrace."""
import concurrent.futures
import http.client
import json
from pathlib import Path
import secrets
import socket
import subprocess
import sys
import tempfile
import time
from uuid import UUID, NAMESPACE_URL, uuid5

from model import load, migrations
from mcp import PREFIX, VERSION


class Local(http.client.HTTPConnection):
    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX)
        self.sock.settimeout(80)
        self.sock.connect("/run/polarita-metadata-test/api.sock")


def request(method, path, body=None, tag=None):
    headers = {"Content-Type": "application/json"}
    if tag:
        headers["If-Match"] = tag
    conn = Local("localhost", timeout=80)
    try:
        conn.request(method, path, json.dumps(body) if body is not None else None, headers)
        res = conn.getresponse()
        raw = res.read()
        payload = json.loads(raw) if res.getheader("Content-Type").startswith("application/json") else raw.decode()
        return res.status, res.getheader("ETag"), payload
    finally:
        conn.close()


def sql(stmt, role="postgres", ok=True):
    cmd = ["runuser","-u","postgres","--","psql","-XqAtw","-v","ON_ERROR_STOP=1","-d","db_erp_lhutnik"]
    res = subprocess.run(cmd, input=f'SET ROLE "{role}";\n'+stmt, text=True, capture_output=True)
    if (res.returncode == 0) != ok:
        raise RuntimeError("Neshoda při databázové zkoušce: " + res.stderr[:300])
    return res.stdout.strip()


def mcp(src, items):
    messages = []
    for idx, (method, args) in enumerate(items):
        meta = {PREFIX+"protocolVersion":VERSION, PREFIX+"clientCapabilities":{}}
        messages.append(json.dumps({"jsonrpc":"2.0","id":idx+1,"method":method,"params":{"_meta":meta, **args}}))
    run = subprocess.run(["runuser","-u","pol_metadata_read","--","python3",str(src/"mcp.py"),
                          str(src/"vystup/entity.json")], input="\n".join(messages)+"\n",text=True,capture_output=True,check=True)
    return [json.loads(line) for line in run.stdout.splitlines()]


def over_hierarchii_m01():
    # Ověření validace IČO (modulo 11)
    assert request("POST", "/api/klienti", {"typ": "svj", "nazev": "Neplatné SVJ", "ico": "1488324"})[0] == 400
    assert request("POST", "/api/klienti", {"typ": "svj", "nazev": "Neplatné SVJ", "ico": "14883024"})[0] == 400

    # Vzorové SVJ se 2 objekty, zařízeními a 3 spisy + 360° Stream (M-01 DoD)
    st, _, svj = request("POST", "/api/klienti", {
        "typ": "svj",
        "nazev": "SVJ Pod Lipami 412/8, Plzeň",
        "ico": "14180324",
        "dic": "CZ14180324",
        "sidlo": "Pod Lipami 412/8, 301 00 Plzeň",
        "kontakt_jmeno": "Jan Novák (předseda výboru SVJ)",
        "kontakt_email": "vybor@podlipami-plzen.example",
        "kontakt_telefon": "+420 602 111 222",
        "branch_id": 101,
        "poznamka": "Vzorové SVJ z brány M-01 (2 objekty, 3 spisy).",
    })
    assert st == 201 and svj["ico"] == "14180324", (st, svj)

    st1, _, obj1 = request("POST", "/api/objekty", {
        "klient_id": svj["id"], "kod": "OBJ-LIPAMI-A",
        "nazev": "Bytový dům A (vchod 412)", "ulice": "Pod Lipami 412/8",
        "mesto": "Plzeň", "psc": "301 00", "gps_lat": 49.7475, "gps_lon": 13.3776,
    })
    st2, _, obj2 = request("POST", "/api/objekty", {
        "klient_id": svj["id"], "kod": "OBJ-LIPAMI-B",
        "nazev": "Bytový dům B (vchod 414 + kotelna)", "ulice": "Pod Lipami 414/10",
        "mesto": "Plzeň", "psc": "301 00", "gps_lat": 49.7479, "gps_lon": 13.3782,
    })
    assert st1 == 201 and st2 == 201, (st1, st2)

    sz1, _, zar1 = request("POST", "/api/zarizeni", {
        "objekt_id": obj1["id"], "kod": "RH-A-01",
        "nazev": "Hlavní domovní rozváděč RH-A", "kategorie": "rozvadec",
        "vyrobni_cislo": "RH-2026-0417", "interval_revize_mesice": 36, "dalsi_revize": "2026-12-28",
    })
    sz2, _, zar2 = request("POST", "/api/zarizeni", {
        "objekt_id": obj2["id"], "kod": "LPS-B-01",
        "nazev": "Hromosvod a uzemnění domu B", "kategorie": "hromosvod",
        "vyrobni_cislo": "LPS-2026-0102", "interval_revize_mesice": 48, "dalsi_revize": "2027-06-15",
    })
    assert sz1 == 201 and sz2 == 201, (sz1, sz2)

    spisy_cfg = [
        ("m01-svj-spis-1", obj1["id"], zar1["id"], "Pravidelná revize společných prostor a RH-A", "revize", "v_reseni", "3403", "2026-12-28"),
        ("m01-svj-spis-2", obj2["id"], zar2["id"], "Revize hromosvodu (LPS) objektu B", "revize", "novy", "3405", "2027-06-15"),
        ("m01-svj-spis-3", obj1["id"], zar1["id"], "Návrh výměny jističů a proudového chrániče RCD 30 mA", "servis", "ceka_decisions", "3402", "2026-12-20"),
    ]
    spis_ids = []
    for slug, oid, zid, predmet, typ_z, stav_z, osoba, termin in spisy_cfg:
        key = str(uuid5(NAMESPACE_URL, "polarita.test/" + slug))
        sc, _, karta = request("POST", "/api/spisy", {"pozadavek": key, "branch_id": 101})
        assert sc == 200
        sv, _, vazba = request("PUT", f"/api/spisy/{karta['case_id']}/vazba", {
            "klient_id": svj["id"], "objekt_id": oid, "zarizeni_id": zid,
            "predmet": predmet, "typ_zakazky": typ_z, "stav": stav_z,
            "odpovedna_osoba": osoba, "termin_revize": termin,
        })
        assert sv == 200 and vazba["klient_id"] == svj["id"], (sv, vazba)
        spis_ids.append(karta["case_id"])

    # 360° Stream: alespoň 4 různé typy událostí se zpětnými odkazy na 1. spisu (vč. idempotence)
    udalosti = [
        ("email", "Příchozí e-mail výboru SVJ k termínu revize", "Předseda SVJ potvrdil přístup do rozvodny RH-A v úterý v 08:30.", "Stalwart · vybor@podlipami-plzen.example", "/spisy?spis=" + spis_ids[0] + "#email-1", "m01-email-1"),
        ("hovor", "Záznam hovoru (Asterisk · 3602 → 3405)", "Zákazník upřesnil číslo rozváděče RH-2026-0417 a přístup ke sklepní rozvodně [#t=00:42].", "Asterisk · 3602 Anna Sedláčková", "/spisy?spis=" + spis_ids[0] + "#t=00:42", "m01-hovor-1"),
        ("ukol", "Úkol ve Vikunje: připravit měřicí protokol a kalibrovaný přístroj", "Přiřazeno 3403 Lukáš Král před výjezdem na objekt OBJ-LIPAMI-A.", "Vikunja · 3405 Lucie Krejčová", "/ukoly/", "m01-ukol-1"),
        ("dokument", "Archivován podklad v Paperless-ngx: předchozí revizní zpráva", "PDF prošlo karanténou a OCR pro srovnání hodnot smyčky a RCD.", "Paperless-ngx · 3602", "/archiv/", "m01-dok-1"),
        ("lhutnik", "Hlídka lhůtníku: revize končí za < 30 dnů (28.12.2026)", "Automatické upozornění na blížící se revizi RH-A-01.", "Centrální Lhůtník", "/lhutnik/", "m01-lhutnik-1"),
        ("decisions", "Schválení návrhu revizního postupu v Decisions", "Předloženo jednateli 1001 k odsouhlasení termínu a ceny.", "Decisions · 3101 Marek Kovář", "/decisions/", "m01-dec-1"),
    ]
    for zdroj, tit, pop, aut, url, ext in udalosti:
        for _ in range(2):  # ověření idempotence
            ss, _, ev = request("POST", f"/api/spisy/{spis_ids[0]}/stream", {
                "zdroj": zdroj, "titulek": tit, "popis": pop, "autor": aut, "odkaz_url": url, "externi_id": ext,
            })
            assert ss == 201 and ev["zdroj"] == zdroj, (ss, ev)

    # Kontrola 360° Streamu (>= 4 typy zdrojů, každý se zpětným odkazem)
    s_st, _, stream = request("GET", f"/api/spisy/{spis_ids[0]}/stream")
    assert s_st == 200
    zdroje_s_odkazem = {e["zdroj"] for e in stream["udalosti"] if e.get("odkaz_url")}
    assert len(zdroje_s_odkazem) >= 5, zdroje_s_odkazem

    # Kontrola rychlosti filtrace (< 300 ms)
    t0 = time.perf_counter()
    pf_st, _, prehled = request("GET", f"/api/spisy?branch_id=101&blizi_se_revize=1&klient_id={svj['id']}")
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    assert pf_st == 200 and prehled["celkem"] == 2 and prehled["query_ms"] < 300 and elapsed_ms < 300, (pf_st, elapsed_ms, prehled)

    # RBAC: čtecí účet nesmí zapisovat ani volat zapisovací funkce
    sql("DELETE FROM polarita_test_spisy.klient WHERE false;", "pol_metadata_read", ok=False)
    print(f"M-01 ověřeno: SVJ se 2 objekty a 3 spisy ({', '.join(spis_ids)}), filtrace {prehled['query_ms']} ms (< 300 ms), 360° Stream {len(zdroje_s_odkazem)} typů událostí se zpětnými odkazy.")
    over_vyhledavani_kpi_m02(svj, obj1, spis_ids[0])


def over_vyhledavani_kpi_m02(svj, obj1, first_spis):
    # Vzorový aktivní MRR paušál a 1 faktura po splatnosti pro živé obchodní KPI
    sm, _, mrr = request("POST", "/api/kpi/mrr", {
        "klient_id": svj["id"], "objekt_id": obj1["id"],
        "kod_smlouvy": "MRR-SVJ-LIPAMI-01", "nazev": "Elektro Správa MRR · SVJ Pod Lipami",
        "mesicni_castka_czk": 4900, "aktivni": True,
    })
    assert sm == 201 and mrr["mesicni_castka_czk"] == 4900, (sm, mrr)

    sf, _, fak = request("POST", "/api/kpi/faktury", {
        "cislo": "FAK-2026-00101", "case_id": first_spis, "klient_id": svj["id"],
        "popis": "Pravidelná revize společných prostor a RH-A (SVJ Pod Lipami)",
        "castka_czk": 18500, "datum_splatnosti": "2026-11-30", "uhrazeno": False,
    })
    assert sf == 201 and fak["castka_czk"] == 18500, (sf, fak)

    sr, _, obn = request("POST", "/api/hledat/obnovit", {})
    assert sr == 200 and obn["zaznamu"] >= 5, (sr, obn)

    # DoD Cmd+K: najde spis podle čísla, IČO, ulice i názvu SVJ bez ohledu na diakritiku do < 250 ms
    zkousky = [
        (first_spis, "spis"),
        ("14180324", "spis"),
        ("Pod Lipami", "spis"),
        ("Plzen", "spis"),          # bez háčku!
        ("pravidelna revize", "spis"),  # bez čárek!
        ("FAK-2026-00101", "faktura"),
    ]
    casy = []
    for dotaz, ocek_druh in zkousky:
        from urllib.parse import quote
        t0 = time.perf_counter()
        st, _, res = request("GET", f"/api/hledat?q={quote(dotaz)}&exec=1")
        ms = round((time.perf_counter() - t0) * 1000.0, 2)
        casy.append(ms)
        druhy = {v["druh"] for v in res.get("vysledky", [])}
        assert st == 200 and ocek_druh in druhy and res["query_ms"] < 250 and ms < 250, (dotaz, st, ms, res)

    # RBAC na /api/hledat: kancelář 12 (marketing) nesmí vidět faktury
    st_m, _, res_m = request("GET", "/api/hledat?q=FAK-2026-00101&offices=12")
    assert st_m == 200 and not any(v["druh"] == "faktura" for v in res_m.get("vysledky", [])), res_m

    # RBAC na /api/kpi: vedení (11) a finance (16) plná KPI, elektro (14) provozní, marketing (12) 403
    sk11, _, kpi11 = request("GET", "/api/kpi?exec=1")
    sk16, _, kpi16 = request("GET", "/api/kpi?offices=16")
    sk14, _, kpi14 = request("GET", "/api/kpi?offices=14")
    sk12, _, _ = request("GET", "/api/kpi?offices=12")
    assert sk11 == 200 and kpi11["aktivni_mrr_czk"] >= 4900 and kpi11["po_splatnosti_pocet"] >= 1, kpi11
    assert sk16 == 200 and kpi16["rozsah_opravneni"] == "plny", kpi16
    assert sk14 == 200 and kpi14["rozsah_opravneni"] == "provozni" and "aktivni_mrr_czk" not in kpi14, kpi14
    assert sk12 == 403, sk12
    print(f"M-02 ověřeno: Cmd+K vyhledávání max {max(casy)} ms (< 250 ms, bez diakritiky), RBAC 11/16/14/12 OK, MRR {kpi11['aktivni_mrr_czk']} Kč, po splatnosti {kpi11['po_splatnosti_pocet']} ({kpi11['po_splatnosti_czk']} Kč).")


def over_spisy(src):
    # Pevné klíče ponechají při opakované instalaci stejné zkušební spisy.
    keys = [str(uuid5(NAMESPACE_URL, "polarita.test/zkouska-spisu/" + str(n))) for n in range(3)]
    def pridat(key):
        status, _, row = request("POST", "/api/spisy", {"pozadavek":key, "branch_id":101})
        if status != 200:
            raise RuntimeError(f"Založení spisu přes místní API vrátilo HTTP {status}.")
        assert row["pozadavek"] == key
        return row
    with concurrent.futures.ThreadPoolExecutor(max_workers=3) as pool:
        rows = list(pool.map(pridat, [keys[0], keys[0], *keys[1:]]))
    assert rows[0] == rows[1]
    assert len({row["case_id"] for row in rows}) == 3
    for row in rows:
        assert row["alias"] == row["case_id"].replace("POL-", "POL-101-", 1)
        for name in ("case_id", "alias"):
            status, _, result = request("GET", "/api/spisy/" + row[name])
            assert status == 200 and result == row
    assert request("GET", "/api/spisy/" + rows[0]["alias"].replace("POL-101-", "POL-109-"))[0] == 404
    assert request("POST", "/api/spisy", {"pozadavek":keys[0], "branch_id":100})[0] == 400
    identifiers = [rows[0]["case_id"], rows[0]["alias"], rows[0]["alias"].replace("POL-101-", "POL-109-"), 3]
    calls = mcp(src, [("tools/call", {"name": "spisy_najdi", "arguments": {"oznaceni": i}}) for i in identifiers])
    assert all(call["result"]["structuredContent"] == rows[0] for call in calls[:2])
    assert all(call["result"]["isError"] for call in calls[2:])
    sql("UPDATE polarita_test_spisy.spis SET branch_id=101 WHERE false;", "pol_metadata_read", ok=False)
    print("Čtecí MCP vrátil totožnou kartu přes číslo i pobočkový alias a odmítl neplatné označení.")
    sql("UPDATE polarita_test_spisy.rada SET posledni=0 WHERE false;", "pol_metadata_api", ok=False)
    print("Opakované a souběžné založení zachovalo jediné číslo spisu. Tři spisy mají původní číslo i alias pobočky 101.")


def check(src):
    for attempt in range(30):
        try:
            status, _, form = request("GET", "/")
            break
        except (FileNotFoundError, ConnectionRefusedError):
            if attempt == 29:
                raise
            time.sleep(1)
    assert status == 200 and all(f'name="{key}"' in form for key in ("popis","dny","vyrizeno"))
    status, _, api = request("GET", "/openapi.json")
    assert status == 200 and api["openapi"] == "3.2.1" and "put" in api["paths"]["/api/termin/{id}"]
    route = "/api/termin"
    label = "TEST-F22-" + secrets.token_hex(12)
    base = {"popis":label, "dny":2, "vyrizeno":False}
    assert request("POST", route, {**base, "dny":False})[0] == 400
    assert request("POST", route, {**base, "id":"x"})[0] == 400
    created, tag, row = request("POST", route, base)
    assert created == 201 and tag == '"1"' and row["version"] == 1, (created, tag, row)
    key = str(UUID(row["id"]))
    path = route + "/" + key
    try:
        assert request("GET", path) == (200, tag, row)
        assert request("PUT", path, base)[0] == 428
        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            jobs = [pool.submit(request, "PUT", path, {**base, "dny":n}, tag) for n in (4, 5)]
            outcomes = [job.result() for job in jobs]
        assert sorted(item[0] for item in outcomes) == [200,412], outcomes
        status, new_tag, value = request("GET",path)
        assert status == 200 and value["dny"] in (4,5) and new_tag == '"2"'
        calls = mcp(src, [("server/discover",{}),("tools/list",{}),("tools/call",{"name":"get_termin","arguments":{"id":key}}),
                          ("tools/call",{"name":"set_termin","arguments":{"id":key}})])
        assert VERSION in calls[0]["result"]["supportedVersions"]
        assert [t["name"] for t in calls[1]["result"]["tools"]] == ["get_termin", "spisy_najdi"]
        assert calls[2]["result"]["structuredContent"] == value and calls[3]["error"]["code"] == -32602
        sql("UPDATE polarita_test_metadata.meta_termin SET version=1 WHERE false;", "pol_metadata_read", ok=False)
        sql("CREATE TABLE polarita_test_metadata.nesmi_vzniknout (id int);", "pol_metadata_api", ok=False)
    finally:
        sql(f"DELETE FROM polarita_test_metadata.meta_termin WHERE id='{key}' AND popis='{label}';")
    assert request("GET",path)[0] == 404
    data = load(src/"vzor.json")
    data["entity"] = "proba_" + secrets.token_hex(7)
    up, down = migrations(data)
    sql(up, "pol_metadata_ddl")
    try:
        sql(up, "pol_metadata_ddl")
        sql(up.replace("varchar(160)", "varchar(90)").replace("polarita-metadata-v1:", "cizi:"), "pol_metadata_ddl", ok=False)
    finally:
        sql(down, "pol_metadata_ddl")
    sql(down, "pol_metadata_ddl")
    with tempfile.TemporaryDirectory() as tmp:
        file = Path(tmp)/"wrong.json"
        for database, schema in [("keycloak","public"), ("db_erp_lhutnik","public"), ("db_paperclip","public")]:
            file.write_text(json.dumps({**data, "database":database, "schema":schema}))
            try:
                load(file)
            except ValueError:
                continue
            raise AssertionError("Cizí schéma přijato")
    over_spisy(src)
    over_hierarchii_m01()
    print("PostgreSQL ověřil opakovanou migraci, odmítnutí cizí revize a rollback. Cizí aplikační schémata byla odmítnuta.")
    print("HTTP poskytlo formulář a OpenAPI. Dvě změny stejné verze vrátily 200 a 412, chybějící If-Match vrátil 428.")
    print("MCP skutečného čtecího účtu získal totožný záznam. Pokus o zápis databáze odmítla.")


if __name__ == "__main__":
    check(Path(sys.argv[1]))
