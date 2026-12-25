#!/usr/bin/env python3
"""Jednotkové testy (unittest, stdlib) pro Comgate platební most, B2C/B2B Moodle zápis a doklady (POL-294/300)."""

from __future__ import annotations

import hashlib
import http.client
import importlib.util
import json
import os
from pathlib import Path
import pty
import sys
import threading
from http.server import ThreadingHTTPServer
import unittest
import urllib.error
import urllib.parse

ROOT = Path(__file__).resolve().parents[1]
PROD_DIR = ROOT / "nasazeni" / "produkce"
if str(PROD_DIR) not in sys.path:
    sys.path.insert(0, str(PROD_DIR))

import polarita_comgate_bridge as cg  # noqa: E402

_ACT_SPEC = importlib.util.spec_from_file_location("polarita_brana_aktivace", PROD_DIR / "polarita-brana-aktivace.py")
assert _ACT_SPEC is not None and _ACT_SPEC.loader is not None
aktivace = importlib.util.module_from_spec(_ACT_SPEC)
sys.modules["polarita_brana_aktivace"] = aktivace
_ACT_SPEC.loader.exec_module(aktivace)


class _FakeHttpResp:
    def __init__(self, status: int, body: bytes) -> None:
        self.status = status
        self._body = body

    def read(self, limit: int = -1) -> bytes:
        return self._body if limit < 0 else self._body[:limit]

    def __enter__(self) -> _FakeHttpResp:
        return self

    def __exit__(self, *_args) -> None:
        return None


class _FakeComgateOpener:
    def __init__(self, responder) -> None:
        self._responder = responder
        self.calls: list[tuple[str, dict[str, str]]] = []

    def open(self, req, timeout: float = 20.0):  # noqa: ANN001, ANN201
        del timeout
        parsed = urllib.parse.parse_qs((req.data or b"").decode("utf-8"), keep_blank_values=True)
        flat = {k: (v[0] if v else "") for k, v in parsed.items()}
        self.calls.append((req.full_url, flat))
        return self._responder(req, flat)


class TestComgateSecurityAndValidation(unittest.TestCase):
    def test_url_whitelist_redirects_and_redaction(self) -> None:
        self.assertEqual(cg.validate_comgate_url("https://payments.comgate.cz/v1.0/create"), cg.COMGATE_CREATE_URL)
        self.assertEqual(cg.validate_comgate_url("https://payments.comgate.cz/v1.0/status"), cg.COMGATE_STATUS_URL)
        for bad in (
            "http://payments.comgate.cz/v1.0/create",
            "https://payments.comgate.cz:8443/v1.0/create",
            "https://u:p@payments.comgate.cz/v1.0/create",
            "https://payments.comgate.cz/v1.0/create?x=1",
            "https://evil.example/v1.0/create",
            "https://payments.comgate.cz/v1.0/refund",
            "https://payments.comgate.cz/v1.0/status\t",
            "https://payments.comgate.cz\t/v1.0/status",
        ):
            with self.assertRaises(cg.ComgateSecurityError):
                cg.validate_comgate_url(bad)

        secret = 'Comgate"Tajne\\123&x=1'
        cfg = cg.ComgateConfig(merchant="490123", secret=secret, mode="test")
        self.assertNotIn("Tajne", repr(cfg))
        red = cg.redact_comgate_secret(
            json.dumps({"e": f"fail {secret} u={urllib.parse.quote(secret)}"}),
            secret,
            cfg.merchant,
        )
        self.assertNotIn("Tajne", red)
        self.assertNotIn("490123", red)

        c302 = cg.ComgateHttpClient(opener=_FakeComgateOpener(lambda _r, _f: _FakeHttpResp(302, b"")))
        with self.assertRaises(cg.ComgateSecurityError):
            c302.check_status(cfg, trans_id="AB12-CD34-EF56")

    def test_paused_zero_amount_and_phe_tax_math(self) -> None:
        called = [0]
        client = cg.ComgateHttpClient(
            opener=_FakeComgateOpener(lambda _r, _f: (called.__setitem__(0, called[0] + 1), _FakeHttpResp(200, b"code=0"))[1])
        )
        store = cg.InMemoryComgateStore()
        store.orders["ord_zero"] = {
            "order_id": "ord_zero",
            "email": "zakaznik@polarita.cz",
            "vs": "20260001",
            "currency": "CZK",
            "items": [{"title": "Nula", "handle": "kurz-akad-poucena", "quantity": 1, "unit_price_halere": 0}],
            "total_halere": 0,
            "subtotal_halere": 0,
            "vat_halere": 0,
            "phe_halere": 0,
        }
        code_z, res_z = cg.create_comgate_payment(config=cg.ComgateConfig(), client=client, store=store, order_id="ord_zero")
        self.assertEqual(code_z, 400)
        self.assertFalse(res_z["ok"])

        store.orders["ord_1490"] = {
            "order_id": "ord_1490",
            "display_id": 101,
            "email": "jan.novak@polarita.cz",
            "vs": "20260101",
            "currency": "CZK",
            "items": [{"title": "Osoba poučená", "handle": "kurz-akad-poucena", "quantity": 1, "unit_price_halere": 149000}],
            "total_halere": 149000,
            "subtotal_halere": 123140,
            "vat_halere": 25860,
            "phe_halere": 0,
        }
        code_p, res_p = cg.create_comgate_payment(config=cg.ComgateConfig(), client=client, store=store, order_id="ord_1490")
        self.assertEqual(code_p, 503)
        self.assertEqual(res_p["status"], "PAUSED_NO_CREDENTIALS")
        self.assertEqual(res_p["fallback"], "bank_transfer_qr")
        self.assertEqual(called[0], 0)

        bd = cg.compute_tax_breakdown([
            {"title": "Wallbox", "handle": "wallbox-1", "quantity": 1, "unit_price": "20000", "phe_czk": "35"}
        ])
        self.assertEqual(bd["phe_halere"], 3500)
        self.assertEqual(bd["subtotal_halere"] + bd["vat_halere"] + bd["phe_halere"], bd["total_halere"])


class TestComgateFlowAndEdgeCases(unittest.TestCase):
    def setUp(self) -> None:
        self.cfg = cg.ComgateConfig(merchant="M-POLARITA", secret="TajnyComgateKlic!88", mode="test")
        self.store = cg.InMemoryComgateStore()
        bd = cg.compute_tax_breakdown([
            {"title": "Školení osob poučených", "handle": "kurz-akad-poucena", "quantity": 1, "unit_price": "1490"}
        ])
        self.store.orders["ord_b2c"] = {
            "order_id": "ord_b2c",
            "display_id": 201,
            "email": "elektrikar@polarita.cz",
            "firstname": "Karel",
            "lastname": "Test",
            "vs": "20260201",
            "currency": "CZK",
            "metadata": {},
            **bd,
        }

    def test_b2c_paid_idempotent_mismatch_pending_cancelled_refunded_503(self) -> None:
        status_reply = {
            "status": "PAID",
            "price": "149000",
            "curr": "CZK",
            "refId": "ord_b2c",
        }
        raise_503 = [False]

        def responder(req, flat):
            if req.full_url == cg.COMGATE_CREATE_URL:
                return _FakeHttpResp(200, b"code=0&message=OK&transId=TX-POL-001&redirect=https%3A%2F%2Fpayments.comgate.cz%2Fpay%2FTX-POL-001")
            if raise_503[0]:
                raise urllib.error.HTTPError(req.full_url, 503, f"Down secret={self.cfg.secret}", {}, None)
            del flat
            body = urllib.parse.urlencode({"code": "0", "message": "OK", **status_reply}).encode("utf-8")
            return _FakeHttpResp(200, body)

        client = cg.ComgateHttpClient(opener=_FakeComgateOpener(responder))
        enrolled: list[dict[str, str]] = []
        emails: list[tuple[str, str, str]] = []
        zulips: list[tuple[str, str]] = []

        def fake_enrol(**kw):
            enrolled.append(kw)
            return {"course_url": "https://akademie.polarita.cz/course/view.php?id=3", "existing_account": False, "temp_password": "Tmp!123"}

        # 1. Create payment
        c_code, c_res = cg.create_comgate_payment(config=self.cfg, client=client, store=self.store, order_id="ord_b2c")
        self.assertEqual(c_code, 200)
        self.assertEqual(c_res["trans_id"], "TX-POL-001")

        # 2. Bad webhook secret -> 403
        bad_code, _ = cg.process_comgate_webhook(
            config=self.cfg,
            payload={"merchant": self.cfg.merchant, "secret": "wrong", "transId": "TX-POL-001", "refId": "ord_b2c"},
            client=client,
            store=self.store,
        )
        self.assertEqual(bad_code, 403)

        # 3. Gateway /status HTTP 503 -> fail-closed 503 + redaction
        raise_503[0] = True
        c503, r503 = cg.process_comgate_webhook(
            config=self.cfg,
            payload={"merchant": self.cfg.merchant, "secret": self.cfg.secret, "transId": "TX-POL-001", "refId": "ord_b2c"},
            client=client,
            store=self.store,
        )
        self.assertEqual(c503, 503)
        self.assertNotIn(self.cfg.secret, r503["error"])
        raise_503[0] = False

        # 4. Partial / Overpayment -> 409 MISMATCH, 0 Moodle, 0 FAK
        for bad_price in ("100000", "200000"):
            status_reply["price"] = bad_price
            cm, rm = cg.process_comgate_webhook(
                config=self.cfg,
                payload={"merchant": self.cfg.merchant, "secret": self.cfg.secret, "transId": "TX-POL-001", "refId": "ord_b2c"},
                client=client,
                store=self.store,
                enrol_fn=fake_enrol,
                smtp_fn=lambda t, s, b: (emails.append((t, s, b)), {"ok": True})[1],
                zulip_fn=lambda t, b: (zulips.append((t, b)), True)[1],
            )
            self.assertEqual(cm, 409)
            self.assertEqual(rm["status"], "MISMATCH")
        self.assertEqual(len(enrolled), 0)
        self.assertEqual(len(self.store.invoices), 0)

        # 5. PENDING & AUTHORIZED -> 200, 0 Moodle, 0 FAK
        status_reply["price"] = "149000"
        for pending_st in ("PENDING", "AUTHORIZED"):
            status_reply["status"] = pending_st
            cp, rp = cg.process_comgate_webhook(
                config=self.cfg,
                payload={"merchant": self.cfg.merchant, "secret": self.cfg.secret, "transId": "TX-POL-001", "refId": "ord_b2c"},
                client=client,
                store=self.store,
                enrol_fn=fake_enrol,
                smtp_fn=lambda t, s, b: (emails.append((t, s, b)), {"ok": True})[1],
                zulip_fn=lambda t, b: (zulips.append((t, b)), True)[1],
            )
            self.assertEqual(cp, 200)
            self.assertFalse(rp["fulfilled"])

        # 6. CANCELLED -> 200, order cancelled, 0 Moodle
        status_reply["status"] = "CANCELLED"
        cc, _ = cg.process_comgate_webhook(
            config=self.cfg,
            payload={"merchant": self.cfg.merchant, "secret": self.cfg.secret, "transId": "TX-POL-001", "refId": "ord_b2c"},
            client=client,
            store=self.store,
            enrol_fn=fake_enrol,
            smtp_fn=lambda t, s, b: (emails.append((t, s, b)), {"ok": True})[1],
            zulip_fn=lambda t, b: (zulips.append((t, b)), True)[1],
        )
        self.assertEqual(cc, 200)
        self.assertEqual(self.store.orders["ord_b2c"]["metadata"]["payment_status"], "cancelled")
        self.assertEqual(len(enrolled), 0)

        # 7. PAID -> Moodle B2C + access email + FAK- + invoice email
        status_reply["status"] = "PAID"
        cp1, rp1 = cg.process_comgate_webhook(
            config=self.cfg,
            payload={"merchant": self.cfg.merchant, "secret": self.cfg.secret, "transId": "TX-POL-001", "refId": "ord_b2c"},
            client=client,
            store=self.store,
            enrol_fn=fake_enrol,
            smtp_fn=lambda t, s, b: (emails.append((t, s, b)), {"ok": True})[1],
            zulip_fn=lambda t, b: (zulips.append((t, b)), True)[1],
        )
        self.assertEqual(cp1, 200)
        self.assertTrue(rp1["fulfilled"])
        self.assertFalse(rp1["idempotent"])
        self.assertEqual(len(enrolled), 1)
        self.assertEqual(len(emails), 2)
        self.assertTrue(rp1["doklad_cislo"].startswith("FAK-"))

        # 8. Duplicate PAID webhook -> 200 idempotent, 0 extra Moodle / FAK / emails
        cp2, rp2 = cg.process_comgate_webhook(
            config=self.cfg,
            payload={"merchant": self.cfg.merchant, "secret": self.cfg.secret, "transId": "TX-POL-001", "refId": "ord_b2c"},
            client=client,
            store=self.store,
            enrol_fn=fake_enrol,
            smtp_fn=lambda t, s, b: (emails.append((t, s, b)), {"ok": True})[1],
            zulip_fn=lambda t, b: (zulips.append((t, b)), True)[1],
        )
        self.assertEqual(cp2, 200)
        self.assertTrue(rp2["idempotent"])
        self.assertEqual(len(enrolled), 1)
        self.assertEqual(len(emails), 2)

        # 9. REFUNDED -> marked refunded cleanly
        status_reply["status"] = "REFUNDED"
        cr, rr = cg.process_comgate_webhook(
            config=self.cfg,
            payload={"merchant": self.cfg.merchant, "secret": self.cfg.secret, "transId": "TX-POL-001", "refId": "ord_b2c"},
            client=client,
            store=self.store,
            enrol_fn=fake_enrol,
            smtp_fn=lambda t, s, b: (emails.append((t, s, b)), {"ok": True})[1],
            zulip_fn=lambda t, b: (zulips.append((t, b)), True)[1],
        )
        self.assertEqual(cr, 200)
        self.assertEqual(rr["status"], "REFUNDED")
        self.assertEqual(self.store.transactions["TX-POL-001"]["status"], "REFUNDED")

    def test_b2b_multiseat_and_moodle_retry_queue(self) -> None:
        bd = cg.compute_tax_breakdown([
            {"title": "E2A Elektrotechnik", "handle": "kurz-akad-e2a-elektro", "quantity": 3, "unit_price": "3900"}
        ])
        self.store.orders["ord_b2b"] = {
            "order_id": "ord_b2b",
            "display_id": 301,
            "email": "firma.b2b@polarita.cz",
            "vs": "20260301",
            "currency": "CZK",
            "metadata": {},
            **bd,
        }
        client = cg.ComgateHttpClient(
            opener=_FakeComgateOpener(
                lambda _r, _f: _FakeHttpResp(
                    200,
                    urllib.parse.urlencode({"code": "0", "status": "PAID", "price": "1170000", "curr": "CZK", "refId": "ord_b2b"}).encode("utf-8"),
                )
            )
        )
        emails: list[tuple[str, str, str]] = []
        code, res = cg.process_comgate_webhook(
            config=self.cfg,
            payload={"merchant": self.cfg.merchant, "secret": self.cfg.secret, "transId": "TX-B2B-001", "refId": "ord_b2b"},
            client=client,
            store=self.store,
            smtp_fn=lambda t, s, b: (emails.append((t, s, b)), {"ok": True})[1],
            zulip_fn=lambda _t, _b: True,
        )
        self.assertEqual(code, 200)
        self.assertTrue(res["fulfilled"])
        self.assertEqual(len(self.store.b2b_codes), 3)
        # DB ukládá pouze SHA-256 hash a prefix, nikdy celý tajný kód v emailu
        self.assertTrue(all(len(c["code_hash"]) == 64 for c in self.store.b2b_codes))
        self.assertIn("POL-SEAT-", emails[0][2])

        # Moodle selhání -> retry_pending bez PII v Zulipu -> následný retry uspěje
        zulips: list[tuple[str, str]] = []
        fail_moodle = [True]

        def flaky_enrol(**_kw):
            if fail_moodle[0]:
                raise RuntimeError("Moodle down")
            return {"course_url": "https://akademie.polarita.cz/course/view.php?id=3", "existing_account": True}

        c2 = cg.ComgateHttpClient(
            opener=_FakeComgateOpener(
                lambda _r, _f: _FakeHttpResp(
                    200,
                    urllib.parse.urlencode({"code": "0", "status": "PAID", "price": "149000", "curr": "CZK", "refId": "ord_b2c"}).encode("utf-8"),
                )
            )
        )
        cg.process_comgate_webhook(
            config=self.cfg,
            payload={"merchant": self.cfg.merchant, "secret": self.cfg.secret, "transId": "TX-RETRY-1", "refId": "ord_b2c"},
            client=c2,
            store=self.store,
            enrol_fn=flaky_enrol,
            smtp_fn=lambda t, s, b: (emails.append((t, s, b)), {"ok": True})[1],
            zulip_fn=lambda t, b: (zulips.append((t, b)), True)[1],
        )
        q_row = self.store.get_moodle_queue_entry("ord_b2c", "AKAD-POUCENA")
        self.assertIsNotNone(q_row)
        self.assertEqual(q_row["status"], "retry_pending")
        self.assertNotIn("elektrikar@polarita.cz", zulips[-1][1])

        fail_moodle[0] = False
        retried = cg.retry_moodle_queue(
            self.store,
            enrol_fn=flaky_enrol,
            smtp_fn=lambda t, s, b: (emails.append((t, s, b)), {"ok": True})[1],
            zulip_fn=lambda t, b: (zulips.append((t, b)), True)[1],
        )
        self.assertEqual(retried[0]["status"], "done")
        self.assertEqual(self.store.get_moodle_queue_entry("ord_b2c", "AKAD-POUCENA")["status"], "done")

    def test_http_handler_bounds_and_pty_tty(self) -> None:
        srv = ThreadingHTTPServer(
            ("127.0.0.1", 0),
            cg._make_handler(
                role="webhook",
                store=self.store,
                client=cg.ComgateHttpClient(),
                config_loader=lambda: cg.ComgateConfig(),
            ),
        )
        port = srv.server_address[1]
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            conn.request("GET", "/hooks/payment/comgate")
            r_get = conn.getresponse()
            r_get.read()
            self.assertEqual(r_get.status, 405)

            conn.request("POST", "/unknown", body=b"{}")
            r_404 = conn.getresponse()
            r_404.read()
            self.assertEqual(r_404.status, 404)

            conn.request("POST", "/hooks/payment/comgate", body=b"a" * (cg.MAX_HTTP_BODY_BYTES + 10))
            r_413 = conn.getresponse()
            r_413.read()
            self.assertEqual(r_413.status, 413)
            conn.close()
        finally:
            srv.shutdown()
            srv.server_close()

        master_fd, slave_fd = pty.openpty()
        try:
            with aktivace._TtyIO(os.ttyname(slave_fd)) as tty:
                os.write(master_fd, b"potvrzeno\n")
                self.assertEqual(tty.readline().strip(), "potvrzeno")
                tty.write("OK\n")
                tty.flush()
                buf = b""
                for _ in range(4):
                    buf += os.read(master_fd, 64)
                    if b"OK" in buf:
                        break
                self.assertIn(b"OK", buf)
        finally:
            os.close(slave_fd)
            os.close(master_fd)

    def test_redteam_h1_to_m6_regressions(self) -> None:
        # H1: B2B SMTP selhání -> retry vygeneruje a uloží NOVÉ hashe přes DO UPDATE -> 100% shoda e-mailu s DB
        bd = cg.compute_tax_breakdown([
            {"title": "E2A Elektrotechnik", "handle": "kurz-akad-e2a-elektro", "quantity": 1, "unit_price": "3900"},
            {"title": "E2A Elektrotechnik (2. řádek)", "handle": "kurz-akad-e2a-elektro", "quantity": 1, "unit_price": "3900"},
        ])
        # L1: stejný kurz na 2 řádcích -> sloučeno na qty=2 (B2B)
        self.store.orders["ord_b2b_retry"] = {
            "order_id": "ord_b2b_retry",
            "display_id": 401,
            "email": "b2b-retry@polarita.cz",
            "vs": "20260401",
            "currency": "CZK",
            "metadata": {},
            **bd,
        }
        client_b2b = cg.ComgateHttpClient(
            opener=_FakeComgateOpener(
                lambda _r, _f: _FakeHttpResp(
                    200,
                    urllib.parse.urlencode({"code": "0", "status": "PAID", "price": "780000", "curr": "CZK", "refId": "ord_b2b_retry"}).encode("utf-8"),
                )
            )
        )
        fail_smtp = [True]
        sent_mails: list[tuple[str, str, str]] = []

        def flaky_smtp(to_a, subj, body):
            if fail_smtp[0]:
                raise RuntimeError("SMTP down")
            sent_mails.append((to_a, subj, body))
            return {"ok": True}

        cg.process_comgate_webhook(
            config=self.cfg,
            payload={"merchant": self.cfg.merchant, "secret": self.cfg.secret, "transId": "TX-B2BR-1", "refId": "ord_b2b_retry"},
            client=client_b2b,
            store=self.store,
            smtp_fn=flaky_smtp,
            zulip_fn=lambda _t, _b: True,
        )
        self.assertEqual(self.store.get_moodle_queue_entry("ord_b2b_retry", "AKAD-E2A-ELEKTRO")["status"], "retry_pending")

        fail_smtp[0] = False
        cg.retry_moodle_queue(self.store, smtp_fn=flaky_smtp, zulip_fn=lambda _t, _b: True)
        self.assertEqual(self.store.get_moodle_queue_entry("ord_b2b_retry", "AKAD-E2A-ELEKTRO")["status"], "done")
        # Extrahuj kódy z doručeného B2B emailu a ověř, že 100% sedí na SHA-256 hashe v DB!
        import re as _re
        delivered_codes = _re.findall(r"POL-SEAT-[0-9A-F]{12}", sent_mails[0][2])
        self.assertEqual(len(delivered_codes), 2)
        db_hashes = {c["code_hash"] for c in self.store.b2b_codes if c["order_id"] == "ord_b2b_retry"}
        delivered_hashes = {hashlib.sha256(c.encode("utf-8")).hexdigest() for c in delivered_codes}
        self.assertEqual(db_hashes, delivered_hashes)

        # M3: Pokud selhal SMTP na FAK- doklad při prvním PAID, další PAID webhook doklad bezpečně dopošle
        self.assertIsNone(self.store.invoices["ord_b2b_retry"]["email_sent_at"])
        cg.process_comgate_webhook(
            config=self.cfg,
            payload={"merchant": self.cfg.merchant, "secret": self.cfg.secret, "transId": "TX-B2BR-1", "refId": "ord_b2b_retry"},
            client=client_b2b,
            store=self.store,
            smtp_fn=flaky_smtp,
            zulip_fn=lambda _t, _b: True,
        )
        self.assertIsNotNone(self.store.invoices["ord_b2b_retry"]["email_sent_at"])
        self.assertTrue(any("Daňový doklad" in m[1] for m in sent_mails))

        # H2: Zrušená i uhrazená objednávka musí být odmítnuta s 409
        self.store.orders["ord_canceled"] = dict(self.store.orders["ord_b2c"], order_id="ord_canceled", order_status="canceled")
        c_canc, r_canc = cg.create_comgate_payment(config=self.cfg, client=client_b2b, store=self.store, order_id="ord_canceled")
        self.assertEqual(c_canc, 409)
        self.assertEqual(r_canc["status"], "ORDER_NOT_PAYABLE")

        c_paid, r_paid = cg.create_comgate_payment(config=self.cfg, client=client_b2b, store=self.store, order_id="ord_b2b_retry")
        self.assertEqual(c_paid, 409)
        self.assertEqual(r_paid["status"], "ORDER_ALREADY_PAID")

        # H3: Chybějící curr nebo refId v /v1.0/status nesmí projít (fail-closed 409 MISMATCH)
        c_missing_curr = cg.ComgateHttpClient(
            opener=_FakeComgateOpener(lambda _r, _f: _FakeHttpResp(200, b"code=0&status=PAID&price=149000"))
        )
        cm_code, _ = cg.process_comgate_webhook(
            config=self.cfg,
            payload={"merchant": self.cfg.merchant, "secret": self.cfg.secret, "transId": "TX-MISS-1", "refId": "ord_b2c"},
            client=c_missing_curr,
            store=self.store,
            zulip_fn=lambda _t, _b: True,
        )
        self.assertEqual(cm_code, 409)

        # H4: Opožděný CANCELLED po PAID nepřepíše PAID transakci
        c_late_canc = cg.ComgateHttpClient(
            opener=_FakeComgateOpener(
                lambda _r, _f: _FakeHttpResp(200, b"code=0&status=CANCELLED&price=780000&curr=CZK&refId=ord_b2b_retry")
            )
        )
        cl_code, cl_res = cg.process_comgate_webhook(
            config=self.cfg,
            payload={"merchant": self.cfg.merchant, "secret": self.cfg.secret, "transId": "TX-B2BR-1", "refId": "ord_b2b_retry"},
            client=c_late_canc,
            store=self.store,
            zulip_fn=lambda _t, _b: True,
        )
        self.assertEqual(cl_code, 200)
        self.assertTrue(cl_res["idempotent"])
        self.assertEqual(self.store.get_transaction("TX-B2BR-1")["status"], "PAID")

        # M1: Phishing redirect z /v1.0/create musí selhat s 502 SECURITY_ERROR
        c_evil_redir = cg.ComgateHttpClient(
            opener=_FakeComgateOpener(lambda _r, _f: _FakeHttpResp(200, b"code=0&transId=TX-EVIL-1&redirect=https%3A%2F%2Fevil.attacker.tld%2Fphish"))
        )
        ce_code, ce_res = cg.create_comgate_payment(config=self.cfg, client=c_evil_redir, store=self.store, order_id="ord_b2c")
        self.assertEqual(ce_code, 502)
        self.assertEqual(ce_res["status"], "SECURITY_ERROR")

        # M4: Druhý PAID webhook s jiným transId pro stejnou objednávku nepřepíše paid_at a vrátí duplicate_trans_id=True
        c_dup_tx = cg.ComgateHttpClient(
            opener=_FakeComgateOpener(
                lambda _r, _f: _FakeHttpResp(200, b"code=0&status=PAID&price=780000&curr=CZK&refId=ord_b2b_retry")
            )
        )
        cd_code, cd_res = cg.process_comgate_webhook(
            config=self.cfg,
            payload={"merchant": self.cfg.merchant, "secret": self.cfg.secret, "transId": "TX-B2BR-SECOND", "refId": "ord_b2b_retry"},
            client=c_dup_tx,
            store=self.store,
            zulip_fn=lambda _t, _b: True,
        )
        self.assertEqual(cd_code, 200)
        self.assertTrue(cd_res["idempotent"])
        self.assertTrue(cd_res["duplicate_trans_id"])

        # M6: Per-line DPH (12 % vs 21 %)
        bd12 = cg.compute_tax_breakdown([
            {"title": "Kniha", "handle": "kniha", "quantity": 1, "unit_price_halere": 11200, "vat_rate_pct": "12"},
        ])
        self.assertEqual(bd12["subtotal_halere"], 10000)
        self.assertEqual(bd12["vat_halere"], 1200)


if __name__ == "__main__":
    unittest.main()
