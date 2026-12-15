"""Připraví export z vydaných čísel a uloží zkontrolované bajty v jedné transakci."""
from hashlib import sha256
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile

try:
    from lxml import etree
except ImportError:  # pragma: no cover
    etree = None  # type: ignore[assignment]
from isdoc import davka, sestav
from tisk import (
    VsCollisionError,
    dopln_variable_symbol_do_isdoc,
    extract_validated_vs_from_mapping,
    stejnopis,
    validuj_vs,
)
from peppol.ubl import faktura_ubl
try:
    from peppol.kontrola import over as over_ubl
except ImportError:  # pragma: no cover
    over_ubl = None  # type: ignore[assignment]

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent/"registry"))
sys.path.insert(0, str(HERE.parent/"inzenyring"/"revize"))
from spisy_rz import id_spisu
from vzorove_doklady import doklady


def sql(statement, **values):
    cmd = ["incus","exec","-T","postgres-test","--","runuser","-u","postgres","--","psql","-XqAtw",
           "-v","ON_ERROR_STOP=1","-d","db_erp_lhutnik"]
    for k,v in values.items():
        cmd.extend(["-v", k+"="+v])
    result = subprocess.run(cmd, input=statement, text=True, capture_output=True, timeout=90)
    if result.returncode:
        raise RuntimeError("PostgreSQL odmítl účetní export. " + result.stderr.strip()[:1200])
    return result.stdout.strip()


def sestav_isdoc_s_vs(
    faktura,
    pozadavek,
    spis,
    podklad,
    *,
    vs=None,
    order=None,
    order_ref=None,
    vs_ledger=None,
    testovaci=True,
):
    """Sestaví ISDOC 6.0.2 XML a doplní autoritativní `<VariableSymbol>` i shodný účet režimu."""
    raw = sestav(faktura, pozadavek, spis, podklad)
    podklad_vs = (
        extract_validated_vs_from_mapping(podklad, context=f"{spis}:{faktura}")
        if isinstance(podklad, dict)
        else None
    )
    explicit_vs = validuj_vs(vs, pole="vs") if vs is not None else None
    if explicit_vs is not None and podklad_vs is not None and explicit_vs != podklad_vs:
        raise VsCollisionError(
            f"Rozpor mezi explicitním VS ({explicit_vs!r}) a VS v podkladu faktury ({podklad_vs!r})."
        )
    effective_vs = explicit_vs if explicit_vs is not None else podklad_vs
    return dopln_variable_symbol_do_isdoc(
        raw,
        vs=effective_vs,
        testovaci=testovaci,
        order=order,
        order_ref=order_ref,
        vs_ledger=vs_ledger,
        spis=spis,
    )


def vyrob_export_faktury(
    faktura,
    pozadavek,
    spis,
    podklad,
    *,
    schema=None,
    pravidla_ubl=None,
    vs=None,
    order=None,
    order_ref=None,
    vs_ledger=None,
    testovaci=True,
):
    """Vyrobí a ověří kompletní sadu exportu faktury: ISDOC XML (vč. XSD), PDF s QR a Peppol UBL."""
    raw = sestav_isdoc_s_vs(
        faktura,
        pozadavek,
        spis,
        podklad,
        vs=vs,
        order=order,
        order_ref=order_ref,
        vs_ledger=vs_ledger,
        testovaci=testovaci,
    )
    if schema is not None:
        if etree is None:
            raise ImportError("XSD ověření ISDOC vyžaduje knihovnu lxml.")
        pravidla = etree.XMLSchema(etree.parse(str(schema), etree.XMLParser(no_network=True, resolve_entities=False)))
        pravidla.assertValid(etree.fromstring(raw))
    pdf = stejnopis(raw, spis, vs_ledger=vs_ledger, order=order, authoritative_vs=vs, order_ref=order_ref)
    ubl = faktura_ubl(raw, spis)
    if pravidla_ubl is not None:
        if over_ubl is None:
            raise ImportError("Ověření Peppol UBL vyžaduje knihovnu lxml.")
        over_ubl(ubl, pravidla_ubl)
    return raw, pdf, ubl


def zverejni(
    schema,
    out,
    pravidla_ubl,
    *,
    orders_by_variant=None,
    vs_by_variant=None,
    vs_ledger=None,
    polozky_override=None,
):
    if socket.gethostname().split(".")[0] != "polarita-hq":
        raise ValueError("Účetní export patří do VM ředitelství.")
    if etree is None or over_ubl is None:
        raise ImportError("Účetní export vyžaduje knihovnu lxml.")
    pravidla = etree.XMLSchema(etree.parse(str(schema),etree.XMLParser(no_network=True,resolve_entities=False)))
    vzory = json.loads((HERE.parent/"registry"/"vzory.json").read_bytes())
    zdroje = {(r["spis"],r["druh"]):r for r in doklady(vzory)}
    polozky = polozky_override if polozky_override is not None else json.loads((HERE/"polozky-test.json").read_bytes())
    orders_map = orders_by_variant if isinstance(orders_by_variant, dict) else {}
    vs_map = vs_by_variant if isinstance(vs_by_variant, dict) else {}
    faktury = []
    transakce = ["BEGIN;", "SET LOCAL ROLE pol_registr_ddl;"]
    values = {}
    for i,(varianta,podklad) in enumerate(sorted(polozky.items())):
        uid = str(id_spisu(varianta))
        f, u = zdroje[uid,"FAK"], zdroje[uid,"ORG-UOL"]
        radky = sql("""SET ROLE pol_metadata_read; SELECT k.case_id,d.druh,d.cislo,d.podklad_sha256
                    FROM polarita_test_spisy.karty k JOIN polarita_registr_test.prehled_dokladu d USING(case_id)
                    WHERE k.pozadavek=:'spis' AND d.podklad_sha256 IN (:'f',:'u');""",
                    spis=uid,f=f["otisk"],u=u["otisk"]).splitlines()
        registry = {d:(k,c,h) for k,d,c,h in (r.split("|") for r in radky)}
        if len(radky)!=2 or registry["FAK"][2]!=f["otisk"] or registry["ORG-UOL"][2]!=u["otisk"]:
            raise ValueError("Chybí jednoznačná dvojice dokladů odpovídající podkladům.")
        spis, faktura, _ = registry["FAK"]
        _, predavka, _ = registry["ORG-UOL"]
        order_obj = orders_map.get(varianta) or orders_map.get(spis) or orders_map.get(faktura)
        explicit_vs = vs_map.get(varianta) if varianta in vs_map else (vs_map.get(spis) if spis in vs_map else vs_map.get(faktura))
        raw = sestav_isdoc_s_vs(
            faktura,
            f["klic"],
            spis,
            podklad,
            vs=explicit_vs,
            order=order_obj,
            vs_ledger=vs_ledger,
            testovaci=True,
        )
        pravidla.assertValid(etree.fromstring(raw))
        row = {"spis":spis,"faktura":faktura,"predavka":predavka,"xml":raw}
        faktury.append(row)
        param = {"fid":f["klic"],"uid":u["klic"],"karta":uid,"fh":f["otisk"],"uh":u["otisk"],
                 "fc":faktura,"uc":predavka,"ceny":json.dumps(podklad,ensure_ascii=False),
                 "xml":raw.hex(),"uol":davka([row]).hex()}
        values.update({k+str(i):v for k,v in param.items()})
        # Hodnoty používají citované proměnné psql. Do SQL se vkládá pouze pořadí místního vzoru.
        transakce.append(f"""
WITH vstup AS (
 SELECT f.pozadavek AS faktura,u.pozadavek AS predavka FROM polarita_registr_test.doklad f
 JOIN polarita_registr_test.doklad u ON u.spis=f.spis
 WHERE f.spis=:'karta{i}' AND f.druh='FAK' AND u.druh='ORG-UOL'
 AND f.pozadavek=:'fid{i}' AND u.pozadavek=:'uid{i}' AND f.cislo=:'fc{i}' AND u.cislo=:'uc{i}'
 AND f.podklad_sha256=:'fh{i}' AND u.podklad_sha256=:'uh{i}')
INSERT INTO polarita_registr_test.isdoc(faktura,predavka,podklad,soubor,predavka_xml)
SELECT faktura,predavka,:'ceny{i}'::jsonb,decode(:'xml{i}','hex'),decode(:'uol{i}','hex') FROM vstup
ON CONFLICT(faktura) DO NOTHING;
SELECT EXISTS(SELECT FROM polarita_registr_test.isdoc WHERE faktura=:'fid{i}' AND predavka=:'uid{i}'
 AND podklad=:'ceny{i}'::jsonb AND soubor=decode(:'xml{i}','hex') AND predavka_xml=decode(:'uol{i}','hex')) AS shoda
\\gset
\\if :shoda
\\else
DO $$ BEGIN RAISE EXCEPTION 'Nesouhlasí identita nebo dříve vydaný obsah faktury'; END $$;
\\endif""")
        pdf = stejnopis(raw, spis, vs_ledger=vs_ledger, order=order_obj, authoritative_vs=explicit_vs)
        ubl = faktura_ubl(raw, spis)
        over_ubl(ubl, pravidla_ubl)
        # Do SQL vstupují pevné názvy tabulek, lokální pořadí a hex z bajtů vydaného souboru.
        for tabulka, soubor in (("tisk_faktury", pdf), ("peppol", ubl)):
            transakce.append(f"""INSERT INTO polarita_registr_test.{tabulka}(faktura,soubor)
VALUES(:'fid{i}',decode('{soubor.hex()}','hex')) ON CONFLICT(faktura) DO NOTHING;
SELECT EXISTS(SELECT FROM polarita_registr_test.{tabulka} WHERE faktura=:'fid{i}'
 AND sha256='{sha256(soubor).hexdigest()}') AS shodny_soubor
\\gset
\\if :shodny_soubor
\\else
DO $$ BEGIN RAISE EXCEPTION 'Dříve vydaný soubor faktury má odlišný obsah'; END $$;
\\endif""")
    obsah = davka(faktury)
    digest = sha256(obsah).hexdigest()
    transakce.extend(["INSERT INTO polarita_registr_test.davka_isdoc(obsah) VALUES(decode(:'davka','hex')) ON CONFLICT DO NOTHING;",
                      "SELECT encode(obsah,'hex') FROM polarita_registr_test.davka_isdoc WHERE sha256=:'otisk';","COMMIT;"])
    raw = bytes.fromhex(sql("\n".join(transakce),**values,davka=obsah.hex(),otisk=digest))
    if raw != obsah:
        raise ValueError("Odlišný obsah při zpětném čtení účetní dávky.")
    out.mkdir(parents=True,exist_ok=True,mode=0o700)
    target = out/(digest+".xml")
    with tempfile.NamedTemporaryFile(dir=out,delete=False) as f:
        tmp = Path(f.name)
        try:
            f.write(raw)
            f.flush()
            os.fsync(f.fileno())
            try:
                os.link(tmp,target)
            except FileExistsError:
                pass
            if target.is_symlink() or target.read_bytes() != raw:
                raise ValueError("Archivní soubor dávky má odlišný obsah.")
        finally:
            tmp.unlink()
    for d in faktury:
        print(d["spis"],d["faktura"],d["predavka"],sha256(d["xml"]).hexdigest())
    print("Dávka",digest,"· dokladů",len(faktury),"·",target)


if __name__ == "__main__":
    zverejni(Path(sys.argv[1]),Path(sys.argv[2]),Path(sys.argv[3]))
