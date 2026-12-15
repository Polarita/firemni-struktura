#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Komplexní regresní a integrační testy Vlny I-1 (příprava po auditu 5.3).

Pokrývá všech 6 P1 nálezů z kapitol 05 a 06 auditu Polarita-audit-5.3-2026-12-14.pdf:
1. PG 18.7 enum `order_status_enum` v `polarita_info_posta.py` (přetypování `::text` před
   `COALESCE`/`LOWER`/`UPPER`, ověřeno na izolovaném schématu skutečného PG 18.7:
   splátky 500 + 990 Kč v obou pořadích i souběžně, přeplatek, storno, smazaný kurz,
   opakování po výpadku SMTP a dopárování po samostatném bankovním potvrzení).
2. Společné čtení částky a měny z položky transakce ČS avíza (`500,00 EUR` vs zůstatek
   `2 300,00 Kč` / poplatek `15,00 Kč`, rozporná částka/měna -> ruční kontrola 3601).
3. Oddělení stavu `account_created`, `enrolment_done` a `access_email_delivered`,
   výběr pouze aktivních (`deleted_at IS NULL`, `quantity > 0`) položek a fronta
   `awaiting_bank_settlement` v `polarita_cs_unmatched_aviza` + `confirm_bank_settlement`.
4. Přísný validátor fáze SMTP DATA v `akademie_zapis.py` (RFC 5321 Section 4.1.1.4):
   odmítnutí `250` z předchozích fází `HELO`/`EHLO`/`MAIL FROM`/`RCPT TO`.
5. Chybějící částka nebo měna po obnovení objednávky v `nakup.js` (původní i čistý profil):
   žádné převzetí z `localStorage`, žádný QR, žádné ruční platební údaje, žádné `0 Kč`,
   tlačítko `#znovu-overit-platbu`.
6. Kolize historického VS a rozpor dvou VS polí uvnitř jedné objednávky (`vs-evidence.ts`,
   `middlewares.ts`, `route.ts`, `nakup.js`, `tisk.py` včetně `<VariableSymbol>` v ISDOC XML).
"""

from __future__ import annotations

import ast
from concurrent.futures import ThreadPoolExecutor
from email.message import EmailMessage
import io
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
WEB_DIR = ROOT / "nasazeni" / "test" / "web"
MEDUSA_DIR = ROOT / "nasazeni" / "test" / "medusa"
FINANCE_DIR = ROOT / "nasazeni" / "test" / "finance"
PROD_DIR = ROOT / "nasazeni" / "produkce"
NASTROJE_DIR = ROOT / "nastroje"

NAKUP_JS = WEB_DIR / "public" / "obchod" / "nakup.js"
OBCHOD_ASTRO = WEB_DIR / "src" / "pages" / "obchod.astro"
VS_EVIDENCE_TS = MEDUSA_DIR / "src" / "lib" / "vs-evidence.ts"
MIDDLEWARES_TS = MEDUSA_DIR / "src" / "api" / "middlewares.ts"
ROUTE_TS = MEDUSA_DIR / "src" / "api" / "store" / "polarita-vs" / "route.ts"
INFO_POSTA_PY = PROD_DIR / "polarita_info_posta.py"
AKADEMIE_ZAPIS_PY = PROD_DIR / "akademie_zapis.py"
TISK_PY = FINANCE_DIR / "tisk.py"
PUBLIKACE_PY = FINANCE_DIR / "publikace.py"

for _p in (str(FINANCE_DIR), str(PROD_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import akademie_zapis  # noqa: E402
import isdoc  # noqa: E402
import polarita_info_posta as info_posta  # noqa: E402
import publikace  # noqa: E402
import tisk  # noqa: E402


HQ_NODE_BIN = "/srv/polarita/infra/medusa-test/distribuce/node-v26.13.1-linux-x64/bin/node"


def _find_local_node() -> str | None:
    found = shutil.which("node")
    if found:
        return found
    for candidate in (
        Path(HQ_NODE_BIN),
        Path("/srv/polarita/infra/paperclip-test/distribuce/node-v24.22.3-linux-x64/bin/node"),
    ):
        if candidate.is_file():
            return str(candidate)
    return None


def _pg_cmd_prefix(database: str = "db_eshop") -> list[str]:
    if Path("/usr/local/lib/polarita-portal/polarita_info_posta.py").is_file():
        return [
            "incus", "exec", "-T", "postgres-test", "--",
            "runuser", "-u", "postgres", "--",
            "psql", "-XqAt", "-v", "ON_ERROR_STOP=1", "-d", database,
        ]
    return [
        "sudo", "-n", "incus", "exec", "-T", "--project", "polarita", "polarita-hq", "--",
        "incus", "exec", "-T", "postgres-test", "--",
        "runuser", "-u", "postgres", "--",
        "psql", "-XqAt", "-v", "ON_ERROR_STOP=1", "-d", database,
    ]


def _can_reach_live_pg(database: str = "db_eshop") -> bool:
    if os.environ.get("POLARITA_SKIP_LIVE_PG") == "1":
        return False
    try:
        done = subprocess.run(
            _pg_cmd_prefix(database) + ["-c", "SELECT 1;"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=25,
        )
        return done.returncode == 0 and done.stdout.strip() == "1"
    except Exception:
        return False


def _can_reach_hq_node() -> bool:
    if os.environ.get("POLARITA_SKIP_LIVE_PG") == "1":
        return False
    try:
        done = subprocess.run(
            ["sudo", "-n", "incus", "exec", "-T", "--project", "polarita", "polarita-hq", "--", HQ_NODE_BIN, "-v"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=15,
        )
        return done.returncode == 0 and done.stdout.strip().startswith("v")
    except Exception:
        return False


LOCAL_NODE = _find_local_node()


def _run_node_script(script: str, files: dict[str, Path]) -> subprocess.CompletedProcess[str]:
    """Spustí Node.js test lokálně (pokud je `node` k dispozici) nebo přes `polarita-hq` Node 26.13.1."""
    payload = {k: p.read_text(encoding="utf-8") for k, p in files.items()}
    if LOCAL_NODE is not None:
        return subprocess.run(
            [LOCAL_NODE, "-e", script],
            input=json.dumps(payload),
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
    return subprocess.run(
        ["sudo", "-n", "incus", "exec", "-T", "--project", "polarita", "polarita-hq", "--", HQ_NODE_BIN, "-e", script],
        input=json.dumps(payload),
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )


def _make_raw_cs_email(
    *,
    subject: str,
    body: str,
    message_id: str,
    imap_uid: int,
    sender: str = "George Business <info@csas.cz>",
    auth_results: str = "mx.polarita.cz; dkim=pass header.d=csas.cz; spf=pass smtp.mailfrom=info@csas.cz",
) -> tuple[bytes, info_posta.ParsedEmailMessage]:
    msg = EmailMessage()
    msg["From"] = sender
    msg["To"] = "info@polarita.cz"
    msg["Subject"] = subject
    msg["Date"] = "Mon, 14 Dec 2026 15:00:00 +0100"
    msg["Message-ID"] = message_id
    if auth_results:
        msg["Authentication-Results"] = auth_results
    msg.set_content(body, subtype="plain", charset="utf-8")
    raw = msg.as_bytes()
    return raw, info_posta.parse_rfc822_email(raw, imap_uid=imap_uid)


def _make_standard_cs_avizo(
    *,
    amount_line: str,
    vs: str,
    tx_id: str,
    message_id: str,
    imap_uid: int,
    extra_lines: str = "",
    bank_confirmed: bool = False,
) -> tuple[bytes, info_posta.ParsedCsPaymentAvizo]:
    body = (
        "Dobrý den,\n"
        "na váš účet 6359094389/0800 (CZ55 0800 0000 0063 5909 4389) byla připsána příchozí platba.\n"
        f"{amount_line}\n"
        f"Variabilní symbol: {vs}\n"
        "Datum zaúčtování: 14.12.2026\n"
        "Protiúčet: 19-123456789/0100\n"
        "Název protistrany: Jan Testovací\n"
        f"ID transakce: {tx_id}\n"
        f"{extra_lines}"
    )
    raw, parsed = _make_raw_cs_email(
        subject=f"Česká spořitelna — Avízo o příchozí platbě 6359094389/0800 ({tx_id})",
        body=body,
        message_id=message_id,
        imap_uid=imap_uid,
    )
    avizo = info_posta.parse_cs_payment_avizo(parsed)
    assert avizo is not None, f"Avízo {tx_id} se nepodařilo naparsovat."
    if bank_confirmed:
        avizo = info_posta.ParsedCsPaymentAvizo.from_dict({
            **avizo.to_dict(),
            "bank_settlement_confirmed": True,
            "settlement_source": "bank_api_confirmed",
        })
    return raw, avizo


class _FakeImap:
    def __init__(self, messages: dict[int, bytes]) -> None:
        self._messages = dict(messages)

    def login(self, _u: str, _p: str) -> tuple[str, list[bytes]]:
        return "OK", [b"Logged in"]

    def select(self, _m: str, readonly: bool = False) -> tuple[str, list[bytes]]:
        del readonly
        return "OK", [str(len(self._messages)).encode("ascii")]

    def uid(self, cmd: str, *args: str) -> tuple[str, list]:
        c = cmd.upper()
        if c == "SEARCH":
            return "OK", [" ".join(str(u) for u in sorted(self._messages)).encode("ascii")]
        if c == "FETCH":
            items: list = []
            for u in [int(x) for x in args[0].split(",") if x.strip().isdigit()]:
                raw = self._messages.get(u)
                if raw is None:
                    continue
                hdr = f'{u} (UID {u} INTERNALDATE "14-Dec-2026 15:00:00 +0100" BODY[] {{{len(raw)}}})'.encode("ascii")
                items.append((hdr, raw))
                items.append(b")")
            return "OK", items
        raise AssertionError(f"Unexpected IMAP cmd: {cmd}")

    def logout(self) -> tuple[str, list[bytes]]:
        return "BYE", [b"Bye"]


def _ok_smtp_delivery(mail_payload: dict[str, object]) -> dict[str, object]:
    return {
        "ok": True,
        "sent": True,
        "accepted": True,
        "delivered": True,
        "transport_confirmed": True,
        "data_completed": True,
        "smtp_phase": "DATA",
        "transport": "forpsi_smtp_ssl",
        "accepted_recipients": [mail_payload["to"]],
        "refused_recipients": [],
        "smtp_code": 250,
        "smtp_response": "DATA\r\n354 End data with <CR><LF>.<CR><LF>\r\n250 2.0.0 OK: queued as 501",
        "message_id": f"<ok-{mail_payload['order_ref']}@polarita.cz>",
    }


class TestPoint2AmountAndCurrencyTogether(unittest.TestCase):
    """Bod 2: Částka + měna vždy společně z položky transakce, ignorování zůstatku/poplatku, rozpor -> 3601."""

    def test_eur_incoming_ignores_czk_balance_and_fee_and_routes_currency_mismatch(self) -> None:
        _, parsed = _make_raw_cs_email(
            subject="Česká spořitelna — Příchozí platba na účet 6359094389/0800",
            body=(
                "Dobrý den,\n"
                "na váš účet 6359094389/0800 byla připsána příchozí platba.\n"
                "Částka: +500,00 EUR\n"
                "Poplatek: 15,00 Kč\n"
                "Aktuální zůstatek: 2 300,00 Kč\n"
                "Disponibilní zůstatek: 2 285,00 Kč\n"
                "Variabilní symbol: 99401\n"
                "Datum zaúčtování: 14.12.2026\n"
                "ID transakce: TX-EUR-500-BAL-2300\n"
            ),
            message_id="<eur-500-bal@csas.cz>",
            imap_uid=5401,
        )
        avizo = info_posta.parse_cs_payment_avizo(parsed)
        self.assertIsNotNone(avizo)
        assert avizo is not None
        self.assertEqual(avizo.amount_hellers, 50000)
        self.assertEqual(avizo.amount_czk, 500.0)
        self.assertEqual(avizo.currency, "EUR")
        self.assertFalse(avizo.amount_conflict)

        # Proti CZK objednávce MUSÍ skončit currency_mismatch_manual_review (3601) s 0 Kč připsanými!
        store = info_posta.InMemoryOrderPaymentStore([
            {"id": "ord_czk_99401", "display_id": 99401, "variable_symbol": "99401", "total": 1490, "currency_code": "czk", "email": "czk@priklad.cz"}
        ])
        av_bank = info_posta.ParsedCsPaymentAvizo.from_dict({**avizo.to_dict(), "bank_settlement_confirmed": True})
        res = info_posta.pair_cs_payment_avizo(av_bank, order_store=store, enrol_callback=lambda *_: {"enrolled": True})
        self.assertEqual(res["status"], "currency_mismatch_manual_review")
        self.assertTrue(res["currency_mismatch"])
        self.assertEqual(res["avizo_currency"], "EUR")
        self.assertEqual(res["order_currency"], "CZK")
        self.assertEqual(res["target_agent_id"], "3601")
        self.assertEqual(store.orders["ord_czk_99401"]["paid_total"], 0.0)

    def test_inline_fee_and_balance_ignored_and_transaction_labels_supported(self) -> None:
        for idx, line in enumerate((
            "Připsáno: 1 490,00 Kč | Zůstatek: 25 000,00 Kč | Poplatek: 15,00 Kč",
            "Kredit: +1.490,00 Kč; Disponibilní zůstatek: 9 999,00 Kč",
            "Příjem: 1,490.00 CZK (Poplatek: 0,00 Kč)",
        )):
            _, av = _make_standard_cs_avizo(
                amount_line=line,
                vs="99402",
                tx_id=f"TX-LBL-{idx}",
                message_id=f"<lbl-{idx}@csas.cz>",
                imap_uid=5410 + idx,
            )
            self.assertEqual(av.amount_hellers, 149000, line)
            self.assertEqual(av.currency, "CZK", line)
            self.assertFalse(av.amount_conflict, line)

    def test_conflicting_amounts_or_currencies_in_body_routed_to_3601(self) -> None:
        _, parsed = _make_raw_cs_email(
            subject="Česká spořitelna — Avízo o příchozí platbě 6359094389/0800",
            body=(
                "Na účet 6359094389/0800 byla připsána platba.\n"
                "Částka: 500,00 EUR\n"
                "Připsáno: 12 500,00 Kč\n"
                "Variabilní symbol: 99403\n"
                "Datum zaúčtování: 14.12.2026\n"
                "ID transakce: TX-CONFLICT-EUR-CZK\n"
            ),
            message_id="<conflict-body@csas.cz>",
            imap_uid=5420,
        )
        avizo = info_posta.parse_cs_payment_avizo(parsed)
        self.assertIsNotNone(avizo)
        assert avizo is not None
        self.assertTrue(avizo.amount_conflict)
        self.assertIn("Rozporná částka", avizo.amount_conflict_reason)

        store = info_posta.InMemoryOrderPaymentStore([
            {"id": "ord_conf_99403", "display_id": 99403, "variable_symbol": "99403", "total": 1490, "currency_code": "czk", "email": "c@priklad.cz"}
        ])
        av_bank = info_posta.ParsedCsPaymentAvizo.from_dict({**avizo.to_dict(), "bank_settlement_confirmed": True})
        res = info_posta.pair_cs_payment_avizo(av_bank, order_store=store, enrol_callback=lambda *_: {"enrolled": True})
        self.assertEqual(res["status"], "amount_conflict_manual_review")
        self.assertTrue(res["amount_conflict"])
        self.assertTrue(res["manual_review_required"])
        self.assertEqual(res["target_agent_id"], "3601")
        self.assertEqual(store.orders["ord_conf_99403"]["paid_total"], 0.0)


class TestPoint3EnrolmentStateDeletedItemsAndAwaitingBank(unittest.TestCase):
    """Bod 3: Smazaný kurz ignorován, SMTP výpadek odděleně evidován, awaiting_bank_settlement dopárovatelné."""

    def test_deleted_or_zero_qty_course_item_ignored_on_goods_order(self) -> None:
        order = {
            "id": "ord_goods_del_course",
            "display_id": 99410,
            "variable_symbol": "99410",
            "total": 1200,
            "email": "zbozi@priklad.cz",
            "items": [
                {"variant_sku": "AKAD-POUCENA", "title": "Smazaný kurz", "quantity": 1, "deleted_at": "2026-12-14T10:00:00Z"},
                {"variant_sku": "AKAD-E2A-ELEKTRO", "title": "Nulové množství", "quantity": 0, "deleted_at": None},
                {"variant_sku": "KABEL-CYKY-3X15", "title": "Kabel CYKY 3x1,5", "quantity": 1, "deleted_at": None},
            ],
        }
        self.assertEqual(info_posta._extract_order_course_skus(order), [])
        store = info_posta.InMemoryOrderPaymentStore([order])
        _, av = _make_standard_cs_avizo(
            amount_line="Částka: +1 200,00 Kč",
            vs="99410",
            tx_id="TX-GOODS-DEL-1",
            message_id="<goods-del-1@csas.cz>",
            imap_uid=5430,
            bank_confirmed=True,
        )
        enrol_calls: list[str] = []
        res = info_posta.pair_cs_payment_avizo(
            av,
            order_store=store,
            enrol_callback=lambda o, a, p: enrol_calls.append(o["id"]) or {"enrolled": True},
        )
        self.assertEqual(res["status"], "paired_full")
        self.assertEqual(res["enrolment_status"], "not_applicable")
        self.assertEqual(enrol_calls, [])

    def test_smtp_outage_on_new_account_retry_delivers_reset_email_and_never_lies_with_zero_sent(self) -> None:
        store = info_posta.InMemoryOrderPaymentStore([
            {
                "id": "ord_smtp_retry",
                "display_id": 99411,
                "variable_symbol": "99411",
                "total": 1490,
                "email": "novy.student@priklad.cz",
                "name": "Nový Student",
                "items": [{"variant_sku": "AKAD-POUCENA", "title": "Školení osob poučených", "quantity": 1}],
            }
        ])
        _, av = _make_standard_cs_avizo(
            amount_line="Částka: +1 490,00 Kč",
            vs="99411",
            tx_id="TX-SMTP-RETRY-1",
            message_id="<smtp-retry-1@csas.cz>",
            imap_uid=5431,
            bank_confirmed=True,
        )
        moodle_users: set[str] = set()
        sent_emails: list[dict[str, object]] = []
        secret_pwd = "DocasneHeslo#54!"

        def stateful_moodle(_container: str, payload: dict[str, object]) -> dict[str, object]:
            email_addr = str(payload["email"])
            is_new = email_addr not in moodle_users
            moodle_users.add(email_addr)
            out: dict[str, object] = {
                "enrolled": True,
                "created_user": is_new,
                "username": email_addr,
                "email": email_addr,
                "course_shortname": payload["course"],
                "course_url": "https://akademie.polarita.cz/course/view.php?id=2",
            }
            if is_new:
                out["temp_password"] = secret_pwd
            return out

        # 1. Běh: účet vznikne v Moodle, ale SMTP spadne (550).
        r1 = info_posta.pair_cs_payment_avizo(
            av,
            order_store=store,
            enrol_callback=lambda o, a, p: info_posta.enrol_paid_order_in_moodle(
                o, a, p,
                executor=stateful_moodle,
                email_sender=lambda _m: {"ok": False, "sent": False, "smtp_code": 550, "smtp_response": "550 Outage"},
            ),
        )
        self.assertEqual(r1["status"], "enrolment_failed")
        self.assertTrue(r1["retry_required"])
        self.assertTrue(r1["account_created"])
        self.assertTrue(r1["enrolment_done"])
        self.assertFalse(r1["access_email_delivered"])
        self.assertNotIn(secret_pwd, json.dumps(r1, ensure_ascii=False))
        meta_after_1 = store.orders["ord_smtp_retry"]["metadata"]
        self.assertTrue(meta_after_1["cs_account_created"])
        self.assertTrue(meta_after_1["cs_enrolment_done"])
        self.assertFalse(meta_after_1["cs_access_email_delivered"])
        self.assertFalse(store.orders["ord_smtp_retry"]["enrolled"])

        # 2. Běh bez dostupného SMTP přepravce (smtp_env_file neexistuje) -> NESMÍ vrátit ověřený e-mail při 0 zprávách!
        missing_env = Path(tempfile.gettempdir()) / f"neexistuje-{secrets.token_hex(6)}.env"
        r2_no_smtp = info_posta.pair_cs_payment_avizo(
            av,
            order_store=store,
            enrol_callback=lambda o, a, p: info_posta.enrol_paid_order_in_moodle(
                o, a, p,
                executor=stateful_moodle,
                email_sender=None,
                smtp_env_file=missing_env,
            ),
        )
        self.assertEqual(r2_no_smtp["status"], "enrolment_failed")
        self.assertTrue(r2_no_smtp["retry_required"])
        self.assertFalse(r2_no_smtp["access_email_delivered"])
        self.assertEqual(len(sent_emails), 0)
        self.assertFalse(store.orders["ord_smtp_retry"]["enrolled"])

        # 3. Běh po obnovení SMTP: Moodle vrací created_user=False, ale díky cs_account_created=True & cs_access_email_delivered=False
        #    odešle přístupový/resetovací e-mail s odkazem na nastavení hesla a označí objednávku jako dokončenou!
        def ok_sender(mail: dict[str, object]) -> dict[str, object]:
            sent_emails.append(dict(mail))
            return _ok_smtp_delivery(mail)

        r3 = info_posta.pair_cs_payment_avizo(
            av,
            order_store=store,
            enrol_callback=lambda o, a, p: info_posta.enrol_paid_order_in_moodle(
                o, a, p,
                executor=stateful_moodle,
                email_sender=ok_sender,
            ),
        )
        self.assertEqual(r3["status"], "paired_full")
        self.assertTrue(r3["enrolment_completed"])
        self.assertTrue(r3["access_email_relay_accepted"])
        self.assertFalse(r3["access_email_delivered"])
        self.assertEqual(r3["access_email_delivery_stage"], "relay_accepted_data_250")
        self.assertEqual(len(sent_emails), 1)
        self.assertFalse(sent_emails[0]["existing_account"])
        self.assertIn("forgot_password.php", str(sent_emails[0]["body"]))
        self.assertTrue(store.orders["ord_smtp_retry"]["enrolled"])
        self.assertTrue(store.orders["ord_smtp_retry"]["metadata"]["cs_access_email_relay_accepted"])
        self.assertFalse(store.orders["ord_smtp_retry"]["metadata"]["cs_access_email_delivered"])
        self.assertEqual(store.orders["ord_smtp_retry"]["metadata"]["cs_access_email_delivery_stage"], "relay_accepted_data_250")

        # 4. Opakovaný běh -> idempotentní duplikát, 0 dalších e-mailů!
        r4 = info_posta.pair_cs_payment_avizo(
            av,
            order_store=store,
            enrol_callback=lambda o, a, p: info_posta.enrol_paid_order_in_moodle(
                o, a, p,
                executor=stateful_moodle,
                email_sender=ok_sender,
            ),
        )
        self.assertEqual(r4["status"], "duplicate")
        self.assertEqual(len(sent_emails), 1)

    def test_verified_email_without_bank_settlement_queued_and_paired_after_confirmation(self) -> None:
        raw_email, _ = _make_standard_cs_avizo(
            amount_line="Částka: +1 490,00 Kč",
            vs="99412",
            tx_id="TX-AWAIT-BANK-1",
            message_id="<await-bank-1@csas.cz>",
            imap_uid=5432,
            bank_confirmed=False,
        )
        store = info_posta.InMemoryOrderPaymentStore([
            {
                "id": "ord_await_99412",
                "display_id": 99412,
                "variable_symbol": "99412",
                "total": 1490,
                "email": "banka@priklad.cz",
                "items": [{"variant_sku": "AKAD-POUCENA", "quantity": 1}],
            }
        ])
        backend = info_posta.InMemoryInfoPostaBackend()
        cfg = info_posta.ForpsiMailConfig(user="info@polarita.cz", password="dummy-test-password")
        enrol_calls: list[str] = []
        on_enrol = lambda o, a, p: enrol_calls.append(o["id"]) or {"enrolled": True}

        # 1. Běh: ověřený e-mail (DKIM+SPF+tx_id) bez bankovního potvrzení -> nezaúčtuje, uloží do fronty awaiting_bank_settlement!
        rep1 = info_posta.sync_info_mailbox(
            config=cfg,
            backend=backend,
            enable_ocr=False,
            imap_factory=lambda *_a, **_kw: _FakeImap({5432: raw_email}),
            payment_store=store,
            enrol_callback=on_enrol,
            require_bank_settlement=True,
        )
        self.assertTrue(rep1["ok"])
        self.assertEqual(rep1["cs_payments"]["awaiting_bank_settlement_confirmation"], 1)
        self.assertEqual(store.orders["ord_await_99412"]["paid_total"], 0.0)
        self.assertEqual(enrol_calls, [])
        self.assertEqual(len(store.list_awaiting_bank_settlement_aviza()), 1)
        self.assertEqual(store.list_awaiting_bank_settlement_aviza()[0].tx_id, "TX-AWAIT-BANK-1")

        # 2. Běh bez bankovního potvrzení (UID už uloženo) -> stále čeká, 0 zaúčtováno!
        rep2 = info_posta.sync_info_mailbox(
            config=cfg,
            backend=backend,
            enable_ocr=False,
            imap_factory=lambda *_a, **_kw: _FakeImap({5432: raw_email}),
            payment_store=store,
            enrol_callback=on_enrol,
            require_bank_settlement=True,
        )
        self.assertEqual(rep2["fetched_new"], 0)
        self.assertEqual(store.orders["ord_await_99412"]["paid_total"], 0.0)
        self.assertEqual(len(store.list_awaiting_bank_settlement_aviza()), 1)

        # 3. Samostatné potvrzení z banky -> confirm_bank_settlement + reprocess_pending_unmatched_aviza -> spárováno!
        conf = info_posta.confirm_bank_settlement("TX-AWAIT-BANK-1", order_store=store, auto_reprocess=False)
        self.assertTrue(conf["ok"])
        self.assertTrue(conf["confirmed"])
        self.assertEqual(len(store.list_awaiting_bank_settlement_aviza()), 0)
        self.assertEqual(len(store.list_pending_unmatched_aviza()), 1)

        reproc = info_posta.reprocess_pending_unmatched_aviza(
            order_store=store,
            enrol_callback=on_enrol,
            require_bank_settlement=True,
        )
        self.assertEqual(reproc["resolved"], 1)
        self.assertEqual(reproc["remaining"], 0)
        self.assertEqual(store.orders["ord_await_99412"]["paid_total"], 1490.0)
        self.assertEqual(store.orders["ord_await_99412"]["payment_status"], "paid")
        self.assertEqual(enrol_calls, ["ord_await_99412"])


class TestPoint4SmtpDataPhaseValidator(unittest.TestCase):
    """Bod 4: Přísný RFC 5321 Section 4.1.1.4 validátor fáze SMTP DATA v `akademie_zapis.py`."""

    def _base_res(self, **overrides: object) -> dict[str, object]:
        d: dict[str, object] = {
            "ok": True,
            "sent": True,
            "accepted": True,
            "delivered": True,
            "transport_confirmed": True,
            "transport": "custom_smtp_tls",
            "accepted_recipients": ["student@priklad.cz"],
            "refused_recipients": [],
            "smtp_response": "250 2.0.0 OK",
            "message_id": "<smtp-54@polarita.cz>",
        }
        d.update(overrides)
        return d

    def test_rejects_pre_data_helo_ehlo_mail_from_rcpt_to_acceptances(self) -> None:
        rejected = [
            ("phase_helo", self._base_res(smtp_phase="HELO", smtp_response="250 OK")),
            ("phase_ehlo", self._base_res(smtp_phase="EHLO", smtp_response="250 OK")),
            ("phase_mail_from", self._base_res(smtp_phase="MAIL FROM", smtp_response="250 OK")),
            ("phase_rcpt_to", self._base_res(smtp_phase="RCPT TO", smtp_response="250 OK")),
            ("data_completed_false", self._base_res(data_completed=False, smtp_response="250 OK")),
            ("text_helo_greeting", self._base_res(smtp_response="250 mail.forpsi.com Hello polarita.cz")),
            ("text_ehlo_caps", self._base_res(smtp_response="250-mail.forpsi.com\r\n250-PIPELINING\r\n250 SIZE 52428800")),
            ("text_mail_from_210", self._base_res(smtp_response="250 2.1.0 Sender OK")),
            ("text_rcpt_to_215", self._base_res(smtp_response="250 2.1.5 Recipient OK")),
            ("stacked_250_no_354", self._base_res(smtp_response="250 OK\r\n250 OK")),
            (
                "transcript_stopped_at_rcpt",
                self._base_res(
                    smtp_response=(
                        "220 mail.forpsi.com ESMTP\r\n"
                        "EHLO polarita.cz\r\n"
                        "250-mail.forpsi.com\r\n"
                        "250 PIPELINING\r\n"
                        "MAIL FROM:<info@polarita.cz>\r\n"
                        "250 2.1.0 OK\r\n"
                        "RCPT TO:<student@priklad.cz>\r\n"
                        "250 2.1.5 OK"
                    )
                ),
            ),
            (
                "transcript_data_without_final_250",
                self._base_res(smtp_response="DATA\r\n354 End data with <CR><LF>.<CR><LF>"),
            ),
            (
                "transcript_field_stopped_at_helo",
                self._base_res(
                    smtp_response="250 OK",
                    smtp_transcript=["220 mx ESMTP", "HELO polarita.cz", "250 mx"],
                ),
            ),
            (
                "transcript_data_then_550",
                self._base_res(smtp_response="DATA\r\n354 Go ahead\r\n550 5.7.1 Rejected"),
            ),
        ]
        for label, payload in rejected:
            with self.subTest(case=label):
                out = akademie_zapis.classify_mail_delivery_result(payload, expected_recipient="student@priklad.cz")
                self.assertFalse(out["ok"], f"{label} nesmí projít: {out}")
                self.assertFalse(out["sent"], f"{label} nesmí hlásit sent=True")

    def test_accepts_completed_data_phase_transcripts_and_replies(self) -> None:
        accepted = [
            (
                "full_transcript_with_data_354_250",
                self._base_res(
                    smtp_phase="DATA",
                    data_completed=True,
                    smtp_response=(
                        "220 mail.forpsi.com ESMTP\r\n"
                        "EHLO polarita.cz\r\n"
                        "250-mail.forpsi.com\r\n"
                        "250 PIPELINING\r\n"
                        "MAIL FROM:<info@polarita.cz>\r\n"
                        "250 2.1.0 OK\r\n"
                        "RCPT TO:<student@priklad.cz>\r\n"
                        "250 2.1.5 OK\r\n"
                        "DATA\r\n"
                        "354 End data with <CR><LF>.<CR><LF>\r\n"
                        "250 2.0.0 Ok: queued as 501"
                    ),
                ),
            ),
            (
                "data_354_and_multiline_250",
                self._base_res(
                    smtp_response="354 Start mail input\r\n250-Accepted\r\n250 2.0.0 OK: queued as 501"
                ),
            ),
            (
                "clean_250_with_valid_transcript_field",
                self._base_res(
                    smtp_phase="DATA",
                    smtp_response="250 2.0.0 OK: queued as 501",
                    smtp_transcript=[
                        "EHLO polarita.cz",
                        "250-mail.forpsi.com",
                        "250 PIPELINING",
                        "MAIL FROM:<info@polarita.cz>",
                        "250 2.1.0 OK",
                        "RCPT TO:<student@priklad.cz>",
                        "250 2.1.5 OK",
                        "DATA",
                        "354 End data",
                        "250 2.0.0 OK: queued as 501",
                    ],
                ),
            ),
        ]
        for label, payload in accepted:
            with self.subTest(case=label):
                out = akademie_zapis.classify_mail_delivery_result(payload, expected_recipient="student@priklad.cz")
                self.assertTrue(out["ok"], f"{label} musí projít: {out}")
                self.assertTrue(out["sent"])
                self.assertEqual(out["smtp_code"], 250)

    def test_forpsi_smtp_sender_requires_data_phase_250_when_client_exposes_data(self) -> None:
        class FakeSmtpSkippingData:
            def login(self, _u: str, _p: str) -> None:
                pass

            def data(self, _msg: bytes) -> tuple[int, bytes]:
                return 250, b"2.0.0 OK"

            def send_message(self, _msg: object) -> dict[str, object]:
                # Simuluje vadného klienta, který se zastaví po RCPT a vůbec nezavolá DATA!
                return {}

            def quit(self) -> None:
                pass

        with tempfile.TemporaryDirectory() as tmp:
            env_file = Path(tmp) / "smtp.env"
            env_file.write_text(
                "FORPSI_MAIL_USER=info@polarita.cz\n"
                "FORPSI_MAIL_PASS=test-heslo\n"
                "FORPSI_SMTP_HOST=smtp.forpsi.com\n"
                "FORPSI_SMTP_PORT=465\n",
                encoding="utf-8",
            )
            sender = akademie_zapis.build_forpsi_smtp_sender(
                env_file=env_file,
                environ={},
                smtp_factory=lambda *_a, **_kw: FakeSmtpSkippingData(),
            )
            with self.assertRaises(akademie_zapis.SmtpDeliveryError):
                sender({"to": "student@priklad.cz", "subject": "Test", "body": "Test"})


class TestPoint1LivePg187OrderStatusEnum(unittest.TestCase):
    """Bod 1 + 3: Skutečný test na izolovaném dočasném schématu v `postgres-test` (PG 18.7) s `order_status_enum`."""

    @unittest.skipUnless(_can_reach_live_pg("db_eshop"), "Živý PostgreSQL postgres-test není dostupný nebo je nastaven POLARITA_SKIP_LIVE_PG=1")
    def test_live_pg187_enum_order_status_concurrency_overpay_cancel_deleted_course_smtp_and_restart(self) -> None:
        schema = f"polarita_test_54_{secrets.token_hex(4)}"
        prefix = _pg_cmd_prefix("db_eshop")

        def run_sql(sql: str) -> str:
            done = subprocess.run(
                prefix,
                input=sql,
                capture_output=True,
                text=True,
                timeout=45,
            )
            if done.returncode != 0:
                raise RuntimeError(f"PG SQL chyba: {(done.stderr or done.stdout).strip()}")
            return done.stdout.strip()

        ddl = f"""
        CREATE SCHEMA {schema};
        CREATE TYPE {schema}.order_status_enum AS ENUM (
            'pending', 'completed', 'draft', 'archived', 'canceled', 'requires_action'
        );
        CREATE TABLE {schema}."order" (
            id TEXT PRIMARY KEY,
            display_id INTEGER NOT NULL,
            version INTEGER NOT NULL DEFAULT 1,
            status {schema}.order_status_enum NOT NULL DEFAULT 'pending',
            email TEXT,
            currency_code TEXT NOT NULL DEFAULT 'czk',
            metadata JSONB,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            deleted_at TIMESTAMPTZ
        );
        CREATE TABLE {schema}.order_line_item (
            id TEXT PRIMARY KEY,
            title TEXT NOT NULL,
            variant_sku TEXT,
            unit_price NUMERIC NOT NULL,
            deleted_at TIMESTAMPTZ
        );
        CREATE TABLE {schema}.order_item (
            id TEXT PRIMARY KEY,
            order_id TEXT NOT NULL REFERENCES {schema}."order"(id),
            version INTEGER NOT NULL DEFAULT 1,
            item_id TEXT NOT NULL REFERENCES {schema}.order_line_item(id),
            quantity NUMERIC NOT NULL,
            deleted_at TIMESTAMPTZ
        );
        CREATE TABLE {schema}.order_summary (
            id TEXT PRIMARY KEY,
            order_id TEXT NOT NULL REFERENCES {schema}."order"(id),
            version INTEGER NOT NULL DEFAULT 1,
            totals JSONB NOT NULL,
            updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            deleted_at TIMESTAMPTZ
        );
        """
        try:
            run_sql(ddl)
            store = info_posta.PgMedusaOrderPaymentStore(psql_runner=run_sql, schema=schema)

            # Naplnění testovacích objednávek se skutečným enumem order_status_enum
            run_sql(f"""
            INSERT INTO {schema}."order" (id, display_id, status, email, currency_code, metadata) VALUES
              ('ord_seq_a',   94001, 'pending',  'a@priklad.cz',    'czk', '{{"variable_symbol":"94001"}}'::jsonb),
              ('ord_seq_b',   94002, 'pending',  'b@priklad.cz',    'czk', '{{"variable_symbol":"94002"}}'::jsonb),
              ('ord_conc',    94003, 'pending',  'conc@priklad.cz', 'czk', '{{"variable_symbol":"94003"}}'::jsonb),
              ('ord_over',    94004, 'pending',  'over@priklad.cz', 'czk', '{{"variable_symbol":"94004"}}'::jsonb),
              ('ord_cancel',  94005, 'canceled', 'storno@priklad.cz','czk','{{"variable_symbol":"94005"}}'::jsonb),
              ('ord_del_crs', 94006, 'pending',  'zbozi@priklad.cz','czk', '{{"variable_symbol":"94006"}}'::jsonb),
              ('ord_smtp',    94007, 'pending',  'smtp@priklad.cz', 'czk', '{{"variable_symbol":"94007"}}'::jsonb),
              ('ord_restart', 94008, 'pending',  'rest@priklad.cz', 'czk', '{{"variable_symbol":"94008"}}'::jsonb);

            INSERT INTO {schema}.order_line_item (id, title, variant_sku, unit_price, deleted_at) VALUES
              ('oli_1', 'Osoba poučená', 'AKAD-POUCENA', 1490, NULL),
              ('oli_2', 'Osoba poučená', 'AKAD-POUCENA', 1490, NULL),
              ('oli_3', 'Osoba poučená', 'AKAD-POUCENA', 1490, NULL),
              ('oli_4', 'Osoba poučená', 'AKAD-POUCENA', 1490, NULL),
              ('oli_5', 'Osoba poučená', 'AKAD-POUCENA', 1490, NULL),
              ('oli_6_del', 'Smazaný kurz', 'AKAD-POUCENA', 1490, NOW()),
              ('oli_6_zero', 'Nulový kurz', 'AKAD-E2A-ELEKTRO', 3900, NULL),
              ('oli_6_ok', 'Kabel CYKY', 'KABEL-CYKY-3X15', 1200, NULL),
              ('oli_7', 'Osoba poučená', 'AKAD-POUCENA', 1490, NULL),
              ('oli_8', 'Osoba poučená', 'AKAD-POUCENA', 1490, NULL);

            INSERT INTO {schema}.order_item (id, order_id, item_id, quantity, deleted_at) VALUES
              ('oi_1', 'ord_seq_a',   'oli_1', 1, NULL),
              ('oi_2', 'ord_seq_b',   'oli_2', 1, NULL),
              ('oi_3', 'ord_conc',    'oli_3', 1, NULL),
              ('oi_4', 'ord_over',    'oli_4', 1, NULL),
              ('oi_5', 'ord_cancel',  'oli_5', 1, NULL),
              ('oi_6a', 'ord_del_crs', 'oli_6_del', 1, NOW()),
              ('oi_6b', 'ord_del_crs', 'oli_6_zero', 0, NULL),
              ('oi_6c', 'ord_del_crs', 'oli_6_ok', 1, NULL),
              ('oi_7', 'ord_smtp',    'oli_7', 1, NULL),
              ('oi_8', 'ord_restart', 'oli_8', 1, NULL);
            """)

            # 1a. Pořadí A: 500 + 990 Kč -> doplatek 990 -> 0 Kč, 1 zápis
            enr_a: list[str] = []
            _, av_a1 = _make_standard_cs_avizo(amount_line="Částka: 500,00 Kč", vs="94001", tx_id="TX-PG-A1", message_id="<pga1@csas.cz>", imap_uid=6001, bank_confirmed=True)
            _, av_a2 = _make_standard_cs_avizo(amount_line="Částka: 990,00 Kč", vs="94001", tx_id="TX-PG-A2", message_id="<pga2@csas.cz>", imap_uid=6002, bank_confirmed=True)
            ra1 = info_posta.pair_cs_payment_avizo(av_a1, order_store=store, enrol_callback=lambda o, a, p: enr_a.append(o["id"]) or {"enrolled": True})
            self.assertEqual(ra1["status"], "paired_partial")
            self.assertEqual(ra1["remaining_czk"], 990.0)
            self.assertEqual(enr_a, [])
            ra2 = info_posta.pair_cs_payment_avizo(av_a2, order_store=store, enrol_callback=lambda o, a, p: enr_a.append(o["id"]) or {"enrolled": True})
            self.assertEqual(ra2["status"], "paired_full")
            self.assertEqual(ra2["remaining_czk"], 0.0)
            self.assertEqual(enr_a, ["ord_seq_a"])

            # 1b. Opačné pořadí B: 990 + 500 Kč -> doplatek 500 -> 0 Kč, 1 zápis
            enr_b: list[str] = []
            _, av_b1 = _make_standard_cs_avizo(amount_line="Částka: 990,00 Kč", vs="94002", tx_id="TX-PG-B1", message_id="<pgb1@csas.cz>", imap_uid=6003, bank_confirmed=True)
            _, av_b2 = _make_standard_cs_avizo(amount_line="Částka: 500,00 Kč", vs="94002", tx_id="TX-PG-B2", message_id="<pgb2@csas.cz>", imap_uid=6004, bank_confirmed=True)
            rb1 = info_posta.pair_cs_payment_avizo(av_b1, order_store=store, enrol_callback=lambda o, a, p: enr_b.append(o["id"]) or {"enrolled": True})
            self.assertEqual(rb1["remaining_czk"], 500.0)
            rb2 = info_posta.pair_cs_payment_avizo(av_b2, order_store=store, enrol_callback=lambda o, a, p: enr_b.append(o["id"]) or {"enrolled": True})
            self.assertEqual(rb2["status"], "paired_full")
            self.assertEqual(rb2["remaining_czk"], 0.0)
            self.assertEqual(enr_b, ["ord_seq_b"])

            # 1c. Souběh 2 vláken (500 + 990 Kč) na skutečném PG 18.7 FOR UPDATE -> dluh 0 Kč, právě 1 zápis!
            enr_c: list[str] = []
            _, av_c1 = _make_standard_cs_avizo(amount_line="Částka: 500,00 Kč", vs="94003", tx_id="TX-PG-C1", message_id="<pgc1@csas.cz>", imap_uid=6005, bank_confirmed=True)
            _, av_c2 = _make_standard_cs_avizo(amount_line="Částka: 990,00 Kč", vs="94003", tx_id="TX-PG-C2", message_id="<pgc2@csas.cz>", imap_uid=6006, bank_confirmed=True)
            with ThreadPoolExecutor(max_workers=2) as pool:
                f1 = pool.submit(info_posta.pair_cs_payment_avizo, av_c1, order_store=store, enrol_callback=lambda o, a, p: enr_c.append(o["id"]) or {"enrolled": True})
                f2 = pool.submit(info_posta.pair_cs_payment_avizo, av_c2, order_store=store, enrol_callback=lambda o, a, p: enr_c.append(o["id"]) or {"enrolled": True})
                rc1, rc2 = f1.result(), f2.result()
            self.assertEqual(len(enr_c), 1, f"Souběh smí provést právě 1 zápis: {rc1}, {rc2}")
            final_c = store.find_order_by_vs("94003")
            assert final_c is not None
            self.assertEqual(float(final_c["paid_total"]), 1490.0)
            self.assertTrue(final_c["enrolled"])

            # 1d. Přeplatek 1 600 Kč na 1 490 Kč
            _, av_ov = _make_standard_cs_avizo(amount_line="Částka: 1 600,00 Kč", vs="94004", tx_id="TX-PG-OV1", message_id="<pgov1@csas.cz>", imap_uid=6007, bank_confirmed=True)
            rov = info_posta.pair_cs_payment_avizo(av_ov, order_store=store, enrol_callback=lambda o, a, p: {"enrolled": True})
            self.assertEqual(rov["status"], "paired_full")
            self.assertEqual(rov["overpaid_czk"], 110.0)
            self.assertEqual(rov["remaining_czk"], 0.0)

            # 1e. Storno (status='canceled'::order_status_enum) -> ruční refundace 3601, 0 zápisů!
            enr_can: list[str] = []
            _, av_can = _make_standard_cs_avizo(amount_line="Částka: 1 490,00 Kč", vs="94005", tx_id="TX-PG-CAN1", message_id="<pgcan1@csas.cz>", imap_uid=6008, bank_confirmed=True)
            rcan = info_posta.pair_cs_payment_avizo(av_can, order_store=store, enrol_callback=lambda o, a, p: enr_can.append(o["id"]) or {"enrolled": True})
            self.assertEqual(rcan["status"], "canceled_refund_required")
            self.assertTrue(rcan["refund_required"])
            self.assertEqual(rcan["target_agent_id"], "3601")
            self.assertEqual(enr_can, [])

            # 1f. Smazaný kurz + aktivní zboží (1 200 Kč) -> vybere jen aktivní zboží, nezapíše kurz!
            enr_del: list[str] = []
            _, av_del = _make_standard_cs_avizo(amount_line="Částka: 1 200,00 Kč", vs="94006", tx_id="TX-PG-DEL1", message_id="<pgdel1@csas.cz>", imap_uid=6009, bank_confirmed=True)
            rdel = info_posta.pair_cs_payment_avizo(av_del, order_store=store, enrol_callback=lambda o, a, p: enr_del.append(o["id"]) or {"enrolled": True})
            self.assertEqual(rdel["status"], "paired_full")
            self.assertEqual(rdel["order_total_czk"], 1200.0)
            self.assertEqual(rdel["enrolment_status"], "not_applicable")
            self.assertEqual(enr_del, [])

            # 1g. Výpadek SMTP při vzniku účtu -> druhý běh skutečně doručí reset/přístupový e-mail!
            pg_users: set[str] = set()
            pg_mails: list[dict[str, object]] = []

            def pg_moodle(_c: str, p: dict[str, object]) -> dict[str, object]:
                em = str(p["email"])
                is_new = em not in pg_users
                pg_users.add(em)
                d: dict[str, object] = {"enrolled": True, "created_user": is_new, "username": em, "email": em, "course_shortname": p["course"], "course_url": "https://akademie.polarita.cz/course/view.php?id=2"}
                if is_new:
                    d["temp_password"] = "PgSecret#54!"
                return d

            _, av_smtp = _make_standard_cs_avizo(amount_line="Částka: 1 490,00 Kč", vs="94007", tx_id="TX-PG-SMTP1", message_id="<pgsmtp1@csas.cz>", imap_uid=6010, bank_confirmed=True)
            rs1 = info_posta.pair_cs_payment_avizo(
                av_smtp,
                order_store=store,
                enrol_callback=lambda o, a, p: info_posta.enrol_paid_order_in_moodle(
                    o, a, p, executor=pg_moodle, email_sender=lambda _m: {"ok": False, "sent": False, "smtp_code": 451, "smtp_response": "451 Down"}
                ),
            )
            self.assertEqual(rs1["status"], "enrolment_failed")
            self.assertTrue(rs1["account_created"])
            self.assertFalse(rs1["access_email_delivered"])

            rs2 = info_posta.pair_cs_payment_avizo(
                av_smtp,
                order_store=store,
                enrol_callback=lambda o, a, p: info_posta.enrol_paid_order_in_moodle(
                    o, a, p, executor=pg_moodle, email_sender=lambda m: pg_mails.append(dict(m)) or _ok_smtp_delivery(m)
                ),
            )
            self.assertEqual(rs2["status"], "paired_full")
            self.assertTrue(rs2["access_email_relay_accepted"])
            self.assertFalse(rs2["access_email_delivered"])
            self.assertEqual(rs2["access_email_delivery_stage"], "relay_accepted_data_250")
            self.assertEqual(len(pg_mails), 1)
            self.assertIn("forgot_password.php", str(pg_mails[0]["body"]))
            # Ověř perzistovaná PG metadata pro 250 queued: relay_accepted=True, delivered=False, stage=relay_accepted_data_250
            smtp_meta_raw = run_sql(f"SELECT metadata::text FROM {schema}.\"order\" WHERE id='ord_smtp';")
            smtp_meta = json.loads(smtp_meta_raw)
            self.assertTrue(smtp_meta["cs_access_email_relay_accepted"])
            self.assertFalse(smtp_meta["cs_access_email_delivered"])
            self.assertEqual(smtp_meta["cs_access_email_delivery_stage"], "relay_accepted_data_250")
            self.assertTrue(smtp_meta["cs_enrolment_by_sku"]["AKAD-POUCENA"]["relay_accepted"])
            self.assertFalse(smtp_meta["cs_enrolment_by_sku"]["AKAD-POUCENA"]["mailbox_delivered"])
            self.assertFalse(smtp_meta["cs_enrolment_by_sku"]["AKAD-POUCENA"]["delivered"])
            # Opakovaný běh po 250 queued NESMÍ odeslat duplicitní e-mail!
            rs3 = info_posta.pair_cs_payment_avizo(
                av_smtp,
                order_store=store,
                enrol_callback=lambda o, a, p: info_posta.enrol_paid_order_in_moodle(
                    o, a, p, executor=pg_moodle, email_sender=lambda m: pg_mails.append(dict(m)) or _ok_smtp_delivery(m)
                ),
            )
            self.assertEqual(rs3["status"], "duplicate")
            self.assertEqual(len(pg_mails), 1)

            # 1h. Avízo bez bankovního potvrzení -> uloženo v PG, přežije restart (nová instance store),
            #     dry_run=True NESMÍ nic zapsat ani změnit stav, teprve ostré confirm_bank_settlement dopáruje!
            _, av_rest = _make_standard_cs_avizo(amount_line="Částka: 1 490,00 Kč", vs="94008", tx_id="TX-PG-REST1", message_id="<pgrest1@csas.cz>", imap_uid=6011, bank_confirmed=False)
            rr1 = info_posta.pair_cs_payment_avizo(av_rest, order_store=store, enrol_callback=lambda o, a, p: {"enrolled": True}, require_bank_settlement=True)
            self.assertEqual(rr1["status"], "awaiting_bank_settlement_confirmation")
            self.assertTrue(rr1["queued_for_settlement_confirmation"])

            # Simulace restartu: úplně nová instance PgMedusaOrderPaymentStore!
            restarted_store = info_posta.PgMedusaOrderPaymentStore(psql_runner=run_sql, schema=schema)
            waiting = restarted_store.list_awaiting_bank_settlement_aviza()
            self.assertEqual([w.tx_id for w in waiting], ["TX-PG-REST1"])

            # P1(1): dry_run=True NESMÍ změnit stav v polarita_cs_unmatched_aviza ani zapsat platbu!
            dry_enr: list[str] = []
            conf_dry = info_posta.confirm_bank_settlement(
                "TX-PG-REST1",
                order_store=restarted_store,
                dry_run=True,
                auto_reprocess=True,
                enrol_callback=lambda o, a, p: dry_enr.append(o["id"]) or {"enrolled": True},
            )
            self.assertTrue(conf_dry["ok"])
            self.assertTrue(conf_dry["dry_run"])
            self.assertFalse(conf_dry["confirmed"])
            self.assertTrue(conf_dry["simulated_confirmed"])
            self.assertEqual(conf_dry["status"], "awaiting_bank_settlement")
            self.assertEqual(dry_enr, [])
            # Po dry_run musí být avízo stále v awaiting_bank_settlement a běžný replay nesmí nic spárovat!
            self.assertEqual([w.tx_id for w in restarted_store.list_awaiting_bank_settlement_aviza()], ["TX-PG-REST1"])
            self.assertEqual(restarted_store.list_pending_unmatched_aviza(), [])
            ordinary_replay = info_posta.reprocess_pending_unmatched_aviza(
                order_store=restarted_store,
                enrol_callback=lambda o, a, p: dry_enr.append(o["id"]) or {"enrolled": True},
                dry_run=False,
            )
            self.assertEqual(ordinary_replay["checked"], 0)
            self.assertEqual(ordinary_replay["resolved"], 0)
            self.assertEqual(dry_enr, [])

            # Teprve ostré confirm_bank_settlement(dry_run=False) dopáruje platbu!
            conf_pg = info_posta.confirm_bank_settlement("TX-PG-REST1", order_store=restarted_store, auto_reprocess=True, enrol_callback=lambda o, a, p: {"enrolled": True})
            self.assertTrue(conf_pg["ok"])
            self.assertTrue(conf_pg["confirmed"])
            self.assertEqual(conf_pg["reprocess"]["resolved"], 1)
            self.assertEqual(restarted_store.list_awaiting_bank_settlement_aviza(), [])
            self.assertEqual(restarted_store.list_pending_unmatched_aviza(), [])
            ord_rest = restarted_store.find_order_by_vs("94008")
            assert ord_rest is not None
            self.assertEqual(float(ord_rest["paid_total"]), 1490.0)
            self.assertTrue(ord_rest["enrolled"])

            # 1i. P1(2): Rozpor dvou VS polí v metadata (86102 vs 76202) -> fail-closed 3601, 0 plateb, 0 zápisů!
            #     + P1(3): Smazaný poslední kurz vs staré metadata.course + smazaný novější order_summary!
            #     + P1(4): 2 kurzy s výpadkem SMTP u 2. kurzu -> opakování pošle každý e-mail přesně 1x!
            #     + P1(6): 0, 1, 2, 3 čekající avíza + 2 objednávky se stejným VS -> žádný JSONDecodeError!
            #     + P1(7): Verze objednávky v1 (kurz 1490) -> v2 (jen kabel 400) -> jen 400 Kč, 0 zápisů!
            run_sql(f"""
            INSERT INTO {schema}."order" (id, display_id, version, status, email, currency_code, metadata) VALUES
              ('ord_split_vs',  94010, 1, 'pending', 'split@priklad.cz', 'czk', '{{"variable_symbol":"86102","vs":"76202","order_total":1490}}'::jsonb),
              ('ord_ev_mis',    94011, 1, 'pending', 'evmis@priklad.cz', 'czk', '{{"vs":"76203","order_total":1490}}'::jsonb),
              ('ord_last_del',  94012, 1, 'pending', 'lastd@priklad.cz', 'czk', '{{"variable_symbol":"94012","course":"AKAD-POUCENA","order_total":1490}}'::jsonb),
              ('ord_del_sum',   94013, 1, 'pending', 'delsum@priklad.cz','czk', '{{"variable_symbol":"94013"}}'::jsonb),
              ('ord_two_crs',   94014, 1, 'pending', 'two@priklad.cz',   'czk', '{{"variable_symbol":"94014"}}'::jsonb),
              ('ord_ver_chg',   94015, 2, 'pending', 'ver2@priklad.cz',  'czk', '{{"variable_symbol":"94015"}}'::jsonb),
              ('ord_ambig_1',   94020, 1, 'pending', 'amb1@priklad.cz',  'czk', '{{"variable_symbol":"94020","order_total":1490}}'::jsonb),
              ('ord_ambig_2',   94021, 1, 'pending', 'amb2@priklad.cz',  'czk', '{{"vs":"94020","order_total":1490}}'::jsonb);

            INSERT INTO {schema}.polarita_vs_evidence (order_ref, vs, display_id) VALUES
              ('ord_ev_mis', '86103', '94011');

            INSERT INTO {schema}.order_line_item (id, title, variant_sku, unit_price, deleted_at) VALUES
              ('oli_split',    'Osoba poučená',      'AKAD-POUCENA',     1490, NULL),
              ('oli_last_del', 'Smazaný kurz',       'AKAD-POUCENA',     1490, NOW()),
              ('oli_delsum',   'Osoba poučená',      'AKAD-POUCENA',     1490, NULL),
              ('oli_two_1',    'Osoba poučená',      'AKAD-POUCENA',     1490, NULL),
              ('oli_two_2',    'Elektrotechnik E2A', 'AKAD-E2A-ELEKTRO', 2400, NULL),
              ('oli_ver1_crs', 'Starý kurz v1',      'AKAD-POUCENA',     1490, NULL),
              ('oli_ver2_cab', 'Kabel v2',           'KABEL-CYKY-3X15',   400, NULL);

            INSERT INTO {schema}.order_item (id, order_id, version, item_id, quantity, deleted_at) VALUES
              ('oi_split',    'ord_split_vs', 1, 'oli_split',    1, NULL),
              ('oi_last_del', 'ord_last_del', 1, 'oli_last_del', 1, NOW()),
              ('oi_delsum',   'ord_del_sum',  1, 'oli_delsum',   1, NULL),
              ('oi_two_1',    'ord_two_crs',  1, 'oli_two_1',    1, NULL),
              ('oi_two_2',    'ord_two_crs',  1, 'oli_two_2',    1, NULL),
              ('oi_ver1',     'ord_ver_chg',  1, 'oli_ver1_crs', 1, NULL),
              ('oi_ver2',     'ord_ver_chg',  2, 'oli_ver2_cab', 1, NULL);

            INSERT INTO {schema}.order_summary (id, order_id, version, totals, updated_at, deleted_at) VALUES
              ('os_ds_v1', 'ord_del_sum', 1, '{{"current_order_total": 1490}}'::jsonb, NOW() - INTERVAL '10 minutes', NULL),
              ('os_ds_v2', 'ord_del_sum', 2, '{{"current_order_total": 100}}'::jsonb,  NOW(), NOW()),
              ('os_v1',    'ord_ver_chg', 1, '{{"current_order_total": 1490}}'::jsonb, NOW() - INTERVAL '10 minutes', NULL),
              ('os_v2',    'ord_ver_chg', 2, '{{"current_order_total": 400}}'::jsonb,  NOW(), NULL);
            """)

            # P1(2a): Rozpor metadata.variable_symbol="86102" vs metadata.vs="76202"
            enr_split: list[str] = []
            _, av_split = _make_standard_cs_avizo(amount_line="Částka: 1 490,00 Kč", vs="76202", tx_id="TX-PG-SPLIT1", message_id="<pgsplit1@csas.cz>", imap_uid=6020, bank_confirmed=True)
            res_split = info_posta.pair_cs_payment_avizo(av_split, order_store=restarted_store, enrol_callback=lambda o, a, p: enr_split.append(o["id"]) or {"enrolled": True})
            self.assertEqual(res_split["status"], "vs_conflict_manual_review")
            self.assertTrue(res_split["vs_conflict"])
            self.assertEqual(res_split["target_agent_id"], "3601")
            self.assertEqual(enr_split, [])
            self.assertEqual(run_sql(f"SELECT count(*) FROM {schema}.polarita_cs_platby WHERE order_id='ord_split_vs';"), "0")

            # P1(2b): Rozpor polarita_vs_evidence="86103" vs metadata.vs="76203"
            _, av_evmis = _make_standard_cs_avizo(amount_line="Částka: 1 490,00 Kč", vs="76203", tx_id="TX-PG-EVMIS1", message_id="<pgevmis1@csas.cz>", imap_uid=6021, bank_confirmed=True)
            res_evmis = info_posta.pair_cs_payment_avizo(av_evmis, order_store=restarted_store, enrol_callback=lambda o, a, p: enr_split.append(o["id"]) or {"enrolled": True})
            self.assertEqual(res_evmis["status"], "vs_conflict_manual_review")
            self.assertEqual(res_evmis["target_agent_id"], "3601")
            self.assertEqual(run_sql(f"SELECT count(*) FROM {schema}.polarita_cs_platby WHERE order_id='ord_ev_mis';"), "0")

            # P1(3a): Smazaný poslední kurz nesmí spadnout zpět na staré metadata.course!
            enr_last: list[str] = []
            _, av_last = _make_standard_cs_avizo(amount_line="Částka: 1 490,00 Kč", vs="94012", tx_id="TX-PG-LAST1", message_id="<pglast1@csas.cz>", imap_uid=6022, bank_confirmed=True)
            res_last = info_posta.pair_cs_payment_avizo(av_last, order_store=restarted_store, enrol_callback=lambda o, a, p: enr_last.append(o["id"]) or {"enrolled": True})
            self.assertEqual(res_last["status"], "paired_full")
            self.assertEqual(res_last["enrolment_status"], "not_applicable")
            self.assertEqual(enr_last, [])

            # P1(3b): Smazaný novější order_summary (100 Kč) nesmí přebít aktivní v1 (1 490 Kč)!
            enr_delsum: list[str] = []
            _, av_delsum = _make_standard_cs_avizo(amount_line="Částka: 100,00 Kč", vs="94013", tx_id="TX-PG-DS1", message_id="<pgds1@csas.cz>", imap_uid=6023, bank_confirmed=True)
            res_delsum = info_posta.pair_cs_payment_avizo(av_delsum, order_store=restarted_store, enrol_callback=lambda o, a, p: enr_delsum.append(o["id"]) or {"enrolled": True})
            self.assertEqual(res_delsum["status"], "paired_partial")
            self.assertEqual(res_delsum["order_total_czk"], 1490.0)
            self.assertEqual(res_delsum["remaining_czk"], 1390.0)
            self.assertEqual(enr_delsum, [])

            # P1(4): 2 kurzy s výpadkem SMTP u 2. kurzu -> při opakování se 1. kurz nepošle podruhé!
            two_users: set[str] = set()
            two_accepted: list[str] = []
            two_attempts = {"n": 0}

            def two_moodle(_c: str, p: dict[str, object]) -> dict[str, object]:
                em = str(p["email"])
                is_new = em not in two_users
                two_users.add(em)
                d: dict[str, object] = {"enrolled": True, "created_user": is_new, "username": em, "email": em, "course_shortname": p["course"], "course_url": "https://akademie.polarita.cz/course/view.php?id=9"}
                if is_new:
                    d["temp_password"] = "TwoCrs#54!"
                return d

            def flaky_two_sender(mail: dict[str, object]) -> dict[str, object]:
                two_attempts["n"] += 1
                subj = str(mail.get("subject") or "")
                if two_attempts["n"] == 2:
                    return {"ok": False, "sent": False, "smtp_code": 451, "smtp_response": "451 4.7.1 Temp outage on 2nd course"}
                two_accepted.append(subj)
                return _ok_smtp_delivery(mail)

            _, av_two = _make_standard_cs_avizo(amount_line="Částka: 3 890,00 Kč", vs="94014", tx_id="TX-PG-TWO1", message_id="<pgtwo1@csas.cz>", imap_uid=6024, bank_confirmed=True)
            rtwo1 = info_posta.pair_cs_payment_avizo(
                av_two,
                order_store=restarted_store,
                enrol_callback=lambda o, a, p: info_posta.enrol_paid_order_in_moodle(o, a, p, executor=two_moodle, email_sender=flaky_two_sender),
            )
            self.assertEqual(rtwo1["status"], "enrolment_failed")
            self.assertEqual(len(two_accepted), 1)
            self.assertIn("AKAD-POUCENA", two_accepted[0])

            rtwo2 = info_posta.pair_cs_payment_avizo(
                av_two,
                order_store=restarted_store,
                enrol_callback=lambda o, a, p: info_posta.enrol_paid_order_in_moodle(o, a, p, executor=two_moodle, email_sender=flaky_two_sender),
            )
            self.assertEqual(rtwo2["status"], "paired_full")
            self.assertTrue(rtwo2["enrolment_completed"])
            self.assertEqual(len(two_accepted), 2, f"Každý kurz smí odejít přesně 1x: {two_accepted}")
            self.assertIn("AKAD-POUCENA", two_accepted[0])
            self.assertIn("AKAD-E2A-ELEKTRO", two_accepted[1])

            # P1(7): order.version=2 (v1 kurz 1490 -> v2 jen kabel 400) -> po úhradě 400 Kč 0 zápisů!
            enr_ver: list[str] = []
            _, av_ver = _make_standard_cs_avizo(amount_line="Částka: 400,00 Kč", vs="94015", tx_id="TX-PG-VER2", message_id="<pgver2@csas.cz>", imap_uid=6025, bank_confirmed=True)
            res_ver = info_posta.pair_cs_payment_avizo(av_ver, order_store=restarted_store, enrol_callback=lambda o, a, p: enr_ver.append(o["id"]) or {"enrolled": True})
            self.assertEqual(res_ver["status"], "paired_full")
            self.assertEqual(res_ver["order_total_czk"], 400.0)
            self.assertEqual(res_ver["remaining_czk"], 0.0)
            self.assertEqual(res_ver["enrolment_status"], "not_applicable")
            self.assertEqual(enr_ver, [])

            # P1(6a): 0, 1, 2, 3 čekající avíza ve frontě PG -> žádný JSONDecodeError!
            self.assertEqual(len(restarted_store.list_awaiting_bank_settlement_aviza()), 0)
            for idx_q in (1, 2, 3):
                _, av_q = _make_standard_cs_avizo(
                    amount_line="Částka: 500,00 Kč",
                    vs=f"9409{idx_q}",
                    tx_id=f"TX-PG-Q{idx_q}",
                    message_id=f"<pgq{idx_q}@csas.cz>",
                    imap_uid=6030 + idx_q,
                    bank_confirmed=False,
                )
                rq = info_posta.pair_cs_payment_avizo(av_q, order_store=restarted_store, require_bank_settlement=True)
                self.assertEqual(rq["status"], "awaiting_bank_settlement_confirmation")
                self.assertEqual(len(restarted_store.list_awaiting_bank_settlement_aviza()), idx_q)

            # P1(6b): 2 různé objednávky se stejným VS 94020 v PG -> ambiguous_vs / 3601 (žádný JSONDecodeError!)
            _, av_amb = _make_standard_cs_avizo(amount_line="Částka: 1 490,00 Kč", vs="94020", tx_id="TX-PG-AMB1", message_id="<pgamb1@csas.cz>", imap_uid=6040, bank_confirmed=True)
            r_amb = info_posta.pair_cs_payment_avizo(av_amb, order_store=restarted_store, enrol_callback=lambda o, a, p: {"enrolled": True})
            self.assertEqual(r_amb["status"], "ambiguous_vs")
            self.assertEqual(r_amb["target_agent_id"], "3601")
            self.assertEqual(len(r_amb["candidate_order_ids"]), 2)

            # === Kolo 2 Codex red-team (7 nálezů) na živém PG 18.7 ===
            # R3-1a: Race mezi lookup a FOR UPDATE (VS změněno na 0 kandidátů) -> vs_not_found_or_changed, 0 plateb, 0 zápisů!
            # R3-1b: Race mezi lookup a FOR UPDATE (doplněna 2. objednávka se stejným VS) -> ambiguous_vs / 3601, 0 plateb, 0 zápisů!
            # R3-5a: Editace uhrazené objednávky v1 zboží (400 Kč, not_applicable) -> v2 přidán kurz + doplatek 1 490 Kč -> aktivuje kurz!
            # R3-5b: Editace uhrazené objednávky v1 1 kurz (enrolled) -> v2 přidán 2. kurz + doplatek -> aktivuje JEN 2. kurz!
            # R3-6:  Aktivní order_summary = 0 Kč (100% sleva) + 100 Kč -> dry-run i ostrý zápis shodně přeplatek 100 Kč (0 dluh)!
            # R3-4:  Explicitní mailbox_delivered=True (DSN proof) -> cs_access_email_delivered=True!
            run_sql(f"""
            INSERT INTO {schema}."order" (id, display_id, version, status, email, currency_code, metadata) VALUES
              ('ord_race_gone', 94030, 1, 'pending', 'r1@priklad.cz',    'czk', '{{"variable_symbol":"94030","order_total":1490}}'::jsonb),
              ('ord_race_dup1', 94031, 1, 'pending', 'r2@priklad.cz',    'czk', '{{"variable_symbol":"94031","order_total":1490}}'::jsonb),
              ('ord_ed_goods',  94032, 1, 'pending', 'ed1@priklad.cz',   'czk', '{{"variable_symbol":"94032"}}'::jsonb),
              ('ord_ed_crs',    94033, 1, 'pending', 'ed2@priklad.cz',   'czk', '{{"variable_symbol":"94033"}}'::jsonb),
              ('ord_zero_disc', 94034, 1, 'pending', 'zero@priklad.cz',  'czk', '{{"variable_symbol":"94034"}}'::jsonb),
              ('ord_dsn_ok',    94035, 1, 'pending', 'dsn@priklad.cz',   'czk', '{{"variable_symbol":"94035"}}'::jsonb),
              ('ord_q201',      94201, 1, 'pending', 'q201@priklad.cz',  'czk', '{{"variable_symbol":"94201"}}'::jsonb);

            INSERT INTO {schema}.order_line_item (id, title, variant_sku, unit_price, deleted_at) VALUES
              ('oli_r3_g1',   'Kabel v1',           'KABEL-CYKY-3X15',   400, NULL),
              ('oli_r3_c1',   'Osoba poučená',      'AKAD-POUCENA',     1490, NULL),
              ('oli_r3_c2',   'Elektrotechnik E2A', 'AKAD-E2A-ELEKTRO', 1490, NULL),
              ('oli_r3_zero', 'Osoba poučená',      'AKAD-POUCENA',     1490, NULL),
              ('oli_r3_dsn',  'Osoba poučená',      'AKAD-POUCENA',     1490, NULL),
              ('oli_r3_q201', 'Osoba poučená',      'AKAD-POUCENA',     1490, NULL);

            INSERT INTO {schema}.order_item (id, order_id, version, item_id, quantity, deleted_at) VALUES
              ('oi_r3_ed1_v1', 'ord_ed_goods',  1, 'oli_r3_g1',   1, NULL),
              ('oi_r3_ed2_v1', 'ord_ed_crs',    1, 'oli_r3_c1',   1, NULL),
              ('oi_r3_zero',   'ord_zero_disc', 1, 'oli_r3_zero', 1, NULL),
              ('oi_r3_dsn',    'ord_dsn_ok',    1, 'oli_r3_dsn',  1, NULL),
              ('oi_r3_q201',   'ord_q201',      1, 'oli_r3_q201', 1, NULL);

            INSERT INTO {schema}.order_summary (id, order_id, version, totals, updated_at, deleted_at) VALUES
              ('os_r3_ed1_v1', 'ord_ed_goods',  1, '{{"current_order_total": 400}}'::jsonb,  NOW(), NULL),
              ('os_r3_ed2_v1', 'ord_ed_crs',    1, '{{"current_order_total": 400}}'::jsonb,  NOW(), NULL),
              ('os_r3_zero',   'ord_zero_disc', 1, '{{"current_order_total": 0}}'::jsonb,    NOW(), NULL),
              ('os_r3_dsn',    'ord_dsn_ok',    1, '{{"current_order_total": 1490}}'::jsonb, NOW(), NULL),
              ('os_r3_q201',   'ord_q201',      1, '{{"current_order_total": 1490}}'::jsonb, NOW(), NULL);
            """)

            # R3-1a: Změna VS mezi lookup a FOR UPDATE -> 0 kandidátů
            _, av_rg = _make_standard_cs_avizo(amount_line="Částka: 1 490,00 Kč", vs="94030", tx_id="TX-PG-RG1", message_id="<pgrg1@csas.cz>", imap_uid=6050, bank_confirmed=True)
            run_sql(f"UPDATE {schema}.\"order\" SET metadata = '{{\"variable_symbol\":\"99990\",\"order_total\":1490}}'::jsonb WHERE id='ord_race_gone';")
            snap_rg = restarted_store.record_cs_payment_atomic(order_id="ord_race_gone", avizo=av_rg, claim_enrolment=True)
            self.assertFalse(snap_rg["order_found"])
            self.assertTrue(snap_rg["vs_not_found_or_changed"])
            self.assertFalse(snap_rg["inserted_new_tx"])
            self.assertEqual(run_sql(f"SELECT count(*) FROM {schema}.polarita_cs_platby WHERE order_id='ord_race_gone';"), "0")

            # R3-1b: Druhá objednávka se stejným VS mezi lookup a FOR UPDATE -> ambiguous_vs
            _, av_rd = _make_standard_cs_avizo(amount_line="Částka: 1 490,00 Kč", vs="94031", tx_id="TX-PG-RD1", message_id="<pgrd1@csas.cz>", imap_uid=6051, bank_confirmed=True)
            run_sql(f"""
            INSERT INTO {schema}."order" (id, display_id, version, status, email, currency_code, metadata)
            VALUES ('ord_race_dup2', 94099, 1, 'pending', 'r2b@priklad.cz', 'czk', '{{"vs":"94031","order_total":1490}}'::jsonb);
            """)
            snap_rd = restarted_store.record_cs_payment_atomic(order_id="ord_race_dup1", avizo=av_rd, claim_enrolment=True)
            self.assertTrue(snap_rd["ambiguous_vs"])
            self.assertEqual(len(snap_rd["candidate_order_ids"]), 2)
            self.assertFalse(snap_rd["inserted_new_tx"])
            self.assertEqual(run_sql(f"SELECT count(*) FROM {schema}.polarita_cs_platby WHERE order_id='ord_race_dup1';"), "0")

            # R3-5a: v1 zboží 400 Kč uhrazeno (not_applicable) -> v2 přidán kurz + doplatek 1 490 Kč -> kurz aktivován!
            ed1_enr: list[str] = []
            _, av_ed1_v1 = _make_standard_cs_avizo(amount_line="Částka: 400,00 Kč", vs="94032", tx_id="TX-PG-ED1-1", message_id="<pged11@csas.cz>", imap_uid=6052, bank_confirmed=True)
            r_ed1_v1 = info_posta.pair_cs_payment_avizo(av_ed1_v1, order_store=restarted_store, enrol_callback=lambda o, a, p: ed1_enr.extend(p.get("missing_course_skus") or []) or {"enrolled": True})
            self.assertEqual(r_ed1_v1["status"], "paired_full")
            self.assertEqual(r_ed1_v1["enrolment_status"], "not_applicable")
            self.assertEqual(ed1_enr, [])
            run_sql(f"""
            UPDATE {schema}."order" SET version = 2 WHERE id = 'ord_ed_goods';
            INSERT INTO {schema}.order_item (id, order_id, version, item_id, quantity, deleted_at) VALUES
              ('oi_r3_ed1_v2a', 'ord_ed_goods', 2, 'oli_r3_g1', 1, NULL),
              ('oi_r3_ed1_v2b', 'ord_ed_goods', 2, 'oli_r3_c1', 1, NULL);
            INSERT INTO {schema}.order_summary (id, order_id, version, totals, updated_at, deleted_at) VALUES
              ('os_r3_ed1_v2', 'ord_ed_goods', 2, '{{"current_order_total": 1890}}'::jsonb, NOW(), NULL);
            """)
            _, av_ed1_v2 = _make_standard_cs_avizo(amount_line="Částka: 1 490,00 Kč", vs="94032", tx_id="TX-PG-ED1-2", message_id="<pged12@csas.cz>", imap_uid=6053, bank_confirmed=True)
            r_ed1_v2 = info_posta.pair_cs_payment_avizo(av_ed1_v2, order_store=restarted_store, enrol_callback=lambda o, a, p: ed1_enr.extend(p.get("missing_course_skus") or []) or {"enrolled": True})
            self.assertEqual(r_ed1_v2["status"], "paired_full")
            self.assertEqual(r_ed1_v2["enrolment_status"], "enrolled")
            self.assertTrue(r_ed1_v2["enrolment_completed"])
            self.assertEqual(ed1_enr, ["AKAD-POUCENA"])

            # R3-5b: v1 1 kurz (enrolled) -> v2 přidán 2. kurz + doplatek -> aktivuje JEN 2. kurz (0 duplicitních e-mailů pro 1.)!
            ed2_mails: list[str] = []
            ed2_moodle_skus: list[str] = []

            def ed2_moodle(_c: str, p: dict[str, object]) -> dict[str, object]:
                ed2_moodle_skus.append(str(p["course"]))
                return {"enrolled": True, "created_user": False, "username": str(p["email"]), "email": str(p["email"]), "course_shortname": str(p["course"]), "course_url": "https://akademie.polarita.cz/course/view.php?id=7"}

            _, av_ed2_v1 = _make_standard_cs_avizo(amount_line="Částka: 400,00 Kč", vs="94033", tx_id="TX-PG-ED2-1", message_id="<pged21@csas.cz>", imap_uid=6054, bank_confirmed=True)
            r_ed2_v1 = info_posta.pair_cs_payment_avizo(
                av_ed2_v1,
                order_store=restarted_store,
                enrol_callback=lambda o, a, p: info_posta.enrol_paid_order_in_moodle(o, a, p, executor=ed2_moodle, email_sender=lambda m: ed2_mails.append(str(m["subject"])) or _ok_smtp_delivery(m)),
            )
            self.assertEqual(r_ed2_v1["status"], "paired_full")
            self.assertEqual(ed2_moodle_skus, ["AKAD-POUCENA"])
            run_sql(f"""
            UPDATE {schema}."order" SET version = 2 WHERE id = 'ord_ed_crs';
            INSERT INTO {schema}.order_item (id, order_id, version, item_id, quantity, deleted_at) VALUES
              ('oi_r3_ed2_v2a', 'ord_ed_crs', 2, 'oli_r3_c1', 1, NULL),
              ('oi_r3_ed2_v2b', 'ord_ed_crs', 2, 'oli_r3_c2', 1, NULL);
            INSERT INTO {schema}.order_summary (id, order_id, version, totals, updated_at, deleted_at) VALUES
              ('os_r3_ed2_v2', 'ord_ed_crs', 2, '{{"current_order_total": 1890}}'::jsonb, NOW(), NULL);
            """)
            _, av_ed2_v2 = _make_standard_cs_avizo(amount_line="Částka: 1 490,00 Kč", vs="94033", tx_id="TX-PG-ED2-2", message_id="<pged22@csas.cz>", imap_uid=6055, bank_confirmed=True)
            r_ed2_v2 = info_posta.pair_cs_payment_avizo(
                av_ed2_v2,
                order_store=restarted_store,
                enrol_callback=lambda o, a, p: info_posta.enrol_paid_order_in_moodle(o, a, p, executor=ed2_moodle, email_sender=lambda m: ed2_mails.append(str(m["subject"])) or _ok_smtp_delivery(m)),
            )
            self.assertEqual(r_ed2_v2["status"], "paired_full")
            self.assertTrue(r_ed2_v2["enrolment_completed"])
            self.assertEqual(ed2_moodle_skus, ["AKAD-POUCENA", "AKAD-E2A-ELEKTRO"])
            self.assertEqual(len(ed2_mails), 2)

            # R3-6 + R4-2: Aktivní order_summary = 0 Kč (100% sleva) + příjem 100 Kč -> dry-run i zápis shodně paid / paired_full, přeplatek 100 Kč, 0 dluh!
            _, av_zero = _make_standard_cs_avizo(amount_line="Částka: 100,00 Kč", vs="94034", tx_id="TX-PG-ZERO1", message_id="<pgzero1@csas.cz>", imap_uid=6056, bank_confirmed=True)
            r_zero_dry = info_posta.pair_cs_payment_avizo(av_zero, order_store=restarted_store, dry_run=True)
            r_zero_real = info_posta.pair_cs_payment_avizo(av_zero, order_store=restarted_store, dry_run=False)
            for label_z, rz in (("dry", r_zero_dry), ("real", r_zero_real)):
                self.assertEqual(rz["status"], "paired_full", f"{label_z}: {rz}")
                self.assertEqual(rz["payment_status"], "paid", f"{label_z}: {rz}")
                self.assertEqual(rz["order_total_czk"], 0.0, f"{label_z}: {rz}")
                self.assertEqual(rz["remaining_czk"], 0.0, f"{label_z}: {rz}")
                self.assertEqual(rz["overpaid_czk"], 100.0, f"{label_z}: {rz}")

            # R4-1 + R5-1/2/3/4/5/6:
            # - R5-1A: v1 (E2A nezaplaceno) -> v2 (jen Poučená zaplacena + enrolled_courses=["AKAD-POUCENA"], cs_access_email_delivered=true bez stage) -> v3 (Poučená+E2A): aktivuje E2A, Poučená neduplikuje a NEMÁ falešné mailbox_delivery_confirmed!
            # - R5-1B + R5-6: Čistý 5.3 záznam (jen cs_enrolled=true, cs_enrolment_in_progress=false, bez enrolled_courses a bez cs_access_email_*): v1(E2A) -> v2(Poučená) -> v3(Poučená+E2A), Moodle potvrdí already_enrolled pro Poučenou -> přesně 1 e-mail (jen pro E2A), delivery_stage="legacy_53_already_enrolled"!
            # - R5-2: Chybějící/neznámá cena (bez order_summary, bez položek, bez total) -> 100 Kč vrátí unknown_order_total_manual_review (3601, 0 zápisů, 0 aktivací)!
            # - R5-3: Shodný tx_id s jinou částkou (500 vs 990) i stejné Message-ID s jiným tx_id na JEDNÉ objednávce -> duplicate_tx_order_conflict_manual_review!
            # - R5-4: Souběh 2 vláken pro 2 RŮZNÁ VS se stejným bank_tx_id i stejným Message-ID -> přesně 1 paired_full a 1 duplicate_tx_order_conflict_manual_review (0 mutací cs_last_tx_id)!
            run_sql(f"""
            INSERT INTO {schema}."order" (id, display_id, version, status, email, currency_code, metadata) VALUES
              ('ord_mig_53',    94040, 3, 'pending', 'mig53@priklad.cz',    'czk', '{{"variable_symbol":"94040","cs_enrolled":true,"cs_enrolment_status":"enrolled","cs_enrolment_done":true,"cs_access_email_delivered":true,"enrolled_courses":["AKAD-POUCENA"]}}'::jsonb),
              ('ord_pure_53',   94043, 3, 'pending', 'pure53@priklad.cz',   'czk', '{{"variable_symbol":"94043","cs_enrolled":true,"cs_enrolment_in_progress":false}}'::jsonb),
              ('ord_noprice',   94044, 1, 'pending', 'noprice@priklad.cz',  'czk', '{{"variable_symbol":"94044","course":"AKAD-POUCENA"}}'::jsonb),
              ('ord_txcol_a',   94041, 1, 'pending', 'txa@priklad.cz',      'czk', '{{"variable_symbol":"94041","order_total":1490}}'::jsonb),
              ('ord_txcol_b',   94042, 1, 'pending', 'txb@priklad.cz',      'czk', '{{"variable_symbol":"94042","order_total":1490}}'::jsonb),
              ('ord_conc_tx1',  94045, 1, 'pending', 'ctx1@priklad.cz',     'czk', '{{"variable_symbol":"94045","order_total":1490}}'::jsonb),
              ('ord_conc_tx2',  94046, 1, 'pending', 'ctx2@priklad.cz',     'czk', '{{"variable_symbol":"94046","order_total":1490}}'::jsonb),
              ('ord_conc_msg1', 94047, 1, 'pending', 'cmsg1@priklad.cz',    'czk', '{{"variable_symbol":"94047","order_total":1490}}'::jsonb),
              ('ord_conc_msg2', 94048, 1, 'pending', 'cmsg2@priklad.cz',    'czk', '{{"variable_symbol":"94048","order_total":1490}}'::jsonb);
            INSERT INTO {schema}.order_item (id, order_id, version, item_id, quantity, deleted_at) VALUES
              ('oi_r5_m53_v1',   'ord_mig_53',  1, 'oli_r3_c2', 1, NULL),
              ('oi_r5_m53_v2',   'ord_mig_53',  2, 'oli_r3_c1', 1, NULL),
              ('oi_r5_m53_v3a',  'ord_mig_53',  3, 'oli_r3_c1', 1, NULL),
              ('oi_r5_m53_v3b',  'ord_mig_53',  3, 'oli_r3_c2', 1, NULL),
              ('oi_r5_p53_v1',   'ord_pure_53', 1, 'oli_r3_c2', 1, NULL),
              ('oi_r5_p53_v2',   'ord_pure_53', 2, 'oli_r3_c1', 1, NULL),
              ('oi_r5_p53_v3a',  'ord_pure_53', 3, 'oli_r3_c1', 1, NULL),
              ('oi_r5_p53_v3b',  'ord_pure_53', 3, 'oli_r3_c2', 1, NULL);
            INSERT INTO {schema}.order_summary (id, order_id, version, totals, updated_at, deleted_at) VALUES
              ('os_r5_m53_v2', 'ord_mig_53',  2, '{{"current_order_total": 1490}}'::jsonb, NOW() - INTERVAL '1 day', NULL),
              ('os_r5_m53_v3', 'ord_mig_53',  3, '{{"current_order_total": 3890}}'::jsonb, NOW(), NULL),
              ('os_r5_p53_v2', 'ord_pure_53', 2, '{{"current_order_total": 1490}}'::jsonb, NOW() - INTERVAL '1 day', NULL),
              ('os_r5_p53_v3', 'ord_pure_53', 3, '{{"current_order_total": 3890}}'::jsonb, NOW(), NULL);
            INSERT INTO {schema}.polarita_cs_platby (tx_id, message_id, order_id, vs, amount_hellers, payment_date, sender_account, sender_name, raw_subject) VALUES
              ('TX-PG-MIG53-V2',  '<pgmig53-v2old@csas.cz>',  'ord_mig_53',  '94040', 149000, '2026-12-10', '111111/0100', 'Mig Klient', 'CS'),
              ('TX-PG-PURE53-V2', '<pgpure53-v2old@csas.cz>', 'ord_pure_53', '94043', 149000, '2026-12-10', '111111/0100', 'Pure 53',    'CS');
            """)

            # R5-1A + R5-5: Explicitní enrolled_courses=["AKAD-POUCENA"] s historickým v1 E2A (nezaplaceno)
            mig_moodle_skus: list[str] = []
            mig_mails: list[str] = []

            def mig_moodle(_c: str, p: dict[str, object]) -> dict[str, object]:
                mig_moodle_skus.append(str(p["course"]))
                return {"enrolled": True, "created_user": False, "created_enrolment": True, "already_enrolled": False, "username": str(p["email"]), "email": str(p["email"]), "course_shortname": str(p["course"]), "course_url": "https://akademie.polarita.cz/course/view.php?id=8"}

            _, av_mig = _make_standard_cs_avizo(amount_line="Částka: 2 400,00 Kč", vs="94040", tx_id="TX-PG-MIG53-V3", message_id="<pgmig53-v3@csas.cz>", imap_uid=6058, bank_confirmed=True)
            r_mig = info_posta.pair_cs_payment_avizo(
                av_mig,
                order_store=restarted_store,
                enrol_callback=lambda o, a, p: info_posta.enrol_paid_order_in_moodle(o, a, p, executor=mig_moodle, email_sender=lambda m: mig_mails.append(str(m["subject"])) or _ok_smtp_delivery(m)),
            )
            self.assertEqual(r_mig["status"], "paired_full", r_mig)
            self.assertTrue(r_mig["enrolment_triggered"], r_mig)
            self.assertTrue(r_mig["enrolment_completed"], r_mig)
            self.assertEqual(mig_moodle_skus, ["AKAD-E2A-ELEKTRO"], f"v1 E2A nesmí blokovat aktivaci v v3: {mig_moodle_skus}")
            self.assertEqual(len(mig_mails), 1, f"Musí odejít přesně 1 e-mail (jen pro E2A): {mig_mails}")
            self.assertIn("AKAD-E2A-ELEKTRO", mig_mails[0])
            mig_meta = json.loads(run_sql(f"SELECT metadata::text FROM {schema}.\"order\" WHERE id='ord_mig_53';"))
            mig_by_sku = mig_meta.get("cs_enrolment_by_sku") or {}
            self.assertIn("AKAD-POUCENA", mig_by_sku)
            self.assertIn("AKAD-E2A-ELEKTRO", mig_by_sku)
            self.assertFalse(mig_by_sku["AKAD-POUCENA"]["mailbox_delivered"])
            self.assertEqual(mig_by_sku["AKAD-POUCENA"]["delivery_stage"], "legacy_migrated_unverified")

            # R5-1B + R5-6: Čistá 5.3 metadata bez enrolled_courses a bez cs_access_email_* + Moodle už má Poučenou
            pure53_mails: list[str] = []

            def pure53_moodle(_c: str, p: dict[str, object]) -> dict[str, object]:
                sku = str(p["course"])
                if sku == "AKAD-POUCENA":
                    return {"enrolled": True, "created_user": False, "created_enrolment": False, "already_enrolled": True, "username": str(p["email"]), "email": str(p["email"]), "course_shortname": sku, "course_url": "https://akademie.polarita.cz/course/view.php?id=1"}
                return {"enrolled": True, "created_user": False, "created_enrolment": True, "already_enrolled": False, "username": str(p["email"]), "email": str(p["email"]), "course_shortname": sku, "course_url": "https://akademie.polarita.cz/course/view.php?id=2"}

            _, av_pure53 = _make_standard_cs_avizo(amount_line="Částka: 2 400,00 Kč", vs="94043", tx_id="TX-PG-PURE53-V3", message_id="<pgpure53-v3@csas.cz>", imap_uid=6062, bank_confirmed=True)
            r_pure53 = info_posta.pair_cs_payment_avizo(
                av_pure53,
                order_store=restarted_store,
                enrol_callback=lambda o, a, p: info_posta.enrol_paid_order_in_moodle(o, a, p, executor=pure53_moodle, email_sender=lambda m: pure53_mails.append(str(m["subject"])) or _ok_smtp_delivery(m)),
            )
            self.assertEqual(r_pure53["status"], "paired_full", r_pure53)
            self.assertTrue(r_pure53["enrolment_triggered"])
            self.assertTrue(r_pure53["enrolment_completed"])
            self.assertEqual(len(pure53_mails), 1, f"Čistá 5.3 nesmí poslat duplicitní e-mail pro Poučenou: {pure53_mails}")
            self.assertIn("AKAD-E2A-ELEKTRO", pure53_mails[0])
            pure53_meta = json.loads(run_sql(f"SELECT metadata::text FROM {schema}.\"order\" WHERE id='ord_pure_53';"))
            p53_pouc = pure53_meta["cs_enrolment_by_sku"]["AKAD-POUCENA"]
            self.assertFalse(p53_pouc["mailbox_delivered"])
            self.assertTrue(p53_pouc["relay_accepted"])
            self.assertEqual(p53_pouc["delivery_stage"], "legacy_53_already_enrolled")

            # R5-2: Chybějící/neznámá cena objednávky -> unknown_order_total_manual_review (3601, 0 zápisů, 0 aktivací)!
            noprice_enr: list[str] = []
            _, av_np = _make_standard_cs_avizo(amount_line="Částka: 100,00 Kč", vs="94044", tx_id="TX-PG-NOPRICE1", message_id="<pgnoprice1@csas.cz>", imap_uid=6063, bank_confirmed=True)
            for dr_np in (True, False):
                r_np = info_posta.pair_cs_payment_avizo(
                    av_np,
                    order_store=restarted_store,
                    dry_run=dr_np,
                    enrol_callback=lambda o, a, p: noprice_enr.append(o["id"]) or {"enrolled": True},
                )
                self.assertEqual(r_np["status"], "unknown_order_total_manual_review", r_np)
                self.assertFalse(r_np["matched"])
                self.assertEqual(r_np["target_agent_id"], "3601")
                self.assertIsNone(r_np["order_total_czk"])
            self.assertEqual(noprice_enr, [])
            self.assertEqual(run_sql(f"SELECT count(*) FROM {schema}.polarita_cs_platby WHERE order_id='ord_noprice';"), "0")

            # R4-3 + R5-3: Kolize tx_id / Message-ID jak napříč 2 objednávkami, tak na JEDNÉ objednávce (jiná částka 500 vs 990 nebo jiné tx_id u téhož Message-ID)!
            _, av_txa_500 = _make_standard_cs_avizo(amount_line="Částka: 500,00 Kč", vs="94041", tx_id="TX-PG-ONCE-A", message_id="<pgonce-a@csas.cz>", imap_uid=6059, bank_confirmed=True)
            r_txa = info_posta.pair_cs_payment_avizo(av_txa_500, order_store=restarted_store)
            self.assertEqual(r_txa["status"], "paired_partial")

            # Shodné tx_id na STEJNÉ objednávce, ale jiná částka (990 vs 500 Kč) -> konflikt 3601!
            _, av_txa_bad_amt = _make_standard_cs_avizo(amount_line="Částka: 990,00 Kč", vs="94041", tx_id="TX-PG-ONCE-A", message_id="<pgonce-a-alt@csas.cz>", imap_uid=6064, bank_confirmed=True)
            r_txa_bad1 = info_posta.pair_cs_payment_avizo(av_txa_bad_amt, order_store=restarted_store)
            self.assertEqual(r_txa_bad1["status"], "duplicate_tx_order_conflict_manual_review", r_txa_bad1)
            self.assertFalse(r_txa_bad1["matched"])
            self.assertEqual(r_txa_bad1["target_agent_id"], "3601")

            # Shodné Message-ID na STEJNÉ objednávce, ale jiné tx_id -> konflikt 3601!
            _, av_txa_bad_tx = _make_standard_cs_avizo(amount_line="Částka: 990,00 Kč", vs="94041", tx_id="TX-PG-ONCE-A2", message_id="<pgonce-a@csas.cz>", imap_uid=6065, bank_confirmed=True)
            r_txa_bad2 = info_posta.pair_cs_payment_avizo(av_txa_bad_tx, order_store=restarted_store)
            self.assertEqual(r_txa_bad2["status"], "duplicate_tx_order_conflict_manual_review", r_txa_bad2)
            self.assertFalse(r_txa_bad2["matched"])
            self.assertEqual(r_txa_bad2["target_agent_id"], "3601")

            # Napříč dvěma objednávkami (ord_txcol_b):
            _, av_txb_same_tx = _make_standard_cs_avizo(amount_line="Částka: 500,00 Kč", vs="94042", tx_id="TX-PG-ONCE-A", message_id="<pgonce-b1@csas.cz>", imap_uid=6060, bank_confirmed=True)
            r_txb1 = info_posta.pair_cs_payment_avizo(av_txb_same_tx, order_store=restarted_store)
            self.assertEqual(r_txb1["status"], "duplicate_tx_order_conflict_manual_review", r_txb1)
            self.assertFalse(r_txb1["matched"])
            self.assertFalse(r_txb1["duplicate"])
            self.assertEqual(r_txb1["target_agent_id"], "3601")

            _, av_txb_same_msg = _make_standard_cs_avizo(amount_line="Částka: 500,00 Kč", vs="94042", tx_id="TX-PG-ONCE-B2", message_id="<pgonce-a@csas.cz>", imap_uid=6061, bank_confirmed=True)
            r_txb2 = info_posta.pair_cs_payment_avizo(av_txb_same_msg, order_store=restarted_store)
            self.assertEqual(r_txb2["status"], "duplicate_tx_order_conflict_manual_review", r_txb2)
            self.assertFalse(r_txb2["matched"])
            self.assertFalse(r_txb2["duplicate"])
            self.assertEqual(r_txb2["target_agent_id"], "3601")

            self.assertEqual(run_sql(f"SELECT count(*) FROM {schema}.polarita_cs_platby WHERE order_id='ord_txcol_b';"), "0")
            txb_meta = json.loads(run_sql(f"SELECT metadata::text FROM {schema}.\"order\" WHERE id='ord_txcol_b';"))
            self.assertIsNone(txb_meta.get("cs_last_tx_id"))

            # R5-4: Souběh 2 vláken pro 2 RŮZNÁ VS se stejným bank_tx_id i se stejným Message-ID na živém PG 18.7!
            _, av_ctx1 = _make_standard_cs_avizo(amount_line="Částka: 1 490,00 Kč", vs="94045", tx_id="TX-PG-CONC-AB", message_id="<pgconc-tx1@csas.cz>", imap_uid=6066, bank_confirmed=True)
            _, av_ctx2 = _make_standard_cs_avizo(amount_line="Částka: 1 490,00 Kč", vs="94046", tx_id="TX-PG-CONC-AB", message_id="<pgconc-tx2@csas.cz>", imap_uid=6067, bank_confirmed=True)
            with ThreadPoolExecutor(max_workers=2) as pool_tx:
                f_tx1 = pool_tx.submit(info_posta.pair_cs_payment_avizo, av_ctx1, order_store=restarted_store)
                f_tx2 = pool_tx.submit(info_posta.pair_cs_payment_avizo, av_ctx2, order_store=restarted_store)
                res_ctx = [f_tx1.result(), f_tx2.result()]
            self.assertEqual(
                sorted(r["status"] for r in res_ctx),
                ["duplicate_tx_order_conflict_manual_review", "paired_full"],
                f"Souběh 2 VS se stejným tx_id musí dát 1× paired_full + 1× konflikt: {res_ctx}",
            )
            loser_ctx_id = [r["order_id"] for r in res_ctx if r["status"] == "duplicate_tx_order_conflict_manual_review"][0]
            self.assertEqual(run_sql(f"SELECT count(*) FROM {schema}.polarita_cs_platby WHERE order_id='{loser_ctx_id}';"), "0")
            loser_ctx_meta = json.loads(run_sql(f"SELECT metadata::text FROM {schema}.\"order\" WHERE id='{loser_ctx_id}';"))
            self.assertIsNone(loser_ctx_meta.get("cs_last_tx_id"), f"Porazená objednávka nesmí mít přepsaný cs_last_tx_id: {loser_ctx_meta}")

            _, av_cmsg1 = _make_standard_cs_avizo(amount_line="Částka: 1 490,00 Kč", vs="94047", tx_id="TX-PG-CMSG-1", message_id="<pgconc-shared@csas.cz>", imap_uid=6068, bank_confirmed=True)
            _, av_cmsg2 = _make_standard_cs_avizo(amount_line="Částka: 1 490,00 Kč", vs="94048", tx_id="TX-PG-CMSG-2", message_id="<pgconc-shared@csas.cz>", imap_uid=6069, bank_confirmed=True)
            with ThreadPoolExecutor(max_workers=2) as pool_msg:
                f_m1 = pool_msg.submit(info_posta.pair_cs_payment_avizo, av_cmsg1, order_store=restarted_store)
                f_m2 = pool_msg.submit(info_posta.pair_cs_payment_avizo, av_cmsg2, order_store=restarted_store)
                res_cmsg = [f_m1.result(), f_m2.result()]
            self.assertEqual(
                sorted(r["status"] for r in res_cmsg),
                ["duplicate_tx_order_conflict_manual_review", "paired_full"],
                f"Souběh 2 VS se stejným Message-ID musí dát 1× paired_full + 1× konflikt: {res_cmsg}",
            )
            loser_cmsg_id = [r["order_id"] for r in res_cmsg if r["status"] == "duplicate_tx_order_conflict_manual_review"][0]
            self.assertEqual(run_sql(f"SELECT count(*) FROM {schema}.polarita_cs_platby WHERE order_id='{loser_cmsg_id}';"), "0")
            loser_cmsg_meta = json.loads(run_sql(f"SELECT metadata::text FROM {schema}.\"order\" WHERE id='{loser_cmsg_id}';"))
            self.assertIsNone(loser_cmsg_meta.get("cs_last_tx_id"), f"Porazená objednávka nesmí mít přepsaný cs_last_tx_id: {loser_cmsg_meta}")

            # R3-4: Explicitní DSN mailbox_delivered=True -> cs_access_email_delivered=True + mailbox_delivery_confirmed!
            _, av_dsn = _make_standard_cs_avizo(amount_line="Částka: 1 490,00 Kč", vs="94035", tx_id="TX-PG-DSN1", message_id="<pgdsn1@csas.cz>", imap_uid=6057, bank_confirmed=True)
            r_dsn = info_posta.pair_cs_payment_avizo(
                av_dsn,
                order_store=restarted_store,
                enrol_callback=lambda o, a, p: info_posta.enrol_paid_order_in_moodle(
                    o, a, p,
                    executor=ed2_moodle,
                    email_sender=lambda m: {**_ok_smtp_delivery(m), "dsn_delivered": True, "delivery_proof_type": "dsn"},
                ),
            )
            self.assertEqual(r_dsn["status"], "paired_full")
            self.assertTrue(r_dsn["access_email_relay_accepted"])
            self.assertTrue(r_dsn["access_email_delivered"])
            self.assertEqual(r_dsn["access_email_delivery_stage"], "mailbox_delivery_confirmed")
            dsn_meta = json.loads(run_sql(f"SELECT metadata::text FROM {schema}.\"order\" WHERE id='ord_dsn_ok';"))
            self.assertTrue(dsn_meta["cs_access_email_delivered"])
            self.assertEqual(dsn_meta["cs_access_email_delivery_stage"], "mailbox_delivery_confirmed")

            # R3-2: Fronta 205 pending avíz na živém PG 18.7 (201. je platná) -> keyset stránkování bez LIMIT 200 uváznutí + přesný COUNT!
            run_sql(f"""
            DELETE FROM {schema}.polarita_cs_unmatched_aviza;
            INSERT INTO {schema}.polarita_cs_unmatched_aviza (tx_id, message_id, vs, avizo_json, status, created_at)
            SELECT
              'TX-Q205-' || LPAD(g::text, 3, '0'),
              '<q205-' || g::text || '@csas.cz>',
              CASE WHEN g = 201 THEN '94201' ELSE (990000 + g)::text END,
              jsonb_build_object(
                'tx_id', 'TX-Q205-' || LPAD(g::text, 3, '0'),
                'message_id', '<q205-' || g::text || '@csas.cz>',
                'imap_uid', 8000 + g,
                'account', '6359094389/0800',
                'direction', 'credit',
                'amount_hellers', 149000,
                'amount_czk', 1490.0,
                'currency', 'CZK',
                'vs', CASE WHEN g = 201 THEN '94201' ELSE (990000 + g)::text END,
                'ks', '', 'ss', '', 'payment_date', '2026-12-14',
                'sender_account', '111111/0100', 'sender_name', 'Klient',
                'message_for_recipient', '', 'raw_subject', 'CS',
                'has_bank_tx_id', true, 'mail_origin_verified', true,
                'bank_settlement_confirmed', true, 'settlement_source', 'bank_api_confirmed',
                'trust_reason', 'bank_settlement_confirmed', 'amount_conflict', false, 'amount_conflict_reason', ''
              ),
              'pending',
              NOW() - ((210 - g) || ' seconds')::interval
            FROM generate_series(1, 205) AS g;
            """)
            self.assertEqual(restarted_store.count_pending_unmatched_aviza(), 205)
            all_205 = restarted_store.list_pending_unmatched_aviza()
            self.assertEqual(len(all_205), 205)
            self.assertIn("TX-Q205-201", [a.tx_id for a in all_205])
            p1, cur1 = restarted_store.list_pending_unmatched_aviza_page(batch_size=200)
            self.assertEqual(len(p1), 200)
            self.assertIsNotNone(cur1)
            assert cur1 is not None
            p2, cur2 = restarted_store.list_pending_unmatched_aviza_page(batch_size=200, after_created_at=cur1[0], after_tx_id=cur1[1])
            self.assertEqual(len(p2), 5)
            self.assertIsNone(cur2)
            self.assertIn("TX-Q205-201", [a.tx_id for a in p2])
            # Ponech 6 položek (vč. 201. platné na konci) a ověř skutečný více-stránkový průchod reprocess_pending_unmatched_aviza (batch_size=2)!
            run_sql(f"DELETE FROM {schema}.polarita_cs_unmatched_aviza WHERE tx_id NOT IN ('TX-Q205-001','TX-Q205-002','TX-Q205-003','TX-Q205-004','TX-Q205-201','TX-Q205-205');")
            q201_enr: list[str] = []
            rep_paged = info_posta.reprocess_pending_unmatched_aviza(
                order_store=restarted_store,
                enrol_callback=lambda o, a, p: q201_enr.append(o["id"]) or {"enrolled": True},
                batch_size=2,
            )
            self.assertEqual(rep_paged["checked"], 6)
            self.assertEqual(rep_paged["resolved"], 1)
            self.assertEqual(rep_paged["remaining"], 5)
            self.assertEqual(q201_enr, ["ord_q201"])

            # R3-3: Read-only náhled na čistém prázdném schématu NESMÍ vytvořit žádnou DDL tabulku (funguje i pod default_transaction_read_only=on)!
            ro_schema = f"polarita_ro_54_{secrets.token_hex(4)}"
            try:
                run_sql(f"CREATE SCHEMA {ro_schema};")
                def run_sql_ro(stmt: str) -> str:
                    return run_sql("SET default_transaction_read_only = on;\n" + stmt)
                ro_store = info_posta.PgMedusaOrderPaymentStore(psql_runner=run_sql_ro, schema=ro_schema)
                self.assertEqual(ro_store.list_awaiting_bank_settlement_aviza(), [])
                self.assertEqual(ro_store.list_pending_unmatched_aviza(), [])
                self.assertEqual(ro_store.count_pending_unmatched_aviza(), 0)
                self.assertIsNone(ro_store.get_unmatched_avizo("TX-ABSENT"))
                self.assertEqual(ro_store.find_orders_by_vs("99999"), [])
                self.assertFalse(ro_store.has_payment_tx(tx_id="TX-ABSENT"))
                ro_dry = info_posta.confirm_bank_settlement("TX-ABSENT", order_store=ro_store, dry_run=True)
                self.assertFalse(ro_dry["ok"])
                self.assertFalse(ro_dry["confirmed"])
                self.assertEqual(
                    run_sql(f"SELECT count(*) FROM pg_tables WHERE schemaname = '{ro_schema}';"),
                    "0",
                )
            finally:
                try:
                    run_sql(f"DROP SCHEMA IF EXISTS {ro_schema} CASCADE;")
                except Exception:
                    pass
        finally:
            try:
                run_sql(f"DROP SCHEMA IF EXISTS {schema} CASCADE;")
            except Exception:
                pass

    @unittest.skipUnless(_can_reach_live_pg("db_eshop"), "Živý PostgreSQL postgres-test není dostupný nebo je nastaven POLARITA_SKIP_LIVE_PG=1")
    def test_live_pg187_crossed_tx_identity_and_null_unit_price_guard(self) -> None:
        """Cílený živý PG 18.7 test: zkřížená identita TX-A+MSG-B i TX-B+MSG-A (oba směry konflikt) + NULL unit_price guard."""
        schema = f"polarita_test_54c_{secrets.token_hex(4)}"
        prefix = _pg_cmd_prefix("db_eshop")

        def run_sql(sql: str) -> str:
            done = subprocess.run(prefix, input=sql, capture_output=True, text=True, timeout=45)
            if done.returncode != 0:
                raise RuntimeError(f"PG SQL chyba: {(done.stderr or done.stdout).strip()}")
            return done.stdout.strip()

        try:
            run_sql(f"""
            CREATE SCHEMA {schema};
            CREATE TYPE {schema}.order_status_enum AS ENUM ('pending', 'completed', 'draft', 'archived', 'canceled', 'requires_action');
            CREATE TABLE {schema}."order" (
                id TEXT PRIMARY KEY,
                display_id INTEGER NOT NULL,
                version INTEGER NOT NULL DEFAULT 1,
                status {schema}.order_status_enum NOT NULL DEFAULT 'pending',
                email TEXT,
                currency_code TEXT NOT NULL DEFAULT 'czk',
                metadata JSONB,
                created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                deleted_at TIMESTAMPTZ
            );
            CREATE TABLE {schema}.order_line_item (
                id TEXT PRIMARY KEY,
                title TEXT NOT NULL,
                variant_sku TEXT,
                unit_price NUMERIC,
                deleted_at TIMESTAMPTZ
            );
            CREATE TABLE {schema}.order_item (
                id TEXT PRIMARY KEY,
                order_id TEXT NOT NULL,
                version INTEGER NOT NULL DEFAULT 1,
                item_id TEXT NOT NULL,
                quantity INTEGER NOT NULL DEFAULT 1,
                deleted_at TIMESTAMPTZ
            );
            CREATE TABLE {schema}.order_summary (
                id TEXT PRIMARY KEY,
                order_id TEXT NOT NULL,
                version INTEGER NOT NULL DEFAULT 1,
                totals JSONB NOT NULL,
                updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                deleted_at TIMESTAMPTZ
            );
            INSERT INTO {schema}."order" (id, display_id, version, status, email, currency_code, metadata) VALUES
              ('ord_xa',    95108, 1, 'pending', 'xa@priklad.cz',    'czk', '{{"variable_symbol":"95108","order_total":1490}}'::jsonb),
              ('ord_xb',    95109, 1, 'pending', 'xb@priklad.cz',    'czk', '{{"variable_symbol":"95109","order_total":1490}}'::jsonb),
              ('ord_nullp', 95110, 1, 'pending', 'nullp@priklad.cz', 'czk', '{{"variable_symbol":"95110","order_total":1490,"total":1490}}'::jsonb);
            INSERT INTO {schema}.order_line_item (id, title, variant_sku, unit_price, deleted_at) VALUES
              ('oli_np1', 'Osoba poučená',      'AKAD-POUCENA',     1490, NULL),
              ('oli_np2', 'Elektrotechnik E2A', 'AKAD-E2A-ELEKTRO', NULL, NULL);
            INSERT INTO {schema}.order_item (id, order_id, version, item_id, quantity, deleted_at) VALUES
              ('oi_np1', 'ord_nullp', 1, 'oli_np1', 1, NULL),
              ('oi_np2', 'ord_nullp', 1, 'oli_np2', 1, NULL);
            """)
            store = info_posta.PgMedusaOrderPaymentStore(psql_runner=run_sql, schema=schema)

            # 1. Dvě samostatné částečné platby A (TX-A, MSG-A, VS 95108) a B (TX-B, MSG-B, VS 95109) po 500 Kč
            _, av_a = _make_standard_cs_avizo(amount_line="Částka: 500,00 Kč", vs="95108", tx_id="TX-CROSS-A", message_id="<cross-a@csas.cz>", imap_uid=9701, bank_confirmed=True)
            _, av_b = _make_standard_cs_avizo(amount_line="Částka: 500,00 Kč", vs="95109", tx_id="TX-CROSS-B", message_id="<cross-b@csas.cz>", imap_uid=9702, bank_confirmed=True)
            self.assertEqual(info_posta.pair_cs_payment_avizo(av_a, order_store=store)["status"], "paired_partial")
            self.assertEqual(info_posta.pair_cs_payment_avizo(av_b, order_store=store)["status"], "paired_partial")

            # 2. Zkřížené kombinace v OBOU směrech (TX-A + MSG-B + VS-A i TX-B + MSG-A + VS-B) -> VŽDY konflikt 3601!
            _, av_ab = _make_standard_cs_avizo(amount_line="Částka: 500,00 Kč", vs="95108", tx_id="TX-CROSS-A", message_id="<cross-b@csas.cz>", imap_uid=9703, bank_confirmed=True)
            _, av_ba = _make_standard_cs_avizo(amount_line="Částka: 500,00 Kč", vs="95109", tx_id="TX-CROSS-B", message_id="<cross-a@csas.cz>", imap_uid=9704, bank_confirmed=True)
            for av_cross in (av_ab, av_ba):
                for dr in (True, False):
                    rc = info_posta.pair_cs_payment_avizo(av_cross, order_store=store, dry_run=dr)
                    self.assertEqual(rc["status"], "duplicate_tx_order_conflict_manual_review", f"dry_run={dr}: {rc}")
                    self.assertFalse(rc["matched"])
                    self.assertFalse(rc["duplicate"])
                    self.assertEqual(rc["target_agent_id"], "3601")
            self.assertEqual(run_sql(f"SELECT count(*) FROM {schema}.polarita_cs_platby;"), "2")

            # 3. Dvě položky bez order_summary, jedna s unit_price = NULL -> neznámá cena (nikoli částečný SUM 1490)!
            np_calls: list[str] = []
            _, av_np = _make_standard_cs_avizo(amount_line="Částka: 1 490,00 Kč", vs="95110", tx_id="TX-NULLP-1", message_id="<nullp1@csas.cz>", imap_uid=9705, bank_confirmed=True)
            for dr in (True, False):
                r_np = info_posta.pair_cs_payment_avizo(
                    av_np,
                    order_store=store,
                    dry_run=dr,
                    enrol_callback=lambda o, a, p: np_calls.append(o["id"]) or {"enrolled": True},
                )
                self.assertEqual(r_np["status"], "unknown_order_total_manual_review", f"dry_run={dr}: {r_np}")
                self.assertFalse(r_np["matched"])
                self.assertEqual(r_np["target_agent_id"], "3601")
                self.assertIsNone(r_np["order_total_czk"])
            self.assertEqual(np_calls, [])
            self.assertEqual(run_sql(f"SELECT count(*) FROM {schema}.polarita_cs_platby WHERE order_id='ord_nullp';"), "0")
        finally:
            try:
                run_sql(f"DROP SCHEMA IF EXISTS {schema} CASCADE;")
            except Exception:
                pass


class TestPoints5And6NodeRuntimeAndIsdoc(unittest.TestCase):
    """Body 5 a 6: Chybějící částka po reloadu, kolize VS v klientu i Meduse, `<VariableSymbol>` v `tisk.py`."""

    def test_static_guards_and_isdoc_variable_symbol(self) -> None:
        self.assertIn('src="./nakup.js?v=20261214i2"', OBCHOD_ASTRO.read_text(encoding="utf-8"))
        self.assertIn("resolveHistoricalVsOrThrow", VS_EVIDENCE_TS.read_text(encoding="utf-8"))
        self.assertIn("resolveHistoricalVsOrThrow", MIDDLEWARES_TS.read_text(encoding="utf-8"))
        self.assertIn("resolveHistoricalVsOrThrow", ROUTE_TS.read_text(encoding="utf-8"))

        # `tisk.py` + `publikace.py`: ISDOC XML + <VariableSymbol> + kontrola rozporu dvou VS polí v jedné objednávce
        self.assertIn("dopln_variable_symbol_do_isdoc", PUBLIKACE_PY.read_text(encoding="utf-8"))
        self.assertIn("sestav_isdoc_s_vs", PUBLIKACE_PY.read_text(encoding="utf-8"))
        vzory = json.loads((FINANCE_DIR / "polozky-test.json").read_bytes())
        raw_xml = isdoc.sestav("FAK-2026-00001", "00000000-0000-4000-8000-000000000001", "POL-2026-00008", vzory["kladny"])
        self.assertIsNone(tisk.extract_isdoc_variable_symbol(raw_xml))
        with_vs = tisk.dopln_variable_symbol_do_isdoc(raw_xml, testovaci=True)
        self.assertEqual(tisk.extract_isdoc_variable_symbol(with_vs), "202600001")
        data, spayd = tisk.model(with_vs, "POL-2026-00008")
        self.assertEqual(data["vs"], "202600001")
        self.assertIn("*X-VS:202600001*", spayd)

        # P1(5): Jediná zakázka E2E: objednávka -> autoritativní VS 74601 -> ISDOC XML -> tisk.model -> SPAYD QR
        order_74601 = {
            "id": "ord_e2e_74601",
            "display_id": 74601,
            "metadata": {"variable_symbol": "74601"},
        }
        with tisk.VsEvidenceLedger() as ledger:
            e2e_xml = publikace.sestav_isdoc_s_vs(
                "FAK-2026-00001",
                "00000000-0000-4000-8000-000000000001",
                "POL-2026-00008",
                vzory["kladny"],
                order=order_74601,
                vs_ledger=ledger,
                testovaci=True,
            )
            self.assertEqual(tisk.extract_isdoc_variable_symbol(e2e_xml), "74601")
            self.assertEqual(tisk.extract_isdoc_iban(e2e_xml), tisk.TEST_IBAN)
            # XSD ověření, pokud je schéma v prostředí nebo v cache a je dostupný lxml
            schema_path = os.environ.get("POLARITA_ISDOC_SCHEMA") or "/tmp/polarita-isdoc-cache/isdoc-invoice-6.0.2.xsd"
            if Path(schema_path).is_file():
                try:
                    from lxml import etree  # noqa: PLC0415
                except ImportError:
                    import xml.etree.ElementTree as std_et  # noqa: PLC0415
                    std_et.fromstring(e2e_xml)
                else:
                    xsd = etree.XMLSchema(etree.parse(schema_path))
                    xsd.assertValid(etree.fromstring(e2e_xml))
            data_e2e, spayd_e2e = tisk.model(e2e_xml, "POL-2026-00008", vs_ledger=ledger, order=order_74601)
            self.assertEqual(data_e2e["vs"], "74601")
            self.assertIn("*X-VS:74601*", spayd_e2e)
            self.assertIn(f"ACC:{tisk.TEST_IBAN}", spayd_e2e)
            # Také bez předání `order` musí `tisk.model` přijmout `<VariableSymbol>74601</VariableSymbol>` z XML!
            data_xml_only, spayd_xml_only = tisk.model(e2e_xml, "POL-2026-00008")
            self.assertEqual(data_xml_only["vs"], "74601")
            self.assertEqual(spayd_xml_only, spayd_e2e)

        # Rozporný <VariableSymbol> v XML proti autoritativnímu VS -> VsCollisionError!
        tampered = with_vs.replace(b"<VariableSymbol>202600001</VariableSymbol>", b"<VariableSymbol>999999999</VariableSymbol>")
        with self.assertRaises(tisk.VsCollisionError):
            tisk.model(tampered, "POL-2026-00008", authoritative_vs="202600001")

        # Rozporný IBAN v TEST ISDOC XML (ostrý účet vs TEST QR účet) -> ValueError!
        wrong_iban_xml = with_vs.replace(tisk.TEST_IBAN.encode("ascii"), tisk.POLARITA_IBAN.encode("ascii"))
        with self.assertRaises(ValueError):
            tisk.model(wrong_iban_xml, "POL-2026-00008")

        # Rozpor dvou polí uvnitř jedné objednávky -> VsCollisionError!
        with self.assertRaises(tisk.VsCollisionError):
            tisk.resolve_authoritative_vs({
                "id": "ord_split",
                "display_id": 99450,
                "metadata": {"variable_symbol": "74611", "vs": "74612"},
            })

        # R3-7: Jednotná validace VS v `publikace.py` a `tisk.py`:
        # - Rozpor `vs="74601"` vs `variable_symbol="84601"` v podkladu -> VsCollisionError!
        podklad_conflict = dict(vzory["kladny"], vs="74601", variable_symbol="84601")
        with self.assertRaises(tisk.VsCollisionError):
            publikace.sestav_isdoc_s_vs(
                "FAK-2026-00099", "00000000-0000-4000-8000-000000000099", "POL-2026-00099", podklad_conflict, testovaci=True
            )
        # - Samotné `payment_vs="74601"` v podkladu je plně uznáno napříč ISDOC XML, tisk.model i SPAYD QR!
        podklad_payment_vs = dict(vzory["kladny"], payment_vs="74601")
        xml_pvs = publikace.sestav_isdoc_s_vs(
            "FAK-2026-00099", "00000000-0000-4000-8000-000000000099", "POL-2026-00099", podklad_payment_vs, testovaci=True
        )
        self.assertEqual(tisk.extract_isdoc_variable_symbol(xml_pvs), "74601")
        data_pvs, spayd_pvs = tisk.model(xml_pvs, "POL-2026-00099")
        self.assertEqual(data_pvs["vs"], "74601")
        self.assertIn("*X-VS:74601*", spayd_pvs)
        # - Neplatné / příliš dlouhé VS (`bad_vs`, `long_vs`, `bad_server_vs`) vyhodí ValueError bez tichého přepisu!
        for bad_val in ("abc-74601", "12345678901", "0"):
            with self.assertRaises(ValueError):
                publikace.sestav_isdoc_s_vs(
                    "FAK-2026-00099", "00000000-0000-4000-8000-000000000099", "POL-2026-00099", vzory["kladny"], vs=bad_val, testovaci=True
                )
        with self.assertRaises(ValueError):
            tisk.resolve_authoritative_vs({"id": "ord_bad_vs", "display_id": 91001, "metadata": {"vs": "bad-vs"}})
        # - `zverejni()` a `vyrob_export_faktury()` přijímají `order` / `orders_by_variant`
        pub_src = PUBLIKACE_PY.read_text(encoding="utf-8")
        self.assertIn("orders_by_variant", pub_src)
        self.assertIn("vyrob_export_faktury", pub_src)
        # - End-to-end export faktury s novou identitou a předaným VS objednávky (včetně XSD + PDF + optického čtení QR, pokud je dostupný Typst/ZBar)
        new_order_e2e = {"id": "ord_new_export_74609", "display_id": 74609, "metadata": {"payment_vs": "74609"}}
        with tisk.VsEvidenceLedger() as ledger_e2e:
            xml_exp = publikace.sestav_isdoc_s_vs(
                "FAK-2026-00098",
                "00000000-0000-4000-8000-000000000098",
                "POL-2026-00098",
                vzory["kladny"],
                order=new_order_e2e,
                vs_ledger=ledger_e2e,
                testovaci=True,
            )
            self.assertEqual(tisk.extract_isdoc_variable_symbol(xml_exp), "74609")
            data_exp, spayd_exp = tisk.model(xml_exp, "POL-2026-00098", vs_ledger=ledger_e2e, order=new_order_e2e)
            self.assertEqual(data_exp["vs"], "74609")
            self.assertIn("*X-VS:74609*", spayd_exp)
            if shutil.which("typst") and shutil.which("zbarimg") and shutil.which("pdftoppm"):
                schema_opt = os.environ.get("POLARITA_ISDOC_SCHEMA") or "/tmp/polarita-isdoc-cache/isdoc-invoice-6.0.2.xsd"
                raw_out, pdf_out, ubl_out = publikace.vyrob_export_faktury(
                    "FAK-2026-00098",
                    "00000000-0000-4000-8000-000000000098",
                    "POL-2026-00098",
                    vzory["kladny"],
                    schema=schema_opt if Path(schema_opt).is_file() else None,
                    order=new_order_e2e,
                    vs_ledger=ledger_e2e,
                    testovaci=True,
                )
                self.assertEqual(tisk.extract_isdoc_variable_symbol(raw_out), "74609")
                self.assertTrue(pdf_out.startswith(b"%PDF"))
                self.assertIn(b"FAK-2026-00098", ubl_out)

        # R4-5: `vyrob_export_faktury(vs="74601", vs_ledger=nový)` bez `order`/`order_ref` nesmí vyvolat falešnou samo-kolizi!
        with tisk.VsEvidenceLedger() as ledger_no_order:
            xml_no_order = publikace.sestav_isdoc_s_vs(
                "FAK-2026-00098",
                "00000000-0000-4000-8000-000000000098",
                "POL-2026-00008",
                vzory["kladny"],
                vs="74601",
                vs_ledger=ledger_no_order,
                testovaci=True,
            )
            self.assertEqual(tisk.extract_isdoc_variable_symbol(xml_no_order), "74601")
            data_no_order, spayd_no_order = tisk.model(xml_no_order, "POL-2026-00008", vs_ledger=ledger_no_order)
            self.assertEqual(data_no_order["vs"], "74601")
            self.assertIn("*X-VS:74601*", spayd_no_order)
            # Jiná faktura se stejným VS 74601 ve stejném ledgeru STÁLE vyhodí VsCollisionError!
            with self.assertRaises(tisk.VsCollisionError):
                publikace.sestav_isdoc_s_vs(
                    "FAK-2026-00099",
                    "00000000-0000-4000-8000-000000000099",
                    "POL-2026-00008",
                    vzory["kladny"],
                    vs="74601",
                    vs_ledger=ledger_no_order,
                    testovaci=True,
                )
        if shutil.which("typst") and shutil.which("zbarimg") and shutil.which("pdftoppm"):
            schema_opt2 = os.environ.get("POLARITA_ISDOC_SCHEMA") or "/tmp/polarita-isdoc-cache/isdoc-invoice-6.0.2.xsd"
            with tisk.VsEvidenceLedger() as ledger_export_no_order:
                raw_no_ord, pdf_no_ord, ubl_no_ord = publikace.vyrob_export_faktury(
                    "FAK-2026-00098",
                    "00000000-0000-4000-8000-000000000098",
                    "POL-2026-00008",
                    vzory["kladny"],
                    schema=schema_opt2 if Path(schema_opt2).is_file() else None,
                    vs="74601",
                    vs_ledger=ledger_export_no_order,
                    testovaci=True,
                )
                self.assertEqual(tisk.extract_isdoc_variable_symbol(raw_no_ord), "74601")
                self.assertTrue(pdf_no_ord.startswith(b"%PDF"))
                self.assertIn(b"FAK-2026-00098", ubl_no_ord)

    @unittest.skipUnless(LOCAL_NODE is not None or _can_reach_hq_node(), "Node.js runtime není dostupný.")
    def test_node_runtime_missing_amount_and_vs_collisions(self) -> None:
        script = r"""
const assert = require("assert");
const fs = require("fs");
const os = require("os");
const path = require("path");
const vm = require("vm");
const { pathToFileURL } = require("url");

const input = JSON.parse(fs.readFileSync(0, "utf8"));
const nakupCode = input.nakup_js;
const vsCode = input.vs_evidence_ts;

function makeNode(id, tag, registry) {
    const n = {
        id: id || "",
        tagName: (tag || "div").toUpperCase(),
        _textContent: "",
        get textContent() { return this._textContent; },
        set textContent(v) { this._textContent = v == null ? "" : String(v); this.children = []; },
        value: "", placeholder: "", href: "", hidden: false, disabled: false, type: "", className: "",
        dataset: {}, children: [], listeners: {}, attrs: {}, onclick: null,
        appendChild(c) { this.children.push(c); return c; },
        addEventListener(e, fn) { (this.listeners[e] = this.listeners[e] || []).push(fn); },
        setAttribute(k, v) { this.attrs[k] = String(v); },
        getAttribute(k) { return this.attrs[k] || null; },
        focus() {}, scrollIntoView() {},
    };
    if (id && registry) registry.set(id, n);
    return n;
}

function collectText(node) {
    if (!node) return "";
    return (node.textContent || "") + " " + (node.children || []).map(collectText).join(" ");
}

function findNodes(node, pred, acc) {
    acc = acc || [];
    if (!node) return acc;
    if (pred(node)) acc.push(node);
    (node.children || []).forEach((c) => findNodes(c, pred, acc));
    return acc;
}

function createShopHarness(fetchImpl, sessionMap, localMap, search) {
    const elements = new Map();
    [
        "katalog", "katalog-seznam", "kosik", "kosik-polozky", "kosik-vice-mist", "kosik-souhrn",
        "doprava", "celkem", "zakaznik-email", "zakaznik-jmeno",
        "odeslat", "odeslat-chyba", "odeslat-stav", "odeslat-opakovat-box", "odeslat-znovu",
        "potvrzeno", "potvrzeno-stav-platby", "doklad", "potvrzeno-detail",
        "potvrzeno-platba", "potvrzeno-kroky", "znovu-poslat-pristup", "otevrit-kurz-odkaz",
        "znovu-poslat-panel", "dohledani-objednavky", "dohledat-form", "posledni-objednavka-box",
        "dohledat-cislo", "dohledat-email", "dohledat-btn", "dohledat-vysledek",
        "novy", "opakovat", "stav"
    ].forEach((id) => {
        const node = makeNode(id, "div", elements);
        if (id === "potvrzeno" || id === "kosik" || id === "posledni-objednavka-box") node.hidden = true;
    });
    const sMap = sessionMap || new Map();
    const lMap = localMap || new Map();
    const sandbox = {
        console, Intl, URL, URLSearchParams, Set, Map, Error, Number, String, Array, Object, JSON, Math, Date,
        encodeURIComponent, setTimeout,
        performance: { now() { return 100; } },
        window: { location: { hostname: "www.polarita.cz", pathname: "/obchod/", search: search || "", hash: "" }, history: { replaceState() {} } },
        sessionStorage: {
            getItem(k) { return sMap.has(k) ? sMap.get(k) : null; },
            setItem(k, v) { sMap.set(k, String(v)); },
            removeItem(k) { sMap.delete(k); },
        },
        localStorage: {
            getItem(k) { return lMap.has(k) ? lMap.get(k) : null; },
            setItem(k, v) { lMap.set(k, String(v)); },
            removeItem(k) { lMap.delete(k); },
        },
        document: {
            getElementById(id) { return elements.get(id) || null; },
            createElement(tag) { return makeNode("", tag, null); },
            createElementNS(_ns, tag) { return makeNode("", tag, null); },
            querySelectorAll() { return []; },
        },
        fetch: fetchImpl,
    };
    vm.createContext(sandbox);
    const savedOdeslat = elements.get("odeslat");
    elements.delete("odeslat");
    vm.runInContext(nakupCode, sandbox);
    elements.set("odeslat", savedOdeslat);
    vm.runInContext('config = { publishable: "pk_test", region_id: "reg_cz" };', sandbox);
    return { sandbox, elements, sMap, lMap };
}

(async () => {
    // === 1. BOD 5: Chybějící částka po reloadu v PŮVODNÍM profilu (localStorage má 1 490 Kč) ===
    const savedUnpaid = {
        id: "ord_missing_amt",
        display_id: 96001,
        total: 1490,
        currency_code: "czk",
        payment_status: "unpaid",
        email: "klient@priklad.cz",
        vs: "96001",
        variable_symbol: "96001",
        metadata: { variable_symbol: "96001" },
        items: [{ title: "Školení osob poučených", sku: "AKAD-POUCENA", quantity: 1 }],
    };
    const origSession = new Map([["polarita-obchod-v2", JSON.stringify({ order: savedUnpaid })]]);
    const origLocal = new Map([["polarita-obchod-posledni-objednavka-v1", JSON.stringify(savedUnpaid)]]);
    const missingAmountFetch = async (url) => {
        if (url === "./katalog.json") return { ok: true, status: 200, json: async () => ({ publishable: "pk_test", region_id: "reg_cz" }) };
        if (url.startsWith("/store/products?")) return { ok: true, status: 200, json: async () => ({ products: [] }) };
        if (url.startsWith("/store/orders/ord_missing_amt?")) {
            // Server vrátí aktivní objednávku BEZ total / summary!
            return {
                ok: true, status: 200,
                json: async () => ({
                    order: {
                        id: "ord_missing_amt",
                        display_id: 96001,
                        status: "pending",
                        payment_status: "awaiting",
                        currency_code: "czk",
                        metadata: { variable_symbol: "96001" },
                    },
                }),
            };
        }
        throw new Error("Unexpected URL in missingAmountFetch: " + url);
    };

    const hOrig = createShopHarness(missingAmountFetch, origSession, origLocal, "");
    await hOrig.sandbox.load();
    const payOrig = hOrig.elements.get("potvrzeno-platba");
    assert.strictEqual(findNodes(payOrig, (n) => n.tagName === "SVG").length, 0, "Původní profil nesmí zobrazit QR ze starého localStorage!");
    assert.strictEqual(findNodes(payOrig, (n) => n.id === "znovu-overit-platbu").length, 1, "Musí nabídnout #znovu-overit-platbu!");
    const origAllText = collectText(hOrig.elements.get("potvrzeno"));
    assert.ok(!origAllText.includes("6359094389/0800"), "Nesmí zobrazit ruční platební údaje účtu: " + origAllText);
    assert.ok(!origAllText.includes("1 490") && !origAllText.includes("1\u00a0490"), "Nesmí převzít starých 1 490 Kč: " + origAllText);
    assert.ok(!origAllText.includes("0 Kč") && !origAllText.includes("0\u00a0Kč"), "Nesmí tvrdit 0 Kč: " + origAllText);

    // === 2. BOD 5: Stejná neúplná odpověď v ČISTÉM profilu (?order=ord_missing_amt, prázdný localStorage) ===
    const hClean = createShopHarness(missingAmountFetch, new Map(), new Map(), "?order=ord_missing_amt");
    await hClean.sandbox.load();
    const payClean = hClean.elements.get("potvrzeno-platba");
    assert.strictEqual(findNodes(payClean, (n) => n.tagName === "SVG").length, 0, "Čistý profil nesmí zobrazit QR!");
    assert.strictEqual(findNodes(payClean, (n) => n.id === "znovu-overit-platbu").length, 1, "Čistý profil musí nabídnout #znovu-overit-platbu!");
    const cleanAllText = collectText(hClean.elements.get("potvrzeno"));
    assert.ok(!cleanAllText.includes("0 Kč") && !cleanAllText.includes("0\u00a0Kč"), "Čistý profil nesmí hlásit 0 Kč: " + cleanAllText);
    assert.ok(!cleanAllText.includes("6359094389/0800"), "Čistý profil nesmí zobrazit ruční platební údaje: " + cleanAllText);

    // === 3. BOD 6 (klient): Dvě kolidující historické objednávky (obě mají metadata.vs="74609") -> /store/polarita-vs 409 -> 0 QR! ===
    let vsCalls = 0;
    const collisionFetch = async (url) => {
        if (url === "./katalog.json") return { ok: true, status: 200, json: async () => ({ publishable: "pk_test", region_id: "reg_cz" }) };
        if (url.startsWith("/store/products?")) return { ok: true, status: 200, json: async () => ({ products: [] }) };
        if (url.startsWith("/store/orders/ord_col_")) {
            const oid = url.includes("ord_col_1") ? "ord_col_1" : "ord_col_2";
            const disp = oid === "ord_col_1" ? 96011 : 96012;
            return {
                ok: true, status: 200,
                json: async () => ({
                    order: {
                        id: oid,
                        display_id: disp,
                        total: 1490,
                        currency_code: "czk",
                        status: "pending",
                        payment_status: "not_paid",
                        metadata: oid === "ord_col_1" ? { vs: "74609" } : { variable_symbol: "74609" },
                    },
                }),
            };
        }
        if (url === "/store/polarita-vs") {
            vsCalls += 1;
            return {
                ok: false, status: 409,
                json: async () => ({ code: "VS_COLLISION", message: "Kolize historického VS 74609", manual_review_required: true, target_agent_id: "3601" }),
            };
        }
        throw new Error("Unexpected URL in collisionFetch: " + url);
    };

    for (const oid of ["ord_col_1", "ord_col_2"]) {
        const hCol = createShopHarness(collisionFetch, new Map(), new Map(), "?order=" + oid);
        await hCol.sandbox.load();
        const payCol = hCol.elements.get("potvrzeno-platba");
        assert.strictEqual(findNodes(payCol, (n) => n.tagName === "SVG").length, 0, oid + " nesmí vykreslit QR při kolizi 409!");
        const colText = collectText(payCol);
        assert.ok(!colText.includes("74609") || colText.includes("kolize") || colText.includes("409"), colText);
        assert.ok(!colText.includes("6359094389/0800"), oid + " nesmí zobrazit ruční platební údaje při kolizi!");
        assert.ok(colText.includes("info@polarita.cz"), oid + " musí zobrazit kontakt na podporu!");
    }
    assert.strictEqual(vsCalls, 2, "Klient MUSÍ zavolat /store/polarita-vs u obou objednávek i když mají historické metadata.vs!");

    // === 4. BOD 6 (server vs-evidence.ts): Rozpor dvou VS polí uvnitř JEDNÉ objednávky -> VsCollisionError! ===
    const tmpFile = path.join(os.tmpdir(), "vs-evidence-test-" + Date.now() + "-" + process.pid + ".ts");
    fs.writeFileSync(tmpFile, vsCode, "utf8");
    try {
        const mod = await import(pathToFileURL(tmpFile).href);
        assert.throws(
            () => mod.resolveHistoricalVsOrThrow("ord_split_1", { meta_vs: "74611", meta_vs_short: "74612" }),
            (err) => err && err.code === "VS_COLLISION",
            "Rozpor variable_symbol vs vs musí vyhodit VsCollisionError!"
        );
        assert.throws(
            () => mod.resolveHistoricalVsOrThrow("ord_split_2", { meta_vs: "74611", meta_payment_vs: "74613" }),
            (err) => err && err.code === "VS_COLLISION",
            "Rozpor variable_symbol vs payment_vs musí vyhodit VsCollisionError!"
        );
        assert.strictEqual(
            mod.resolveHistoricalVsOrThrow("ord_same", { meta_vs: "74611", meta_vs_short: "74611" }),
            "74611"
        );

        const orders = new Map([
            ["ord_split_db", { id: "ord_split_db", display_id: 96020, deleted_at: null, metadata: { variable_symbol: "74611", vs: "74612" } }],
        ]);
        let updateCalls = 0;
        const fakePg = {
            async raw(sql, params = []) {
                const q = sql.replace(/\s+/g, " ").trim();
                if (q.startsWith("CREATE TABLE") || q.startsWith("WITH raw_legacy")) return { rows: [] };
                if (q.startsWith("SELECT display_id, metadata->>'variable_symbol'")) {
                    const o = orders.get(params[0]);
                    if (!o) return { rows: [] };
                    return { rows: [{ display_id: o.display_id, meta_vs: o.metadata.variable_symbol, meta_vs_short: o.metadata.vs, meta_payment_vs: null }] };
                }
                if (q.startsWith('UPDATE public."order"')) {
                    updateCalls += 1;
                    return { rows: [] };
                }
                return { rows: [] };
            },
        };
        let splitCaught = false;
        try {
            await mod.allocateAuthoritativeVs(fakePg, { orderRef: "ord_split_db", displayId: "96020" });
        } catch (err) {
            splitCaught = Boolean(err && err.code === "VS_COLLISION");
        }
        assert.strictEqual(splitCaught, true, "allocateAuthoritativeVs musí pro rozporná pole v DB vyhodit VsCollisionError!");
        assert.strictEqual(updateCalls, 0, "Nesmí tiše přepsat ani sjednotit metadata!");
        assert.strictEqual(orders.get("ord_split_db").metadata.variable_symbol, "74611");
        assert.strictEqual(orders.get("ord_split_db").metadata.vs, "74612");
    } finally {
        try { fs.unlinkSync(tmpFile); } catch (_e) {}
    }
    console.log("NODE_54_AUDIT_OK");
})().catch((err) => {
    console.error(err);
    process.exit(1);
});
"""
        proc = _run_node_script(script, {"nakup_js": NAKUP_JS, "vs_evidence_ts": VS_EVIDENCE_TS})
        self.assertEqual(proc.returncode, 0, proc.stdout + "\n" + proc.stderr)
        self.assertIn("NODE_54_AUDIT_OK", proc.stdout)


class TestCodexRedTeamEdgeCasesInMemory(unittest.TestCase):
    """Regresní testy pro všech 8 bodů red-team oponentury v paměti i nad SMTP klasifikátorem."""

    def test_p1_1_confirm_bank_settlement_dry_run_never_mutates_store(self) -> None:
        store = info_posta.InMemoryOrderPaymentStore([
            {
                "id": "ord_dry_1",
                "display_id": 86101,
                "email": "dry@priklad.cz",
                "total": 1490.0,
                "items": [{"variant_sku": "AKAD-POUCENA", "quantity": 1}],
                "metadata": {"variable_symbol": "86101"},
            }
        ])
        _, av = _make_standard_cs_avizo(
            amount_line="Částka: 1 490,00 Kč",
            vs="86101",
            tx_id="TX-DRY-1",
            message_id="<dry1@csas.cz>",
            imap_uid=7001,
            bank_confirmed=False,
        )
        r_wait = info_posta.pair_cs_payment_avizo(av, order_store=store, require_bank_settlement=True)
        self.assertEqual(r_wait["status"], "awaiting_bank_settlement_confirmation")
        self.assertEqual([w.tx_id for w in store.list_awaiting_bank_settlement_aviza()], ["TX-DRY-1"])

        enr: list[str] = []
        r_dry = info_posta.confirm_bank_settlement(
            "TX-DRY-1",
            order_store=store,
            dry_run=True,
            auto_reprocess=True,
            enrol_callback=lambda o, a, p: enr.append(o["id"]) or {"enrolled": True},
        )
        self.assertTrue(r_dry["ok"])
        self.assertTrue(r_dry["dry_run"])
        self.assertFalse(r_dry["confirmed"])
        self.assertTrue(r_dry["simulated_confirmed"])
        self.assertEqual(r_dry["status"], "awaiting_bank_settlement")
        self.assertEqual(enr, [])
        self.assertEqual(store.pending_unmatched["TX-DRY-1"]["status"], "awaiting_bank_settlement")
        self.assertFalse(store.pending_unmatched["TX-DRY-1"]["avizo"]["bank_settlement_confirmed"])
        self.assertEqual(len(store.recorded_txs), 0)

        rep = info_posta.reprocess_pending_unmatched_aviza(
            order_store=store,
            enrol_callback=lambda o, a, p: enr.append(o["id"]) or {"enrolled": True},
        )
        self.assertEqual(rep["checked"], 0)
        self.assertEqual(rep["resolved"], 0)
        self.assertEqual(enr, [])

    def test_p1_2_3_4_split_vs_deleted_course_and_multicourse_per_sku_retry(self) -> None:
        # P1(2): Split metadata VS 86102 vs 76202 -> fail-closed 3601
        store = info_posta.InMemoryOrderPaymentStore([
            {
                "id": "ord_mem_split",
                "display_id": 86102,
                "email": "split@priklad.cz",
                "total": 1490.0,
                "items": [{"variant_sku": "AKAD-POUCENA", "quantity": 1}],
                "metadata": {"variable_symbol": "86102", "vs": "76202"},
            },
            {
                "id": "ord_mem_del",
                "display_id": 86104,
                "email": "del@priklad.cz",
                "total": 1490.0,
                "has_order_items": True,
                "items": [{"variant_sku": "AKAD-POUCENA", "quantity": 1, "deleted_at": "2026-12-14T10:00:00Z"}],
                "metadata": {"variable_symbol": "86104", "course": "AKAD-POUCENA"},
            },
            {
                "id": "ord_mem_two",
                "display_id": 86106,
                "email": "multi@priklad.cz",
                "total": 3890.0,
                "items": [
                    {"variant_sku": "AKAD-POUCENA", "quantity": 1},
                    {"variant_sku": "AKAD-E2A-ELEKTRO", "quantity": 1},
                ],
                "metadata": {"variable_symbol": "86106"},
            },
        ])
        enr_calls: list[str] = []
        _, av_sp = _make_standard_cs_avizo(amount_line="Částka: 1 490,00 Kč", vs="76202", tx_id="TX-MEM-SP1", message_id="<memsp1@csas.cz>", imap_uid=7010, bank_confirmed=True)
        r_sp = info_posta.pair_cs_payment_avizo(av_sp, order_store=store, enrol_callback=lambda o, a, p: enr_calls.append(o["id"]) or {"enrolled": True})
        self.assertEqual(r_sp["status"], "vs_conflict_manual_review")
        self.assertEqual(r_sp["target_agent_id"], "3601")
        self.assertEqual(enr_calls, [])
        self.assertNotIn("TX-MEM-SP1", store.recorded_txs)

        # P1(3): Smazaný poslední kurz vs staré metadata.course
        _, av_del = _make_standard_cs_avizo(amount_line="Částka: 1 490,00 Kč", vs="86104", tx_id="TX-MEM-DEL1", message_id="<memdel1@csas.cz>", imap_uid=7011, bank_confirmed=True)
        r_del = info_posta.pair_cs_payment_avizo(av_del, order_store=store, enrol_callback=lambda o, a, p: enr_calls.append(o["id"]) or {"enrolled": True})
        self.assertEqual(r_del["status"], "paired_full")
        self.assertEqual(r_del["enrolment_status"], "not_applicable")
        self.assertEqual(enr_calls, [])

        # P1(4): 2 kurzy, SMTP spadne na 2. kurzu -> opakování pošle každý kurz přesně 1x!
        created_users: set[str] = set()
        sent_subjects: list[str] = []
        attempt_n = {"n": 0}

        def fake_moodle(_c: str, p: dict[str, object]) -> dict[str, object]:
            em = str(p["email"])
            is_new = em not in created_users
            created_users.add(em)
            d: dict[str, object] = {"enrolled": True, "created_user": is_new, "username": em, "email": em, "course_shortname": p["course"], "course_url": "https://akademie.polarita.cz/course/view.php?id=5"}
            if is_new:
                d["temp_password"] = "MemTwo#54!"
            return d

        def flaky_sender(mail: dict[str, object]) -> dict[str, object]:
            attempt_n["n"] += 1
            if attempt_n["n"] == 2:
                return {"ok": False, "sent": False, "smtp_code": 451, "smtp_response": "451 Temporary failure"}
            sent_subjects.append(str(mail.get("subject") or ""))
            return _ok_smtp_delivery(mail)

        _, av_two = _make_standard_cs_avizo(amount_line="Částka: 3 890,00 Kč", vs="86106", tx_id="TX-MEM-TWO1", message_id="<memtwo1@csas.cz>", imap_uid=7012, bank_confirmed=True)
        r1 = info_posta.pair_cs_payment_avizo(
            av_two,
            order_store=store,
            enrol_callback=lambda o, a, p: info_posta.enrol_paid_order_in_moodle(o, a, p, executor=fake_moodle, email_sender=flaky_sender),
        )
        self.assertEqual(r1["status"], "enrolment_failed")
        self.assertEqual(len(sent_subjects), 1)
        self.assertTrue(store.orders["ord_mem_two"]["metadata"]["cs_enrolment_by_sku"]["AKAD-POUCENA"]["relay_accepted"])
        self.assertFalse(store.orders["ord_mem_two"]["metadata"]["cs_enrolment_by_sku"]["AKAD-POUCENA"]["mailbox_delivered"])
        self.assertFalse(store.orders["ord_mem_two"]["metadata"]["cs_enrolment_by_sku"]["AKAD-E2A-ELEKTRO"]["relay_accepted"])

        r2 = info_posta.pair_cs_payment_avizo(
            av_two,
            order_store=store,
            enrol_callback=lambda o, a, p: info_posta.enrol_paid_order_in_moodle(o, a, p, executor=fake_moodle, email_sender=flaky_sender),
        )
        self.assertEqual(r2["status"], "paired_full")
        self.assertTrue(r2["enrolment_completed"])
        self.assertTrue(store.orders["ord_mem_two"]["metadata"]["cs_access_email_relay_accepted"])
        self.assertFalse(store.orders["ord_mem_two"]["metadata"]["cs_access_email_delivered"])
        self.assertEqual(store.orders["ord_mem_two"]["metadata"]["cs_access_email_delivery_stage"], "relay_accepted_data_250")
        self.assertEqual(len(sent_subjects), 2, f"Duplicitní e-mail při opakování 2 kurzů: {sent_subjects}")
        self.assertIn("AKAD-POUCENA", sent_subjects[0])
        self.assertIn("AKAD-E2A-ELEKTRO", sent_subjects[1])

    def test_r3_inmemory_205_queue_fairness_and_race_and_zero_total(self) -> None:
        # 205 položek ve frontě, 201. je platná -> projde a remaining == 204!
        store = info_posta.InMemoryOrderPaymentStore([
            {
                "id": "ord_q205_201",
                "display_id": 88201,
                "email": "q201@priklad.cz",
                "total": 1490.0,
                "items": [{"variant_sku": "AKAD-POUCENA", "quantity": 1}],
                "metadata": {"variable_symbol": "88201"},
            },
            {
                "id": "ord_zero_mem",
                "display_id": 88202,
                "email": "zero@priklad.cz",
                "total": 0.0,
                "items": [{"variant_sku": "AKAD-POUCENA", "quantity": 1}],
                "metadata": {"variable_symbol": "88202"},
            },
        ])
        for idx in range(1, 206):
            vs_val = "88201" if idx == 201 else str(980000 + idx)
            _, av_i = _make_standard_cs_avizo(
                amount_line="Částka: 1 490,00 Kč",
                vs=vs_val,
                tx_id=f"TX-MEM-Q-{idx:03d}",
                message_id=f"<memq{idx}@csas.cz>",
                imap_uid=9000 + idx,
                bank_confirmed=True,
            )
            store.save_unmatched_avizo(av_i, status="pending")
        enr_q: list[str] = []
        rep_q = info_posta.reprocess_pending_unmatched_aviza(
            order_store=store,
            enrol_callback=lambda o, a, p: enr_q.append(o["id"]) or {"enrolled": True},
        )
        self.assertEqual(rep_q["checked"], 205)
        self.assertEqual(rep_q["resolved"], 1)
        self.assertEqual(rep_q["remaining"], 204)
        self.assertEqual(enr_q, ["ord_q205_201"])

        # 0 Kč aktivní souhrn v paměti -> dry-run i zápis shodně paid / paired_full, přeplatek 100 Kč
        _, av_z = _make_standard_cs_avizo(amount_line="Částka: 100,00 Kč", vs="88202", tx_id="TX-MEM-Z1", message_id="<memz1@csas.cz>", imap_uid=9500, bank_confirmed=True)
        rz_dry = info_posta.pair_cs_payment_avizo(av_z, order_store=store, dry_run=True)
        rz_real = info_posta.pair_cs_payment_avizo(av_z, order_store=store, dry_run=False)
        for rz_m in (rz_dry, rz_real):
            self.assertEqual(rz_m["status"], "paired_full")
            self.assertEqual(rz_m["payment_status"], "paid")
            self.assertEqual(rz_m["order_total_czk"], 0.0)
            self.assertEqual(rz_m["remaining_czk"], 0.0)
            self.assertEqual(rz_m["overpaid_czk"], 100.0)

    def test_r4_legacy_53_migration_cross_order_tx_conflict_and_cli_env_file(self) -> None:
        # R4-1 (in-memory): Starší objednávka bez cs_enrolment_by_sku s in-place přidaným 2. kurzem
        # Moodle hlásí already_enrolled=True pro 1. kurz a created_enrolment=True pro 2. kurz -> 0 duplicitních e-mailů!
        store = info_posta.InMemoryOrderPaymentStore([
            {
                "id": "ord_mem_mig",
                "display_id": 88301,
                "version": 1,
                "email": "migmem@priklad.cz",
                "total": 3890.0,
                "paid_total": 1490.0,
                "enrolled": True,
                "items": [
                    {"variant_sku": "AKAD-POUCENA", "quantity": 1},
                    {"variant_sku": "AKAD-E2A-ELEKTRO", "quantity": 1},
                ],
                "metadata": {
                    "variable_symbol": "88301",
                    "cs_enrolled": True,
                    "cs_enrolment_status": "enrolled",
                    "cs_access_email_delivered": True,
                },
            },
            {
                "id": "ord_mem_tx_a",
                "display_id": 88302,
                "email": "txa@priklad.cz",
                "total": 1490.0,
                "metadata": {"variable_symbol": "88302"},
            },
            {
                "id": "ord_mem_tx_b",
                "display_id": 88303,
                "email": "txb@priklad.cz",
                "total": 1490.0,
                "metadata": {"variable_symbol": "88303"},
            },
            {
                "id": "ord_mem_pure53",
                "display_id": 88304,
                "version": 2,
                "email": "pure53mem@priklad.cz",
                "total": 3890.0,
                "paid_total": 1490.0,
                "items": [
                    {"variant_sku": "AKAD-POUCENA", "quantity": 1},
                    {"variant_sku": "AKAD-E2A-ELEKTRO", "quantity": 1},
                ],
                "metadata": {
                    "variable_symbol": "88304",
                    "cs_enrolled": True,
                    "cs_enrolment_in_progress": False,
                },
            },
            {
                "id": "ord_mem_noprice",
                "display_id": 88305,
                "email": "nopricemem@priklad.cz",
                "metadata": {"variable_symbol": "88305", "course": "AKAD-POUCENA"},
            },
        ])
        sent_mig: list[str] = []

        def moodle_idempotent(_c: str, p: dict[str, object]) -> dict[str, object]:
            sku = str(p["course"])
            if sku == "AKAD-POUCENA":
                return {"enrolled": True, "created_user": False, "created_enrolment": False, "already_enrolled": True, "username": str(p["email"]), "email": str(p["email"]), "course_shortname": sku, "course_url": "https://akademie.polarita.cz/course/view.php?id=1"}
            return {"enrolled": True, "created_user": False, "created_enrolment": True, "already_enrolled": False, "username": str(p["email"]), "email": str(p["email"]), "course_shortname": sku, "course_url": "https://akademie.polarita.cz/course/view.php?id=2"}

        _, av_mig = _make_standard_cs_avizo(amount_line="Částka: 2 400,00 Kč", vs="88301", tx_id="TX-MEM-MIG1", message_id="<memmig1@csas.cz>", imap_uid=9601, bank_confirmed=True)
        r_mig = info_posta.pair_cs_payment_avizo(
            av_mig,
            order_store=store,
            enrol_callback=lambda o, a, p: info_posta.enrol_paid_order_in_moodle(o, a, p, executor=moodle_idempotent, email_sender=lambda m: sent_mig.append(str(m["subject"])) or _ok_smtp_delivery(m)),
        )
        self.assertEqual(r_mig["status"], "paired_full")
        self.assertTrue(r_mig["enrolment_triggered"])
        self.assertTrue(r_mig["enrolment_completed"])
        self.assertEqual(len(sent_mig), 1)
        self.assertIn("AKAD-E2A-ELEKTRO", sent_mig[0])
        by_sku_mem = store.orders["ord_mem_mig"]["metadata"]["cs_enrolment_by_sku"]
        self.assertIn("AKAD-POUCENA", by_sku_mem)
        self.assertIn("AKAD-E2A-ELEKTRO", by_sku_mem)
        # R5-5: Staré cs_access_email_delivered=True bez delivery_stage nesmí vyrobit falešné mailbox_delivery_confirmed!
        self.assertFalse(by_sku_mem["AKAD-POUCENA"]["mailbox_delivered"])
        self.assertFalse(by_sku_mem["AKAD-POUCENA"]["delivered"])
        self.assertTrue(by_sku_mem["AKAD-POUCENA"]["relay_accepted"])
        self.assertEqual(by_sku_mem["AKAD-POUCENA"]["delivery_stage"], "legacy_migrated_unverified")

        # R5-6: Čistý záznam metadat 5.3 (jen cs_enrolled=True, cs_enrolment_in_progress=False, bez cs_access_email_*) -> přesně 1 e-mail (jen pro E2A)!
        sent_pure53: list[str] = []
        _, av_p53_mem = _make_standard_cs_avizo(amount_line="Částka: 2 400,00 Kč", vs="88304", tx_id="TX-MEM-PURE53", message_id="<mempure53@csas.cz>", imap_uid=9605, bank_confirmed=True)
        r_p53_mem = info_posta.pair_cs_payment_avizo(
            av_p53_mem,
            order_store=store,
            enrol_callback=lambda o, a, p: info_posta.enrol_paid_order_in_moodle(o, a, p, executor=moodle_idempotent, email_sender=lambda m: sent_pure53.append(str(m["subject"])) or _ok_smtp_delivery(m)),
        )
        self.assertEqual(r_p53_mem["status"], "paired_full")
        self.assertEqual(len(sent_pure53), 1)
        self.assertIn("AKAD-E2A-ELEKTRO", sent_pure53[0])
        p53_mem_sku = store.orders["ord_mem_pure53"]["metadata"]["cs_enrolment_by_sku"]["AKAD-POUCENA"]
        self.assertEqual(p53_mem_sku["delivery_stage"], "legacy_53_already_enrolled")
        self.assertFalse(p53_mem_sku["mailbox_delivered"])
        self.assertTrue(p53_mem_sku["relay_accepted"])

        # R5-2 (in-memory): Neznámá cena objednávky -> unknown_order_total_manual_review (3601, 0 zápisů)!
        _, av_np_mem = _make_standard_cs_avizo(amount_line="Částka: 100,00 Kč", vs="88305", tx_id="TX-MEM-NOPRICE", message_id="<memnp@csas.cz>", imap_uid=9606, bank_confirmed=True)
        for dr_np in (True, False):
            r_np_m = info_posta.pair_cs_payment_avizo(av_np_mem, order_store=store, dry_run=dr_np)
            self.assertEqual(r_np_m["status"], "unknown_order_total_manual_review", r_np_m)
            self.assertFalse(r_np_m["matched"])
            self.assertEqual(r_np_m["target_agent_id"], "3601")
        self.assertNotIn("TX-MEM-NOPRICE", store.recorded_txs)

        # R4-3 + R5-3 (in-memory): Kolize tx_id i message_id napříč dvěma objednávkami i na JEDNÉ objednávce (500 vs 990 Kč)
        _, av_a = _make_standard_cs_avizo(amount_line="Částka: 500,00 Kč", vs="88302", tx_id="TX-MEM-ONCE-A", message_id="<memonce-a@csas.cz>", imap_uid=9602, bank_confirmed=True)
        self.assertEqual(info_posta.pair_cs_payment_avizo(av_a, order_store=store)["status"], "paired_partial")

        _, av_a_diff_amt = _make_standard_cs_avizo(amount_line="Částka: 990,00 Kč", vs="88302", tx_id="TX-MEM-ONCE-A", message_id="<memonce-a-alt@csas.cz>", imap_uid=9607, bank_confirmed=True)
        _, av_a_diff_tx = _make_standard_cs_avizo(amount_line="Částka: 990,00 Kč", vs="88302", tx_id="TX-MEM-ONCE-A2", message_id="<memonce-a@csas.cz>", imap_uid=9608, bank_confirmed=True)
        _, av_b_tx = _make_standard_cs_avizo(amount_line="Částka: 500,00 Kč", vs="88303", tx_id="TX-MEM-ONCE-A", message_id="<memonce-b1@csas.cz>", imap_uid=9603, bank_confirmed=True)
        _, av_b_msg = _make_standard_cs_avizo(amount_line="Částka: 500,00 Kč", vs="88303", tx_id="TX-MEM-ONCE-B2", message_id="<memonce-a@csas.cz>", imap_uid=9604, bank_confirmed=True)
        for av_bad in (av_a_diff_amt, av_a_diff_tx, av_b_tx, av_b_msg):
            for dr in (True, False):
                rb = info_posta.pair_cs_payment_avizo(av_bad, order_store=store, dry_run=dr)
                self.assertEqual(rb["status"], "duplicate_tx_order_conflict_manual_review", rb)
                self.assertFalse(rb["matched"])
                self.assertFalse(rb["duplicate"])
                self.assertEqual(rb["target_agent_id"], "3601")
        self.assertIsNone(store.orders["ord_mem_tx_b"]["metadata"].get("cs_last_tx_id"))

        # R6 (in-memory): Zkřížená identita platby v OBOU směrech (TX-A+MSG-B+VS-A i TX-B+MSG-A+VS-B) -> VŽDY konflikt 3601!
        _, av_b_ok = _make_standard_cs_avizo(amount_line="Částka: 500,00 Kč", vs="88303", tx_id="TX-MEM-ONCE-B", message_id="<memonce-b@csas.cz>", imap_uid=9610, bank_confirmed=True)
        self.assertEqual(info_posta.pair_cs_payment_avizo(av_b_ok, order_store=store)["status"], "paired_partial")
        _, av_cross_ab = _make_standard_cs_avizo(amount_line="Částka: 500,00 Kč", vs="88302", tx_id="TX-MEM-ONCE-A", message_id="<memonce-b@csas.cz>", imap_uid=9611, bank_confirmed=True)
        _, av_cross_ba = _make_standard_cs_avizo(amount_line="Částka: 500,00 Kč", vs="88303", tx_id="TX-MEM-ONCE-B", message_id="<memonce-a@csas.cz>", imap_uid=9612, bank_confirmed=True)
        for av_c in (av_cross_ab, av_cross_ba):
            for dr in (True, False):
                rc = info_posta.pair_cs_payment_avizo(av_c, order_store=store, dry_run=dr)
                self.assertEqual(rc["status"], "duplicate_tx_order_conflict_manual_review", f"dry_run={dr}: {rc}")
                self.assertFalse(rc["matched"])
                self.assertFalse(rc["duplicate"])
                self.assertEqual(rc["target_agent_id"], "3601")

        # R6 + R7 (in-memory): Položka s unit_price=None bez order_summary v v2 NESMÍ spadnout na staré metadata.order_total / metadata.total (1490)!
        nullp_store = info_posta.InMemoryOrderPaymentStore([
            {
                "id": "ord_mem_nullp",
                "display_id": 88306,
                "version": 2,
                "email": "nullp@priklad.cz",
                "items": [
                    {"version": 1, "variant_sku": "AKAD-POUCENA", "quantity": 1, "unit_price": 1490},
                    {"version": 2, "variant_sku": "AKAD-POUCENA", "quantity": 1, "unit_price": 1490},
                    {"version": 2, "variant_sku": "AKAD-E2A-ELEKTRO", "quantity": 1, "unit_price": None},
                ],
                "metadata": {"variable_symbol": "88306", "order_total": 1490, "total": 1490},
            },
            {
                "id": "ord_mem_nullp_with_summary",
                "display_id": 88307,
                "version": 2,
                "email": "nullpsum@priklad.cz",
                "total": 3890.0,
                "has_order_summary": True,
                "has_null_item_price": True,
                "items": [
                    {"version": 2, "variant_sku": "AKAD-POUCENA", "quantity": 1, "unit_price": 1490},
                    {"version": 2, "variant_sku": "AKAD-E2A-ELEKTRO", "quantity": 1, "unit_price": None},
                ],
                "metadata": {"variable_symbol": "88307", "order_total": 1490},
            },
        ])
        nullp_enr: list[str] = []
        _, av_np2 = _make_standard_cs_avizo(amount_line="Částka: 1 490,00 Kč", vs="88306", tx_id="TX-MEM-NULLP", message_id="<memnullp@csas.cz>", imap_uid=9613, bank_confirmed=True)
        for dr in (True, False):
            r_np2 = info_posta.pair_cs_payment_avizo(
                av_np2,
                order_store=nullp_store,
                dry_run=dr,
                enrol_callback=lambda o, a, p: nullp_enr.append(o["id"]) or {"enrolled": True},
            )
            self.assertEqual(r_np2["status"], "unknown_order_total_manual_review", r_np2)
            self.assertFalse(r_np2["matched"])
            self.assertEqual(r_np2["target_agent_id"], "3601")
            self.assertIsNone(r_np2["order_total_czk"])
        self.assertEqual(nullp_enr, [])
        self.assertNotIn("TX-MEM-NULLP", nullp_store.recorded_txs)

        # Aktivní order_summary aktuální verze (3890 Kč) má nadále přednost před NULL unit_price i starým metadata.order_total!
        _, av_np_sum = _make_standard_cs_avizo(amount_line="Částka: 1 490,00 Kč", vs="88307", tx_id="TX-MEM-NULLP-SUM", message_id="<memnullpsum@csas.cz>", imap_uid=9614, bank_confirmed=True)
        for dr in (True, False):
            r_npsum = info_posta.pair_cs_payment_avizo(av_np_sum, order_store=nullp_store, dry_run=dr)
            self.assertEqual(r_npsum["status"], "paired_partial", r_npsum)
            self.assertEqual(r_npsum["order_total_czk"], 3890.0)
            self.assertEqual(r_npsum["remaining_czk"], 2400.0)

        # R4-4 (CLI): --confirm-bank-settlement --auto-reprocess --env-file předává cestu do smtp_env_file!
        cli_store = info_posta.InMemoryOrderPaymentStore([
            {
                "id": "ord_cli_env",
                "display_id": 88309,
                "email": "clienv@priklad.cz",
                "total": 1490.0,
                "items": [{"variant_sku": "AKAD-POUCENA", "quantity": 1}],
                "metadata": {"variable_symbol": "88309"},
            }
        ])
        _, av_cli = _make_standard_cs_avizo(amount_line="Částka: 1 490,00 Kč", vs="88309", tx_id="TX-CLI-ENV", message_id="<clienv@csas.cz>", imap_uid=9609, bank_confirmed=False)
        cli_store.save_unmatched_avizo(av_cli, status="awaiting_bank_settlement")
        custom_env = Path("/tmp/polarita-test-custom-smtp.env")
        captured_envs: list[Path | None] = []

        def fake_enrol_capture(order_obj: object, avizo_obj: object, pairing_obj: object, *, smtp_env_file: Path | None = None, **kwargs: object) -> dict[str, object]:
            captured_envs.append(smtp_env_file)
            return {
                "ok": True,
                "enrolled": True,
                "enrolment_done": True,
                "access_email_relay_accepted": True,
                "access_email_delivered": False,
                "access_email_delivery_stage": "relay_accepted_data_250",
            }

        with (
            mock.patch.object(info_posta, "PgMedusaOrderPaymentStore", return_value=cli_store),
            mock.patch.object(info_posta, "enrol_paid_order_in_moodle", side_effect=fake_enrol_capture),
            mock.patch("sys.stdout", new_callable=io.StringIO),
        ):
            rc = info_posta.main([
                "--confirm-bank-settlement", "TX-CLI-ENV",
                "--approved-by", "3601",
                "--auto-reprocess",
                "--env-file", str(custom_env),
                "--json",
            ])
        self.assertEqual(rc, 0)
        self.assertEqual(captured_envs, [custom_env])

    def test_r7_confirm_bank_settlement_mixed_queue_and_text_output(self) -> None:
        # Scénář A: cílové TX 98210 projde paired_full, ale jiné TX 98211 ve frontě selže v Moodle!
        store_a = info_posta.InMemoryOrderPaymentStore([
            {
                "id": "ord_98210",
                "display_id": 98210,
                "email": "ok98210@priklad.cz",
                "total": 1490.0,
                "items": [{"variant_sku": "AKAD-POUCENA", "quantity": 1}],
                "metadata": {"variable_symbol": "98210"},
            },
            {
                "id": "ord_98211",
                "display_id": 98211,
                "email": "err98211@priklad.cz",
                "total": 1490.0,
                "items": [{"variant_sku": "AKAD-POUCENA", "quantity": 1}],
                "metadata": {"variable_symbol": "98211"},
            },
        ])
        _, av_98210 = _make_standard_cs_avizo(amount_line="Částka: 1 490,00 Kč", vs="98210", tx_id="TX-98210", message_id="<q98210@csas.cz>", imap_uid=9810, bank_confirmed=False)
        _, av_98211 = _make_standard_cs_avizo(amount_line="Částka: 1 490,00 Kč", vs="98211", tx_id="TX-98211", message_id="<q98211@csas.cz>", imap_uid=9811, bank_confirmed=True)
        store_a.save_unmatched_avizo(av_98210, status="awaiting_bank_settlement")
        store_a.save_unmatched_avizo(av_98211, status="pending")

        # 1) dry_run=True musí uvést reprocess_scope="target_tx_only_preview" a oddělený stav cílového TX
        dry_a = info_posta.confirm_bank_settlement("TX-98210", order_store=store_a, dry_run=True, auto_reprocess=True)
        self.assertTrue(dry_a["ok"])
        self.assertFalse(dry_a["settlement_confirmed"])
        self.assertTrue(dry_a["simulated_confirmed"])
        self.assertEqual(dry_a["reprocess_scope"], "target_tx_only_preview")
        self.assertEqual(dry_a["reprocess"]["scope"], "target_tx_only_preview")
        self.assertEqual(dry_a["target_tx_status"], "paired_full")
        self.assertTrue(dry_a["target_tx_paired"])
        self.assertFalse(dry_a["target_tx_manual_review_required"])

        # 2) Ostrý běh CLI bez --json: 98210 projde paired_full, 98211 selže v Moodle
        def enrol_a(order_obj: dict[str, object], *_args: object, **_kwargs: object) -> dict[str, object]:
            if order_obj.get("id") == "ord_98211":
                return {"ok": False, "enrolled": False, "error": "Moodle timeout 98211"}
            return {"ok": True, "enrolled": True, "access_email_relay_accepted": True, "access_email_delivered": False}

        buf_a = io.StringIO()
        with (
            mock.patch.object(info_posta, "PgMedusaOrderPaymentStore", return_value=store_a),
            mock.patch.object(info_posta, "enrol_paid_order_in_moodle", side_effect=enrol_a),
            mock.patch("sys.stdout", buf_a),
        ):
            rc_a = info_posta.main(["--confirm-bank-settlement", "TX-98210", "--approved-by", "3601", "--auto-reprocess"])
        self.assertEqual(rc_a, 1)
        out_txt_a = buf_a.getvalue()
        self.assertIn("settlement_confirmed=True", out_txt_a)
        self.assertIn("reprocess_scope=all_confirmed_pending_queue", out_txt_a)
        self.assertIn("target_tx_status=paired_full", out_txt_a)
        self.assertIn("target_tx_paired=True", out_txt_a)
        self.assertIn("queue_reprocess_ok=False", out_txt_a)
        self.assertIn("queue_errors=1", out_txt_a)

        # Scénář B: cílové TX 98220 má neznámou cenu (unknown_order_total_manual_review -> 3601), zatímco jiné TX 98221 projde paired_full!
        store_b = info_posta.InMemoryOrderPaymentStore([
            {
                "id": "ord_98220",
                "display_id": 98220,
                "email": "noprice98220@priklad.cz",
                "metadata": {"variable_symbol": "98220", "course": "AKAD-POUCENA"},
            },
            {
                "id": "ord_98221",
                "display_id": 98221,
                "email": "ok98221@priklad.cz",
                "total": 1490.0,
                "items": [{"variant_sku": "AKAD-POUCENA", "quantity": 1}],
                "metadata": {"variable_symbol": "98221"},
            },
        ])
        _, av_98220 = _make_standard_cs_avizo(amount_line="Částka: 1 490,00 Kč", vs="98220", tx_id="TX-98220", message_id="<q98220@csas.cz>", imap_uid=9820, bank_confirmed=False)
        _, av_98221 = _make_standard_cs_avizo(amount_line="Částka: 1 490,00 Kč", vs="98221", tx_id="TX-98221", message_id="<q98221@csas.cz>", imap_uid=98221, bank_confirmed=True)
        store_b.save_unmatched_avizo(av_98220, status="awaiting_bank_settlement")
        store_b.save_unmatched_avizo(av_98221, status="pending")

        # dry_run=True na neznámé ceně: simulace odhalí manual review a ok=False!
        dry_b = info_posta.confirm_bank_settlement("TX-98220", order_store=store_b, dry_run=True, auto_reprocess=True)
        self.assertFalse(dry_b["ok"])
        self.assertEqual(dry_b["reprocess_scope"], "target_tx_only_preview")
        self.assertEqual(dry_b["target_tx_status"], "unknown_order_total_manual_review")
        self.assertFalse(dry_b["target_tx_paired"])
        self.assertTrue(dry_b["target_tx_manual_review_required"])

        # Ostrý běh CLI bez --json: ok=False (cílové TX je v ručním přezkumu 3601, i když 98221 prošlo)!
        buf_b = io.StringIO()
        with (
            mock.patch.object(info_posta, "PgMedusaOrderPaymentStore", return_value=store_b),
            mock.patch.object(
                info_posta,
                "enrol_paid_order_in_moodle",
                return_value={"ok": True, "enrolled": True, "access_email_relay_accepted": True, "access_email_delivered": False},
            ),
            mock.patch("sys.stdout", buf_b),
        ):
            rc_b = info_posta.main(["--confirm-bank-settlement", "TX-98220", "--approved-by", "3601", "--auto-reprocess"])
        self.assertEqual(rc_b, 1)
        out_txt_b = buf_b.getvalue()
        self.assertIn("ok=False", out_txt_b)
        self.assertIn("settlement_confirmed=True", out_txt_b)
        self.assertIn("reprocess_scope=all_confirmed_pending_queue", out_txt_b)
        self.assertIn("target_tx_status=unknown_order_total_manual_review", out_txt_b)
        self.assertIn("target_tx_paired=False", out_txt_b)
        self.assertIn("target_tx_manual_review=True", out_txt_b)
        self.assertIn("queue_manual_review=1", out_txt_b)

        # Scénář C: Cílové TX 98230 se úspěšně zaúčtuje (1 490 Kč), ale selže Moodle (enrolment_failed)!
        # -> target_tx_paired=True (platba zaúčtována!), target_tx_enrolment_ok=False, target_tx_enrolment_retry_required=True, ok=False!
        store_c = info_posta.InMemoryOrderPaymentStore([
            {
                "id": "ord_98230",
                "display_id": 98230,
                "email": "moodlefail@priklad.cz",
                "total": 1490.0,
                "items": [{"variant_sku": "AKAD-POUCENA", "quantity": 1}],
                "metadata": {"variable_symbol": "98230"},
            }
        ])
        _, av_98230 = _make_standard_cs_avizo(amount_line="Částka: 1 490,00 Kč", vs="98230", tx_id="TX-98230", message_id="<q98230@csas.cz>", imap_uid=9830, bank_confirmed=False)
        store_c.save_unmatched_avizo(av_98230, status="awaiting_bank_settlement")
        res_c = info_posta.confirm_bank_settlement(
            "TX-98230",
            order_store=store_c,
            auto_reprocess=True,
            enrol_callback=lambda *_a, **_kw: {"ok": False, "enrolled": False, "error": "Moodle down 98230"},
        )
        self.assertFalse(res_c["ok"])
        self.assertTrue(res_c["settlement_confirmed"])
        self.assertEqual(res_c["target_tx_status"], "enrolment_failed")
        self.assertTrue(res_c["target_tx_paired"], f"Zaúčtovaná platba nesmí hlásit target_tx_paired=False: {res_c}")
        self.assertIs(res_c["target_tx_enrolment_ok"], False)
        self.assertTrue(res_c["target_tx_enrolment_retry_required"])
        self.assertTrue(res_c["target_tx_pending"])
        self.assertIn("platba zaúčtována, nutné opakovat zápis do kurzu", res_c["target_tx_status_label"])

        buf_c = io.StringIO()
        store_c2 = info_posta.InMemoryOrderPaymentStore([
            {
                "id": "ord_98231",
                "display_id": 98231,
                "email": "moodlefail2@priklad.cz",
                "total": 1490.0,
                "items": [{"variant_sku": "AKAD-POUCENA", "quantity": 1}],
                "metadata": {"variable_symbol": "98231"},
            }
        ])
        _, av_98231 = _make_standard_cs_avizo(amount_line="Částka: 1 490,00 Kč", vs="98231", tx_id="TX-98231", message_id="<q98231@csas.cz>", imap_uid=9831, bank_confirmed=False)
        store_c2.save_unmatched_avizo(av_98231, status="awaiting_bank_settlement")
        with (
            mock.patch.object(info_posta, "PgMedusaOrderPaymentStore", return_value=store_c2),
            mock.patch.object(info_posta, "enrol_paid_order_in_moodle", return_value={"ok": False, "enrolled": False, "error": "Moodle down"}),
            mock.patch("sys.stdout", buf_c),
        ):
            rc_c = info_posta.main(["--confirm-bank-settlement", "TX-98231", "--approved-by", "3601", "--auto-reprocess"])
        self.assertEqual(rc_c, 1)
        out_txt_c = buf_c.getvalue()
        self.assertIn("target_tx_paired=True", out_txt_c)
        self.assertIn("target_tx_enrolment_ok=False", out_txt_c)
        self.assertIn("target_tx_enrolment_retry_required=True", out_txt_c)
        self.assertIn("platba zaúčtována, nutné opakovat zápis do kurzu", out_txt_c)

        # Scénář D: Nenalezený VS (unmatched) -> výslovný stav čekání v JSON i lidském textu!
        store_d = info_posta.InMemoryOrderPaymentStore([])
        _, av_98240 = _make_standard_cs_avizo(amount_line="Částka: 1 490,00 Kč", vs="98240", tx_id="TX-98240", message_id="<q98240@csas.cz>", imap_uid=9840, bank_confirmed=False)
        store_d.save_unmatched_avizo(av_98240, status="awaiting_bank_settlement")
        buf_d = io.StringIO()
        with (
            mock.patch.object(info_posta, "PgMedusaOrderPaymentStore", return_value=store_d),
            mock.patch("sys.stdout", buf_d),
        ):
            rc_d = info_posta.main(["--confirm-bank-settlement", "TX-98240", "--approved-by", "3601", "--auto-reprocess"])
        self.assertEqual(rc_d, 0)
        out_txt_d = buf_d.getvalue()
        self.assertIn("target_tx_status=unmatched (čeká ve frontě na spárování s objednávkou)", out_txt_d)
        self.assertIn("target_tx_waiting_for_order=True", out_txt_d)
        self.assertIn("target_tx_pending=True", out_txt_d)
        self.assertIn("target_tx_paired=False", out_txt_d)

        # Scénář E: 2 kurzy — Poučená již zapsána, ale zápis E2A v Moodle selže (0 SMTP pokusů) ->
        # nesmí tvrdit "účastník zapsán", musí vypsat "nutné opakovat zápis do kurzu"!
        store_e = info_posta.InMemoryOrderPaymentStore([
            {
                "id": "ord_98250",
                "display_id": 98250,
                "email": "two1@priklad.cz",
                "currency_code": "czk",
                "total": 3890,
                "items": [{"variant_sku": "AKAD-POUCENA", "quantity": 1}, {"variant_sku": "AKAD-E2A-ELEKTRO", "quantity": 1}],
                "metadata": {
                    "variable_symbol": "98250",
                    "cs_enrolment_by_sku": {
                        "AKAD-POUCENA": {"enrolled": True, "relay_accepted": True, "mailbox_delivered": False, "delivery_stage": "relay_accepted_data_250"}
                    },
                },
            }
        ])
        _, av_98250 = _make_standard_cs_avizo(amount_line="Částka: 3 890,00 Kč", vs="98250", tx_id="TX-98250", message_id="<q98250@csas.cz>", imap_uid=9850, bank_confirmed=False)
        store_e.save_unmatched_avizo(av_98250, status="awaiting_bank_settlement")
        res_e = info_posta.confirm_bank_settlement(
            "TX-98250",
            order_store=store_e,
            auto_reprocess=True,
            enrol_callback=lambda o, a, r: info_posta.enrol_paid_order_in_moodle(
                o,
                a,
                r,
                executor=lambda _cmd, _payload: {"ok": False, "enrolled": False, "error": "Moodle timeout E2A"},
                email_sender=lambda _p: self.fail("SMTP se nesmí volat při selhání Moodle"),
            ),
        )
        self.assertFalse(res_e["ok"])
        self.assertTrue(res_e["target_tx_paired"])
        self.assertIn("nutné opakovat zápis do kurzu", res_e["target_tx_status_label"])
        self.assertNotIn("účastník zapsán", res_e["target_tx_status_label"])

        # Scénář F: 2 kurzy — Poučená zapsána i E2A zapsán v Moodle, ale selže jen SMTP 451 ->
        # musí vypsat "účastník zapsán, opakujte odeslání přístupu"!
        store_f = info_posta.InMemoryOrderPaymentStore([
            {
                "id": "ord_98251",
                "display_id": 98251,
                "email": "two2@priklad.cz",
                "currency_code": "czk",
                "total": 3890,
                "items": [{"variant_sku": "AKAD-POUCENA", "quantity": 1}, {"variant_sku": "AKAD-E2A-ELEKTRO", "quantity": 1}],
                "metadata": {
                    "variable_symbol": "98251",
                    "cs_enrolment_by_sku": {
                        "AKAD-POUCENA": {"enrolled": True, "relay_accepted": True, "mailbox_delivered": False, "delivery_stage": "relay_accepted_data_250"}
                    },
                },
            }
        ])
        _, av_98251 = _make_standard_cs_avizo(amount_line="Částka: 3 890,00 Kč", vs="98251", tx_id="TX-98251", message_id="<q98251@csas.cz>", imap_uid=9851, bank_confirmed=False)
        store_f.save_unmatched_avizo(av_98251, status="awaiting_bank_settlement")
        res_f = info_posta.confirm_bank_settlement(
            "TX-98251",
            order_store=store_f,
            auto_reprocess=True,
            enrol_callback=lambda o, a, r: info_posta.enrol_paid_order_in_moodle(
                o,
                a,
                r,
                executor=lambda _cmd, payload: {
                    "ok": True,
                    "enrolled": True,
                    "created_enrolment": True,
                    "course": payload["course"],
                    "course_url": "https://akademie.polarita.cz/course/view.php?id=2",
                    "username": payload["email"],
                },
                email_sender=lambda _p: {"ok": False, "sent": False, "smtp_code": 451, "smtp_response": "451 4.3.0 retry"},
            ),
        )
        self.assertFalse(res_f["ok"])
        self.assertTrue(res_f["target_tx_paired"])
        self.assertIn("účastník zapsán, opakujte odeslání přístupu", res_f["target_tx_status_label"])

    def test_p1_8_smtp_relay_accepted_vs_mailbox_delivered(self) -> None:
        # Pouhé 250 queued LAB501 ze SMTP přenašeče -> relay_accepted=True, mailbox_delivered=False, delivery_stage="relay_accepted_data_250"
        relay_payload = {
            "ok": True,
            "sent": True,
            "accepted": True,
            "transport_confirmed": True,
            "data_completed": True,
            "transport": "forpsi_smtp_ssl",
            "accepted_recipients": ["student@priklad.cz"],
            "refused_recipients": [],
            "smtp_phase": "DATA",
            "smtp_code": 250,
            "smtp_response": "250 2.0.0 queued LAB501",
            "message_id": "<lab501@polarita.cz>",
        }
        res_relay = akademie_zapis.classify_mail_delivery_result(relay_payload, expected_recipient="student@priklad.cz")
        self.assertTrue(res_relay["ok"])
        self.assertTrue(res_relay["sent"])
        self.assertTrue(res_relay["relay_accepted"])
        self.assertFalse(res_relay["mailbox_delivered"])
        self.assertFalse(res_relay["delivered"])
        self.assertEqual(res_relay["delivery_stage"], "relay_accepted_data_250")

        # Explicitní důkaz doručení do schránky (DSN / IMAP) -> mailbox_delivered=True, delivery_stage="mailbox_delivery_confirmed"
        dsn_payload = dict(relay_payload, dsn_delivered=True, delivery_proof_type="dsn")
        res_dsn = akademie_zapis.classify_mail_delivery_result(dsn_payload, expected_recipient="student@priklad.cz")
        self.assertTrue(res_dsn["ok"])
        self.assertTrue(res_dsn["relay_accepted"])
        self.assertTrue(res_dsn["mailbox_delivered"])
        self.assertTrue(res_dsn["delivered"])
        self.assertEqual(res_dsn["delivery_stage"], "mailbox_delivery_confirmed")

        # 451 po DATA -> selhání
        fail_payload = dict(relay_payload, smtp_code=451, smtp_response="451 4.7.1 Try later")
        res_fail = akademie_zapis.classify_mail_delivery_result(fail_payload, expected_recipient="student@priklad.cz")
        self.assertFalse(res_fail["ok"])
        self.assertFalse(res_fail["relay_accepted"])
        self.assertFalse(res_fail["mailbox_delivered"])
        self.assertEqual(res_fail["delivery_stage"], "failed")


class TestWaveI1RepoInvariants(unittest.TestCase):
    """Kanonická pravidla (`kanon.json`) a zákaz `db_` proměnných v upravených souborech Vlny I-1."""

    def test_no_forbidden_patterns_or_db_prefixed_names(self) -> None:
        canon = json.loads((NASTROJE_DIR / "kanon.json").read_text(encoding="utf-8"))
        for path in (INFO_POSTA_PY, AKADEMIE_ZAPIS_PY, TISK_PY, PUBLIKACE_PY, NAKUP_JS, OBCHOD_ASTRO, VS_EVIDENCE_TS, MIDDLEWARES_TS, ROUTE_TS, Path(__file__)):
            src = path.read_text(encoding="utf-8")
            for rule in canon["forbidden"]:
                if rule.get("scope") == "core":
                    continue
                self.assertIsNone(
                    re.search(rule["pattern"], src),
                    f"{path.name} porušuje kanon.json: {rule['reason']}",
                )
            if path.suffix == ".py":
                tree = ast.parse(src, filename=str(path))
                for node in ast.walk(tree):
                    if isinstance(node, ast.Name) and node.id.startswith("db_"):
                        self.fail(f"{path.name}:{node.lineno} používá zakázanou proměnnou {node.id!r}")
                    if isinstance(node, ast.arg) and node.arg.startswith("db_"):
                        self.fail(f"{path.name}:{node.lineno} používá zakázaný parametr {node.arg!r}")


if __name__ == "__main__":
    unittest.main(verbosity=2)
