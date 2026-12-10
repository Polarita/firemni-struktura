#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Jednotkové testy (unittest, stdlib) pro `polarita-mail-ocr-ingest.py` (úkol B4, Polarita-4.8).

Ověřuje živý řetězec:
  Stalwart Mail (IMAP / JMAP / spool / .eml / .pdf / .isdoc)
  -> `polarita_ocr_faktur` (tvrdé pojistky IČO/DIČ/PSČ/ADIS/aritmetika)
  -> idempotentní zápis do `db_erp_lhutnik` (`polarita_vlna34.prijata_faktura_ocr`)
  -> kompatibilita s `/ocr-faktur` a exportem ISDOC 6.0.1 XML pro `ORG-UOL`.
"""

from __future__ import annotations

from contextlib import redirect_stdout
from datetime import datetime, timezone
from decimal import Decimal
from email.message import EmailMessage
import importlib.util
import io
import json
from pathlib import Path
import sys
import tempfile
import unittest
import xml.etree.ElementTree as ET

ROOT = Path(__file__).resolve().parents[1]
PROD_DIR = ROOT / "nasazeni" / "produkce"
INGEST_PY = PROD_DIR / "polarita-mail-ocr-ingest.py"
OCR_PY = PROD_DIR / "polarita_ocr_faktur.py"
PORTAL_PY = PROD_DIR / "polarita_vlna34_portal.py"


def _load_module(name: str, path: Path):
    if str(path.parent) not in sys.path:
        sys.path.insert(0, str(path.parent))
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Nelze načíst modul z {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


m19 = _load_module("polarita_ocr_faktur", OCR_PY)
ingest = _load_module("polarita_mail_ocr_ingest", INGEST_PY)
portal = _load_module("polarita_vlna34_portal", PORTAL_PY)


def _sample_invoice_lines(
    *,
    cislo: str = "FV-2026-9401",
    vs: str = "20269401",
    sup_ico: str = "29103452",
    sup_ucet: str = "107-99887702/0100",
    sup_name: str = "Kabelovna Vltava a.s.",
    cust_ico: str = "14180324",
    cust_dic: str = "CZ14180324",
    cust_psc: str = "120 00",
    cust_name: str = "Polarita s.r.o.",
    net_cz: str = "10 900,00",
    vat_cz: str = "2 289,00",
    gross_cz: str = "13 189,00",
) -> list[str]:
    sup_dic = f"CZ{sup_ico}"
    return [
        f"FAKTURA - DAŇOVÝ DOKLAD č.: {cislo}",
        f"Variabilní symbol: {vs}",
        f"Dodavatel: {sup_name}",
        f"IČO: {sup_ico}",
        f"DIČ: {sup_dic}",
        f"Bankovní účet: {sup_ucet}",
        f"Odběratel: {cust_name}",
        f"Na Folimance 2155/15, {cust_psc} Praha 2",
        f"IČO: {cust_ico}",
        f"DIČ: {cust_dic}",
        "Datum vystavení: 09.12.2026",
        "DUZP: 09.12.2026",
        "Datum splatnosti: 23.12.2026",
        "Měna: CZK",
        "Položka | Množství | Cena/j | DPH | Bez DPH | DPH | S DPH",
        "Kabel CYKY-J 5x10 | 50 m | 142,00 | 21 % | 7 100,00 | 1 491,00 | 8 591,00",
        "Chránička kopoflex 63 | 100 m | 38,00 | 21 % | 3 800,00 | 798,00 | 4 598,00",
        f"Celkem bez DPH: {net_cz} Kč",
        f"DPH celkem: {vat_cz} Kč",
        f"Celkem k úhradě: {gross_cz} Kč",
    ]


def _build_eml(
    *,
    to_addr: str = "fakturace@polarita.cz",
    from_addr: str = "fakturace@kabelovna-vltava.example",
    subject: str = "Faktura FV-2026-9401 pro Polarita s.r.o.",
    body_text: str = "Dobrý den, v příloze zasíláme daňový doklad.",
    attachments: list[tuple[str, str, bytes]] | None = None,
    delivered_to: str | None = None,
) -> bytes:
    msg = EmailMessage()
    msg["From"] = from_addr
    msg["To"] = to_addr
    msg["Subject"] = subject
    msg["Message-ID"] = "<inv-2026-9401@kabelovna-vltava.example>"
    if delivered_to:
        msg["Delivered-To"] = delivered_to
    msg.set_content(body_text)
    for fname, mime, payload in attachments or []:
        maintype, subtype = mime.split("/", 1)
        msg.add_attachment(payload, maintype=maintype, subtype=subtype, filename=fname)
    return msg.as_bytes()


class _FakeImapClient:
    def __init__(self, raw_messages: dict[bytes, bytes]) -> None:
        self._msgs = raw_messages
        self.logged_in = False
        self.selected_folder = ""
        self.logged_out = False

    def login(self, user: str, password: str):
        self.logged_in = bool(user and password)
        return ("OK", [b"Logged in"])

    def select(self, folder: str, readonly: bool = True):
        self.selected_folder = folder
        return ("OK", [str(len(self._msgs)).encode("ascii")])

    def uid(self, command: str, *args):
        cmd = command.upper()
        if cmd == "SEARCH":
            return ("OK", [b" ".join(self._msgs.keys())])
        if cmd == "FETCH":
            uid = args[0]
            payload = self._msgs[uid]
            return ("OK", [(b"1 (RFC822 {0})", payload)])
        return ("NO", [])

    def logout(self):
        self.logged_out = True
        return ("BYE", [b"Logged out"])


class TestMailOcrIngest(unittest.TestCase):
    """Testy B4 příjmu faktur ze Stalwart Mail do OCR a `/ocr-faktur`."""

    def setUp(self) -> None:
        self.adis = m19.build_demo_adis_client()
        self.store = ingest.InMemoryOcrIngestStore()
        self.pipeline = ingest.MailOcrIngestPipeline(
            store=self.store,
            adis_client=self.adis,
            allow_pdftotext=False,
        )

    def test_01_pdf_generation_and_pure_stdlib_extraction_with_diacritics(self) -> None:
        lines = _sample_invoice_lines()
        pdf_bytes = ingest.build_minimal_text_pdf_bytes(lines, compress=True)
        self.assertTrue(pdf_bytes.startswith(b"%PDF-1.4"))
        extracted_text = ingest.extract_text_from_pdf_bytes(pdf_bytes, allow_pdftotext=False)
        self.assertIn("FV-2026-9401", extracted_text)
        self.assertIn("Polarita s.r.o.", extracted_text)
        self.assertIn("Chránička kopoflex 63", extracted_text)

        ocr = m19.extract_invoice_fields(extracted_text)
        self.assertTrue(ocr["ok"], msg=ocr["missing_fields"])
        self.assertEqual(ocr["fields"]["odberatel_ico"], "14180324")
        self.assertEqual(ocr["fields"]["odberatel_dic"], "CZ14180324")
        self.assertEqual(ocr["fields"]["odberatel_psc"], "12000")
        self.assertEqual(len(ocr["fields"]["polozky"]), 2)

        with self.assertRaises(ValueError):
            ingest.extract_text_from_pdf_bytes(b"NOT A PDF", allow_pdftotext=False)

    def test_02_eml_pdf_attachment_ingest_and_idempotency(self) -> None:
        pdf_bytes = ingest.build_minimal_text_pdf_bytes(_sample_invoice_lines())
        eml_bytes = _build_eml(attachments=[("faktura-FV-2026-9401.pdf", "application/pdf", pdf_bytes)])

        res1 = self.pipeline.process_eml_bytes(eml_bytes, source_ref="test-eml-1")
        self.assertTrue(res1["ok"])
        self.assertFalse(res1["payment_executed"])
        self.assertEqual(len(res1["results"]), 1)
        r1 = res1["results"][0]
        self.assertEqual(r1["status"], "INGESTED")
        self.assertTrue(r1["inserted"])
        self.assertTrue(r1["isdoc_preview_valid"])
        self.assertEqual(r1["odberatel_ico"], "14180324")
        self.assertEqual(r1["odberatel_dic"], "CZ14180324")
        self.assertEqual(r1["odberatel_psc"], "12000")
        self.assertEqual(r1["substantive_status"], "ceka_na_schvaleni")
        self.assertEqual(r1["liquidity_status"], "ceka_na_schvaleni")
        self.assertEqual(len(self.store.list_invoices()), 1)

        # Opakované zpracování téhož e-mailu nesmí vytvořit duplicitu.
        res2 = self.pipeline.process_eml_bytes(eml_bytes, source_ref="test-eml-2")
        self.assertTrue(res2["ok"])
        self.assertEqual(res2["results"][0]["status"], "SKIPPED_SEEN")
        self.assertEqual(len(self.store.list_invoices()), 1)

        # Druhá pipeline bez sdíleného state souboru musí deduplikovat v úložišti.
        pipeline_fresh = ingest.MailOcrIngestPipeline(
            store=self.store,
            adis_client=self.adis,
            allow_pdftotext=False,
        )
        res3 = pipeline_fresh.process_eml_bytes(eml_bytes, source_ref="test-eml-3")
        self.assertTrue(res3["ok"])
        self.assertEqual(res3["results"][0]["status"], "DUPLICATE_INVOICE")
        self.assertFalse(res3["results"][0]["inserted"])
        self.assertEqual(len(self.store.list_invoices()), 1)

    def test_03_isdoc_xml_attachment_roundtrip_and_portal_xml_export(self) -> None:
        sample = m19.SAMPLE_20_INVOICES[4]  # Hromosvod Servis s.r.o.
        isdoc_out = m19.export_uol_xml(sample["ground_truth"], adis_client=self.adis)
        xml_bytes = isdoc_out["xml"].encode("utf-8")

        eml_bytes = _build_eml(
            to_addr="ucetni@external.example",
            delivered_to="fakturace@polarita.cz",
            attachments=[("FA-2026-0105.isdoc", "application/xml", xml_bytes)],
        )
        res = self.pipeline.process_eml_bytes(eml_bytes, source_ref="isdoc-eml")
        self.assertTrue(res["ok"])
        item = res["results"][0]
        self.assertEqual(item["status"], "INGESTED")
        self.assertEqual(item["cislo_faktury"], "FA-2026-0105")
        self.assertEqual(item["dodavatel_ico"], "45271895")

        # Ověření živé kompatibility s routerem `/ocr-faktur/xml` z polarita_vlna34_portal.py
        stored_row = self.store.list_invoices()[0]
        portal_backend = portal.InMemoryVlna34Backend()
        portal_backend.state["prijata_faktura_ocr"].append(stored_row)
        st, ct, xml_resp = portal.dispatch_get(
            "/ocr-faktur/xml",
            {"invoice_id": [stored_row["invoice_id"]]},
            {"uid": "1001", "employee_id": "1001", "email": "vaclav.sercl@polarita.cz", "is_executive": True},
            db=portal_backend,
        )
        self.assertEqual(st, 200)
        self.assertIn("application/xml", ct)
        root = ET.fromstring(xml_resp)
        self.assertEqual(root.tag, f"{{{m19.ISDOC_NAMESPACE}}}Invoice")
        self.assertEqual(root.attrib.get("version"), "6.0.1")

    def test_04_recipient_filter_blocks_other_mailboxes(self) -> None:
        pdf_bytes = ingest.build_minimal_text_pdf_bytes(_sample_invoice_lines())
        eml_other = _build_eml(
            to_addr="info@polarita.cz",
            attachments=[("faktura.pdf", "application/pdf", pdf_bytes)],
        )
        res = self.pipeline.process_eml_bytes(eml_other, source_ref="info-mail")
        self.assertTrue(res["ok"])
        self.assertEqual(res["status"], "SKIPPED_RECIPIENT_MISMATCH")
        self.assertEqual(len(self.store.list_invoices()), 0)

    def test_05_hard_guards_reject_wrong_customer_and_unreliable_adis(self) -> None:
        # 1. Chybný odběratel (cizí IČO a PSČ)
        bad_cust_pdf = ingest.build_minimal_text_pdf_bytes(
            _sample_invoice_lines(
                cislo="FV-2026-BAD1",
                cust_ico="99999999",
                cust_dic="CZ99999999",
                cust_psc="602 00",
                cust_name="Cizí Subjekt s.r.o.",
            )
        )
        eml_bad_cust = _build_eml(attachments=[("bad-cust.pdf", "application/pdf", bad_cust_pdf)])
        out_cust = self.pipeline.process_eml_bytes(eml_bad_cust)
        self.assertFalse(out_cust["ok"])
        self.assertEqual(out_cust["results"][0]["error_code"], "CHYBNY_ODBERATEL")
        self.assertEqual(out_cust["results"][0]["http_status"], 422)
        self.assertEqual(len(self.store.list_invoices()), 0)

        # 2. Nespolehlivý plátce v ADIS
        bad_adis = m19.build_demo_adis_client()
        bad_adis.register_record(
            dic="CZ29103452",
            ico="29103452",
            nespolehlivy_platce=True,
            zverejnene_ucty=["107-99887702/0100"],
            checked_at_utc=datetime.now(timezone.utc).isoformat(),
        )
        pipe_bad_adis = ingest.MailOcrIngestPipeline(
            store=self.store,
            adis_client=bad_adis,
            allow_pdftotext=False,
        )
        good_pdf = ingest.build_minimal_text_pdf_bytes(_sample_invoice_lines(cislo="FV-2026-BAD2"))
        out_adis = pipe_bad_adis.process_eml_bytes(_build_eml(attachments=[("bad-adis.pdf", "application/pdf", good_pdf)]))
        self.assertFalse(out_adis["ok"])
        self.assertEqual(out_adis["results"][0]["error_code"], "ADIS_NESPOLEHLIVY_PLATCE")
        self.assertEqual(len(self.store.list_invoices()), 0)

        # 3. Chyba aritmetiky (upravená celková částka)
        bad_math_pdf = ingest.build_minimal_text_pdf_bytes(
            _sample_invoice_lines(cislo="FV-2026-BAD3", gross_cz="99 999,00")
        )
        out_math = self.pipeline.process_eml_bytes(_build_eml(attachments=[("bad-math.pdf", "application/pdf", bad_math_pdf)]))
        self.assertFalse(out_math["ok"])
        self.assertEqual(out_math["results"][0]["error_code"], "CHYBA_ARITMETIKY")
        self.assertEqual(len(self.store.list_invoices()), 0)

    def test_06_imap_and_jmap_fetchers_integration(self) -> None:
        pdf_imap = ingest.build_minimal_text_pdf_bytes(_sample_invoice_lines(cislo="FV-IMAP-001", vs="20261001"))
        eml_imap = _build_eml(attachments=[("imap-inv.pdf", "application/pdf", pdf_imap)])
        fake_imap = _FakeImapClient({b"42": eml_imap})

        imap_fetcher = ingest.ImapMailFetcher(
            host="10.239.31.12",
            port=993,
            username="fakturace@polarita.cz",
            password="test-password",
            imap_factory=lambda h, p: fake_imap,
        )
        fetched_imap = imap_fetcher.fetch_messages()
        self.assertEqual(len(fetched_imap), 1)
        self.assertTrue(fake_imap.logged_in and fake_imap.logged_out)

        outcomes_imap = self.pipeline.process_fetched_messages(fetched_imap)
        self.assertTrue(outcomes_imap[0]["ok"])
        self.assertEqual(outcomes_imap[0]["results"][0]["cislo_faktury"], "FV-IMAP-001")

        # Mocked JMAP fetcher
        pdf_jmap = ingest.build_minimal_text_pdf_bytes(_sample_invoice_lines(cislo="FV-JMAP-002", vs="20261002"))
        eml_jmap = _build_eml(attachments=[("jmap-inv.pdf", "application/pdf", pdf_jmap)])

        def fake_opener(req, timeout, ctx) -> bytes:
            url = req.full_url
            if url.endswith("/.well-known/jmap"):
                return json.dumps({
                    "apiUrl": "https://mx.polarita.test/jmap",
                    "downloadUrl": "https://mx.polarita.test/dl/{accountId}/{blobId}/{name}?type={type}",
                    "primaryAccounts": {"urn:ietf:params:jmap:mail": "acc-fakturace"},
                }).encode("utf-8")
            if url.endswith("/jmap"):
                body = json.loads((req.data or b"{}").decode("utf-8"))
                calls = body.get("methodCalls") or []
                first_method = calls[0][0] if calls else ""
                if first_method == "Mailbox/query":
                    return json.dumps({
                        "methodResponses": [
                            ["Mailbox/query", {"ids": ["mb-inbox"]}, "mb0"],
                        ]
                    }).encode("utf-8")
                return json.dumps({
                    "methodResponses": [
                        ["Email/query", {"ids": ["em-7"], "position": 0, "total": 1}, "q0"],
                        ["Email/get", {"list": [{"id": "em-7", "blobId": "blob-7", "subject": "Faktura"}]}, "g0"],
                    ]
                }).encode("utf-8")
            if "/dl/acc-fakturace/blob-7/" in url:
                return eml_jmap
            raise AssertionError(f"Nečekaná URL: {url}")

        jmap_fetcher = ingest.JmapMailFetcher(
            base_url="https://10.239.31.12:8443",
            username="fakturace@polarita.cz",
            password="test-password",
            http_opener=fake_opener,
        )
        self.assertEqual(
            jmap_fetcher._rebase_url("https://mx.polarita.test/jmap/"),
            "https://10.239.31.12:8443/jmap/",
        )
        fetched_jmap = jmap_fetcher.fetch_messages()
        self.assertEqual(len(fetched_jmap), 1)
        outcomes_jmap = self.pipeline.process_fetched_messages(fetched_jmap)
        self.assertTrue(outcomes_jmap[0]["ok"])
        self.assertEqual(outcomes_jmap[0]["results"][0]["cislo_faktury"], "FV-JMAP-002")
        self.assertEqual(len(self.store.list_invoices()), 2)

    def test_07_pg_store_idempotent_sql_generation(self) -> None:
        captured_sql: list[str] = []

        def fake_psql(sql: str) -> str:
            captured_sql.append(sql)
            return "FAC-MAIL-FV-2026-9401-ABCD1234" if len(captured_sql) == 1 else ""

        pg_store = ingest.PgLhutnikOcrStore(psql_runner=fake_psql)
        row = {
            "invoice_id": "FAC-MAIL-FV-2026-9401-ABCD1234",
            "dodavatel_ico": "29103452",
            "dodavatel_nazev": "Kabelovna Vltava a.s.",
            "cislo_faktury": "FV-2026-9401",
            "odberatel_ico": "14180324",
            "odberatel_dic": "CZ14180324",
            "odberatel_psc": "12000",
            "celkem_bez_dph": "10900.00",
            "celkem_s_dph": "13189.00",
            "adis_status": "OK",
            "substantive_status": "ceka_na_schvaleni",
            "liquidity_status": "ceka_na_schvaleni",
            "uol_xml_sha256": "",
            "decisions_ref": "",
        }
        ins1, inv1 = pg_store.insert_invoice_idempotent(row)
        ins2, inv2 = pg_store.insert_invoice_idempotent(row)
        self.assertTrue(ins1)
        self.assertFalse(ins2)
        self.assertEqual(inv1, inv2)
        self.assertIn("INSERT INTO polarita_vlna34.prijata_faktura_ocr", captured_sql[0])
        self.assertIn("WHERE NOT EXISTS", captured_sql[0])
        self.assertIn("ON CONFLICT (invoice_id) DO NOTHING RETURNING invoice_id;", captured_sql[0])

    def test_08_spool_directory_move_processed_and_cli_dry_run(self) -> None:
        with tempfile.TemporaryDirectory(prefix="polarita_mail_ocr_test_") as tmp:
            tmp_dir = Path(tmp)
            spool_dir = tmp_dir / "spool"
            spool_dir.mkdir()
            state_file = tmp_dir / "state.json"

            good_pdf = ingest.build_minimal_text_pdf_bytes(_sample_invoice_lines(cislo="FV-SPOOL-101"))
            good_eml = spool_dir / "01-good.eml"
            good_eml.write_bytes(_build_eml(attachments=[("good.pdf", "application/pdf", good_pdf)]))

            bad_pdf = ingest.build_minimal_text_pdf_bytes(
                _sample_invoice_lines(cislo="FV-SPOOL-BAD", cust_ico="88888888", cust_dic="CZ88888888", cust_psc="602 00")
            )
            bad_eml = spool_dir / "02-bad.eml"
            bad_eml.write_bytes(_build_eml(attachments=[("bad.pdf", "application/pdf", bad_pdf)]))

            # CLI test --eml-file --dry-run --json s explicitním ADIS JSON registrem (produkce nemá demo záznamy)
            adis_json = tmp_dir / "adis-test.json"
            adis_json.write_text(
                json.dumps({
                    "dodavatele": [{
                        "ico": "29103452",
                        "dic": "CZ29103452",
                        "nespolehlivy_platce": False,
                        "zverejnene_ucty": ["107-99887702/0100"],
                        "source": "manual_verified",
                        "checked_at_utc": datetime.now(timezone.utc).isoformat(),
                    }]
                }),
                encoding="utf-8",
            )
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = ingest.main([
                    "--eml-file", str(good_eml),
                    "--adis-registry-json", str(adis_json),
                    "--no-live-adis",
                    "--dry-run", "--no-state", "--json",
                ])
            self.assertEqual(rc, 0)
            payload = json.loads(buf.getvalue())
            self.assertTrue(payload["ok"])
            self.assertEqual(payload["summary"]["ingested"], 1)
            self.assertFalse(payload["payment_executed"])

            # Spool scan + přesun do processed/ a rejected/
            pipe = ingest.MailOcrIngestPipeline(
                store=ingest.InMemoryOcrIngestStore(),
                adis_client=self.adis,
                allow_pdftotext=False,
                state_file=state_file,
            )
            msgs = ingest.scan_spool_directory(spool_dir)
            self.assertEqual(len(msgs), 2)
            outs = pipe.process_fetched_messages(msgs, move_processed=True)
            pipe.flush_state()
            self.assertTrue(outs[0]["ok"])
            self.assertFalse(outs[1]["ok"])
            self.assertTrue((spool_dir / "processed" / "01-good.eml").is_file())
            self.assertTrue((spool_dir / "rejected" / "02-bad.eml").is_file())
            self.assertTrue(state_file.is_file())

    def test_09_n16_jmap_filters_target_mailbox_and_paginates_over_50_messages(self) -> None:
        """N16: >50 zpráv napříč dvěma složkami — JMAP čte jen cílovou složku a stránkuje přes position/total."""
        inbox_msgs: dict[str, bytes] = {}
        archive_msgs: dict[str, bytes] = {}
        for idx in range(1, 66):  # 65 zpráv v cílové složce (> 50 = 2 stránky)
            inv_no = f"FV-JMAP-P-{idx:03d}"
            pdf = ingest.build_minimal_text_pdf_bytes(_sample_invoice_lines(cislo=inv_no, vs=f"20265{idx:03d}"))
            inbox_msgs[f"em-in-{idx:03d}"] = _build_eml(
                subject=f"Faktura {inv_no}",
                attachments=[(f"{inv_no}.pdf", "application/pdf", pdf)],
            )
        for idx in range(1, 16):  # 15 zpráv v jiné složce (archive) — NESMÍ se stáhnout ani zpracovat
            inv_no = f"FV-ARCHIVE-{idx:03d}"
            pdf = ingest.build_minimal_text_pdf_bytes(_sample_invoice_lines(cislo=inv_no, vs=f"20269{idx:03d}"))
            archive_msgs[f"em-ar-{idx:03d}"] = _build_eml(
                subject=f"Archiv {inv_no}",
                attachments=[(f"{inv_no}.pdf", "application/pdf", pdf)],
            )

        inbox_ids = list(inbox_msgs.keys())
        archive_ids = list(archive_msgs.keys())
        seen_query_filters: list[dict] = []
        seen_positions: list[int] = []

        def fake_jmap_opener(req, timeout, ctx) -> bytes:
            url = req.full_url
            if url.endswith("/.well-known/jmap"):
                return json.dumps({
                    "apiUrl": "https://mx.polarita.test/jmap",
                    "downloadUrl": "https://mx.polarita.test/dl/{accountId}/{blobId}/{name}?type={type}",
                    "primaryAccounts": {"urn:ietf:params:jmap:mail": "acc-fakturace"},
                }).encode("utf-8")
            if url.endswith("/jmap"):
                body = json.loads((req.data or b"{}").decode("utf-8"))
                calls = body.get("methodCalls") or []
                first_method = calls[0][0]
                if first_method == "Mailbox/query":
                    flt = calls[0][1].get("filter") or {}
                    role = flt.get("role") or flt.get("name")
                    mb_map = {"inbox": ["mb-inbox-1"], "archive": ["mb-archive-2"]}
                    return json.dumps({
                        "methodResponses": [
                            ["Mailbox/query", {"ids": mb_map.get(role, [])}, "mb0"]
                        ]
                    }).encode("utf-8")
                if first_method == "Email/query":
                    qargs = calls[0][1]
                    flt = qargs.get("filter") or {}
                    seen_query_filters.append(dict(flt))
                    pos = int(qargs.get("position", 0))
                    lim = int(qargs.get("limit", 50))
                    seen_positions.append(pos)
                    in_mb = flt.get("inMailbox")
                    if in_mb == "mb-inbox-1":
                        pool = inbox_ids
                    elif in_mb == "mb-archive-2":
                        pool = archive_ids
                    else:
                        pool = inbox_ids + archive_ids
                    page_ids = pool[pos : pos + lim]
                    items = [{"id": eid, "blobId": f"blob-{eid}", "subject": eid} for eid in page_ids]
                    return json.dumps({
                        "methodResponses": [
                            ["Email/query", {"ids": page_ids, "position": pos, "total": len(pool)}, "q0"],
                            ["Email/get", {"list": items}, "g0"],
                        ]
                    }).encode("utf-8")
            if "/dl/acc-fakturace/blob-" in url:
                blob_part = url.split("/dl/acc-fakturace/blob-", 1)[1].split("/", 1)[0]
                if blob_part in inbox_msgs:
                    return inbox_msgs[blob_part]
                if blob_part in archive_msgs:
                    raise AssertionError(f"JMAP stáhl zprávu z cizí složky archive: {blob_part}")
            raise AssertionError(f"Nečekaná URL: {url}")

        fetcher = ingest.JmapMailFetcher(
            base_url="https://10.239.31.12:8443",
            username="fakturace@polarita.cz",
            password="test-password",
            mailbox_role="inbox",
            limit=50,
            http_opener=fake_jmap_opener,
        )
        fetched = fetcher.fetch_messages()
        self.assertEqual(len(fetched), 65)
        self.assertEqual(seen_positions, [0, 50])
        self.assertTrue(all(f == {"inMailbox": "mb-inbox-1"} for f in seen_query_filters))

        # Simulace přerušeného importu (nejprve 40 zpráv, poté všech 65) -> každá faktura právě jednou
        with tempfile.TemporaryDirectory() as tmp:
            state_path = Path(tmp) / "jmap-state.json"
            store = ingest.InMemoryOcrIngestStore()
            pipe1 = ingest.MailOcrIngestPipeline(
                store=store,
                adis_client=self.adis,
                allow_pdftotext=False,
                state_file=state_path,
            )
            outs_part1 = pipe1.process_fetched_messages(fetched[:40])
            pipe1.flush_state()
            self.assertEqual(len(store.list_invoices()), 40)
            self.assertTrue(all(o["ok"] for o in outs_part1))

            pipe2 = ingest.MailOcrIngestPipeline(
                store=store,
                adis_client=self.adis,
                allow_pdftotext=False,
                state_file=state_path,
            )
            outs_full = pipe2.process_fetched_messages(fetched)
            pipe2.flush_state()
            self.assertEqual(len(store.list_invoices()), 65)
            statuses = [o["results"][0]["status"] for o in outs_full]
            self.assertEqual(statuses[:40].count("SKIPPED_SEEN"), 40)
            self.assertEqual(statuses[40:].count("INGESTED"), 25)
            stored_numbers = {r["cislo_faktury"] for r in store.list_invoices()}
            self.assertTrue(all(n.startswith("FV-JMAP-P-") for n in stored_numbers))

    def test_10_n03_payload_json_populated_with_multi_vat_and_isdoc_xml(self) -> None:
        """N03 ingest: `payload_json` obsahuje plná strukturovaná pole, dvě sazby DPH, cizí měnu a raw_isdoc_xml."""
        sup_ico = "29103452"
        sup_dic = f"CZ{sup_ico}"
        custom_fields = {
            "cislo_faktury": "FV-2026-EUR-MULTI",
            "vs": "20269988",
            "dodavatel_ico": sup_ico,
            "dodavatel_dic": sup_dic,
            "dodavatel_nazev": "Kabelovna Vltava a.s.",
            "dodavatel_ucet": "107-99887702/0100",
            "odberatel_ico": "14180324",
            "odberatel_dic": "CZ14180324",
            "odberatel_nazev": "Polarita s.r.o.",
            "odberatel_psc": "12000",
            "datum_vystaveni": "2026-12-03",
            "duzp": "2026-12-04",
            "datum_splatnosti": "2026-12-19",
            "celkem_bez_dph": "1500.00",
            "dph_celkem": "270.00",
            "celkem_s_dph": "1770.00",
            "mena": "EUR",
            "polozky": [
                {
                    "nazev": "Rozváděč 21% sazba",
                    "mnozstvi": "1",
                    "jednotka": "ks",
                    "cena_za_jednotku": "1000.00",
                    "sazba_dph": "21",
                    "celkem_bez_dph": "1000.00",
                    "dph": "210.00",
                    "celkem_s_dph": "1210.00",
                },
                {
                    "nazev": "Montážní literatura 12% sazba",
                    "mnozstvi": "2",
                    "jednotka": "ks",
                    "cena_za_jednotku": "250.00",
                    "sazba_dph": "12",
                    "celkem_bez_dph": "500.00",
                    "dph": "60.00",
                    "celkem_s_dph": "560.00",
                },
            ],
        }
        isdoc_out = m19.export_uol_xml(custom_fields, adis_client=self.adis)
        xml_bytes = isdoc_out["xml"].encode("utf-8")
        eml_bytes = _build_eml(
            attachments=[("FV-2026-EUR-MULTI.isdoc", "application/xml", xml_bytes)],
        )
        res = self.pipeline.process_eml_bytes(eml_bytes, source_ref="n03-isdoc")
        self.assertTrue(res["ok"], msg=res)
        stored = self.store.list_invoices()[0]
        self.assertIn("payload_json", stored)
        pj = stored["payload_json"]
        self.assertEqual(pj["supplier_name"], "Kabelovna Vltava a.s.")
        self.assertEqual(pj["supplier_ico"], sup_ico)
        self.assertEqual(pj["supplier_dic"], sup_dic)
        self.assertEqual(pj["supplier_bank_account"], "107-99887702/0100")
        self.assertEqual(pj["variable_symbol"], "20269988")
        self.assertEqual(pj["invoice_number"], "FV-2026-EUR-MULTI")
        self.assertEqual(pj["issue_date"], "2026-12-03")
        self.assertEqual(pj["tax_date"], "2026-12-04")
        self.assertEqual(pj["due_date"], "2026-12-19")
        self.assertEqual(pj["currency"], "EUR")
        self.assertEqual(pj["total_without_vat"], "1500.00")
        self.assertEqual(pj["total_vat"], "270.00")
        self.assertEqual(pj["total_with_vat"], "1770.00")
        self.assertEqual(len(pj["lines"]), 2)
        self.assertEqual({ln["vat_rate"] for ln in pj["lines"]}, {"12", "21"})
        self.assertEqual(len(pj["vat_breakdown"]), 2)
        self.assertIn("<Invoice", pj["raw_isdoc_xml"])

        # PgLhutnikOcrStore SQL generuje bezpečný ADD COLUMN IF NOT EXISTS + payload_json JSONB
        pg_store = ingest.PgLhutnikOcrStore(psql_runner=lambda _sql: stored["invoice_id"])
        sql = pg_store.build_idempotent_insert_sql(stored)
        self.assertIn("ADD COLUMN IF NOT EXISTS payload_json JSONB", sql)
        self.assertIn("payload_json", sql)
        self.assertIn("::jsonb", sql)

    def test_11_x05_n03_dual_currency_independent_supplier_consistent_import_export_and_paid_flag(self) -> None:
        """X05/N03: Dvouměnová ISDOC faktura (1 000 EUR + CZK rekapitulace 25 000 Kč při kurzu 25) a příznak úhrady."""
        sup_ico = "29103452"
        sup_dic = f"CZ{sup_ico}"

        # (a) Nezávislý dodavatel: ISDOC 6.0.1 s ForeignCurrencyCode=EUR, CurrRate=25.00,
        # hlavičkou 1 000 EUR a řádkem zapsaným pouze v CZK (25 000 Kč bez *Curr na řádku — přesný případ X05/N03!)
        dual_isdoc_czk_line = f"""<?xml version="1.0" encoding="utf-8"?>
<Invoice version="6.0.1" xmlns="http://isdoc.cz/namespace/2013">
  <DocumentType>1</DocumentType>
  <ID>EXT-EUR-2026-001</ID>
  <UUID>00000000-0000-4000-8000-000000000001</UUID>
  <IssueDate>2026-12-05</IssueDate>
  <TaxPointDate>2026-12-05</TaxPointDate>
  <VATApplicable>true</VATApplicable>
  <LocalCurrencyCode>CZK</LocalCurrencyCode>
  <ForeignCurrencyCode>EUR</ForeignCurrencyCode>
  <CurrRate>25.00</CurrRate>
  <RefCurrRate>1</RefCurrRate>
  <AccountingSupplierParty>
    <Party>
      <PartyIdentification><ID>{sup_ico}</ID></PartyIdentification>
      <PartyName><Name>Kabelovna Vltava a.s.</Name></PartyName>
      <PartyTaxScheme><CompanyID>{sup_dic}</CompanyID><TaxScheme>VAT</TaxScheme></PartyTaxScheme>
    </Party>
  </AccountingSupplierParty>
  <AccountingCustomerParty>
    <Party>
      <PartyIdentification><ID>14180324</ID></PartyIdentification>
      <PartyName><Name>Polarita s.r.o.</Name></PartyName>
      <PostalAddress><PostalZone>12000</PostalZone></PostalAddress>
      <PartyTaxScheme><CompanyID>CZ14180324</CompanyID><TaxScheme>VAT</TaxScheme></PartyTaxScheme>
    </Party>
  </AccountingCustomerParty>
  <InvoiceLines>
    <InvoiceLine>
      <ID>1</ID>
      <InvoicedQuantity unitCode="ks">1</InvoicedQuantity>
      <LineExtensionAmount>20661.16</LineExtensionAmount>
      <LineExtensionAmountTaxInclusive>25000.00</LineExtensionAmountTaxInclusive>
      <LineExtensionTaxAmount>4338.84</LineExtensionTaxAmount>
      <UnitPrice>20661.16</UnitPrice>
      <ClassifiedTaxCategory><Percent>21</Percent><VATCalculationMethod>0</VATCalculationMethod></ClassifiedTaxCategory>
      <Item><Description>Rozváděčový modul EUR</Description></Item>
    </InvoiceLine>
  </InvoiceLines>
  <TaxTotal>
    <TaxSubTotal>
      <TaxableAmount>20661.16</TaxableAmount>
      <TaxableAmountCurr>826.45</TaxableAmountCurr>
      <TaxAmount>4338.84</TaxAmount>
      <TaxAmountCurr>173.55</TaxAmountCurr>
      <TaxInclusiveAmount>25000.00</TaxInclusiveAmount>
      <TaxInclusiveAmountCurr>1000.00</TaxInclusiveAmountCurr>
      <TaxCategory><Percent>21</Percent></TaxCategory>
    </TaxSubTotal>
    <TaxAmount>4338.84</TaxAmount>
    <TaxAmountCurr>173.55</TaxAmountCurr>
  </TaxTotal>
  <LegalMonetaryTotal>
    <TaxExclusiveAmount>20661.16</TaxExclusiveAmount>
    <TaxExclusiveAmountCurr>826.45</TaxExclusiveAmountCurr>
    <TaxInclusiveAmount>25000.00</TaxInclusiveAmount>
    <TaxInclusiveAmountCurr>1000.00</TaxInclusiveAmountCurr>
    <PayableAmount>25000.00</PayableAmount>
    <PayableAmountCurr>1000.00</PayableAmountCurr>
  </LegalMonetaryTotal>
  <PaymentMeans>
    <Payment>
      <PaidAmount>1000.00</PaidAmount>
      <PaymentMeansCode>42</PaymentMeansCode>
      <Details>
        <PaymentDueDate>2026-12-20</PaymentDueDate>
        <ID>107-99887702/0100</ID>
        <VariableSymbol>20261001</VariableSymbol>
      </Details>
    </Payment>
  </PaymentMeans>
</Invoice>
""".encode("utf-8")

        eml1 = _build_eml(attachments=[("EXT-EUR-2026-001.isdoc", "application/xml", dual_isdoc_czk_line)])
        res1 = self.pipeline.process_eml_bytes(eml1, source_ref="x05-dual-isdoc")
        self.assertTrue(res1["ok"], msg=res1)
        stored = self.store.list_invoices()[0]
        pj = stored["payload_json"]
        self.assertEqual(pj["currency"], "EUR")
        self.assertEqual(pj["fx_rate_czk"], "25.00")
        self.assertEqual(pj["total_without_vat"], "826.45")
        self.assertEqual(pj["total_vat"], "173.55")
        self.assertEqual(pj["total_with_vat"], "1000.00")
        self.assertEqual(pj["total_with_vat_czk"], "25000.00")
        self.assertEqual(pj["supplier_bank_account"], "107-99887702/0100")
        self.assertEqual(pj["due_date"], "2026-12-20")
        self.assertFalse(pj["paid"])
        self.assertFalse(pj["uhrazeno"])
        self.assertEqual(pj["payment_status"], "unpaid")
        self.assertEqual(len(pj["lines"]), 1)
        self.assertEqual(pj["lines"][0]["currency"], "EUR")
        self.assertEqual(pj["lines"][0]["total_without_vat"], "826.45")
        self.assertEqual(pj["lines"][0]["vat_amount"], "173.55")
        self.assertEqual(pj["lines"][0]["total_with_vat"], "1000.00")

        # Opětovný export ISDOC a zpětné naparsování zachová konzistenci měny, základu, DPH, účtu i splatnosti (N03)
        parsed_before = ingest.parse_isdoc_xml_bytes(dual_isdoc_czk_line)
        exported = m19.export_uol_xml(parsed_before["fields"], adis_client=self.adis)
        parsed_after = ingest.parse_isdoc_xml_bytes(exported["xml"].encode("utf-8"))
        self.assertTrue(parsed_after["ok"], msg=parsed_after)
        fa = parsed_after["fields"]
        self.assertEqual(fa["mena"], "EUR")
        self.assertEqual(fa["fx_rate_czk"], Decimal("25.00"))
        self.assertEqual(fa["celkem_bez_dph"], Decimal("826.45"))
        self.assertEqual(fa["dph_celkem"], Decimal("173.55"))
        self.assertEqual(fa["celkem_s_dph"], Decimal("1000.00"))
        self.assertEqual(fa["celkem_s_dph_czk"], Decimal("25000.00"))
        self.assertEqual(fa["dodavatel_ucet"], "107-99887702/0100")
        self.assertEqual(fa["datum_splatnosti"], "2026-12-20")
        self.assertEqual(fa["polozky"][0]["mena"], "EUR")
        self.assertEqual(fa["polozky"][0]["celkem_s_dph"], Decimal("1000.00"))

        # (b) Předem uhrazená faktura v CZK (1 000 Kč, PayableAmount=0 + poznámka Uhrazeno předem) -> paid=True!
        prepaid_isdoc = f"""<?xml version="1.0" encoding="utf-8"?>
<Invoice version="6.0.1" xmlns="http://isdoc.cz/namespace/2013">
  <DocumentType>1</DocumentType>
  <ID>EXT-PAID-2026-002</ID>
  <UUID>00000000-0000-4000-8000-000000000002</UUID>
  <IssueDate>2026-12-06</IssueDate>
  <TaxPointDate>2026-12-06</TaxPointDate>
  <VATApplicable>true</VATApplicable>
  <Note>Faktura je zaplacena — uhrazeno předem, prosím neplaťte.</Note>
  <LocalCurrencyCode>CZK</LocalCurrencyCode>
  <AccountingSupplierParty>
    <Party>
      <PartyIdentification><ID>{sup_ico}</ID></PartyIdentification>
      <PartyName><Name>Kabelovna Vltava a.s.</Name></PartyName>
      <PartyTaxScheme><CompanyID>{sup_dic}</CompanyID><TaxScheme>VAT</TaxScheme></PartyTaxScheme>
    </Party>
  </AccountingSupplierParty>
  <AccountingCustomerParty>
    <Party>
      <PartyIdentification><ID>14180324</ID></PartyIdentification>
      <PartyName><Name>Polarita s.r.o.</Name></PartyName>
      <PostalAddress><PostalZone>12000</PostalZone></PostalAddress>
      <PartyTaxScheme><CompanyID>CZ14180324</CompanyID><TaxScheme>VAT</TaxScheme></PartyTaxScheme>
    </Party>
  </AccountingCustomerParty>
  <InvoiceLines>
    <InvoiceLine>
      <ID>1</ID>
      <InvoicedQuantity unitCode="ks">1</InvoicedQuantity>
      <LineExtensionAmount>826.45</LineExtensionAmount>
      <LineExtensionAmountTaxInclusive>1000.00</LineExtensionAmountTaxInclusive>
      <LineExtensionTaxAmount>173.55</LineExtensionTaxAmount>
      <UnitPrice>826.45</UnitPrice>
      <ClassifiedTaxCategory><Percent>21</Percent><VATCalculationMethod>0</VATCalculationMethod></ClassifiedTaxCategory>
      <Item><Description>Předem zaplacený materiál</Description></Item>
    </InvoiceLine>
  </InvoiceLines>
  <TaxTotal>
    <TaxAmount>173.55</TaxAmount>
  </TaxTotal>
  <LegalMonetaryTotal>
    <TaxExclusiveAmount>826.45</TaxExclusiveAmount>
    <TaxInclusiveAmount>1000.00</TaxInclusiveAmount>
    <PayableAmount>0.00</PayableAmount>
  </LegalMonetaryTotal>
  <PaymentMeans>
    <Payment>
      <PaidAmount>0.00</PaidAmount>
      <PaymentMeansCode>42</PaymentMeansCode>
      <Details>
        <PaymentDueDate>2026-12-06</PaymentDueDate>
        <ID>107-99887702/0100</ID>
        <VariableSymbol>20261002</VariableSymbol>
      </Details>
    </Payment>
  </PaymentMeans>
</Invoice>
""".encode("utf-8")

        eml2 = _build_eml(attachments=[("EXT-PAID-2026-002.isdoc", "application/xml", prepaid_isdoc)])
        res2 = self.pipeline.process_eml_bytes(eml2, source_ref="x05-prepaid-isdoc")
        self.assertTrue(res2["ok"], msg=res2)
        stored_paid = next(r for r in self.store.list_invoices() if r["cislo_faktury"] == "EXT-PAID-2026-002")
        self.assertEqual(stored_paid["decisions_ref"], "UHRAZENO_PREDEM_NEPLATIT")
        pj_paid = stored_paid["payload_json"]
        self.assertTrue(pj_paid["paid"])
        self.assertTrue(pj_paid["uhrazeno"])
        self.assertTrue(pj_paid["uhrazeno_predem"])
        self.assertEqual(pj_paid["payment_status"], "paid")
        self.assertEqual(pj_paid["total_with_vat_czk"], "1000.00")


if __name__ == "__main__":
    unittest.main()
