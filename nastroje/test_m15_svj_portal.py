#!/usr/bin/env python3
"""Jednotkové testy (unittest, stdlib) pro krok M-15:
Aktivní klientský SVJ / B2B portál s oprávněními po jednotlivých objektech (`per-building ACL`).

Testovaný modul:
  - nasazeni/produkce/polarita_svj_portal.py
"""

from __future__ import annotations

from contextlib import redirect_stdout
import importlib.util
import io
import json
from pathlib import Path
import subprocess
import sys
import threading
import unittest
import urllib.error
import urllib.request

ROOT = Path(__file__).resolve().parents[1]
PORTAL_PY = ROOT / "nasazeni" / "produkce" / "polarita_svj_portal.py"


def _load_portal_module():
    spec = importlib.util.spec_from_file_location("polarita_svj_portal", PORTAL_PY)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Nelze načíst modul z {PORTAL_PY}")
    module = importlib.util.module_from_spec(spec)
    sys.modules["polarita_svj_portal"] = module
    spec.loader.exec_module(module)
    return module


svj = _load_portal_module()

TEST_QR_SECRET = "polarita-m15-test-hmac-klic-32bajtu-01"


def _make_sessions() -> dict[str, object]:
    return {
        "spravce_a": svj.ClientSession(
            principal_id="spravce.objA@alfa-facility.cz",
            org_id="SPRAVCE-1",
            allowed_building_ids=frozenset({"OBJ-A"}),
            realm=svj.CLIENT_REALM,
            client_id=svj.CLIENT_ID,
            roles=("spravce-objektu",),
            display_name="Správce Křižíkova",
        ),
        "spravce_b": svj.ClientSession(
            principal_id="spravce.objB@alfa-facility.cz",
            org_id="SPRAVCE-1",
            allowed_building_ids=frozenset({"OBJ-B"}),
            realm=svj.CLIENT_REALM,
            client_id=svj.CLIENT_ID,
            roles=("spravce-objektu",),
            display_name="Správce Sokolovská",
        ),
        "spravce_ab": svj.ClientSession(
            principal_id="vedouci@alfa-facility.cz",
            org_id="SPRAVCE-1",
            allowed_building_ids=frozenset({"OBJ-A", "OBJ-B"}),
            realm=svj.CLIENT_REALM,
            client_id=svj.CLIENT_ID,
            roles=("spravce-objektu",),
        ),
        "svj_c": svj.ClientSession(
            principal_id="vybor@svj-lipova22.cz",
            org_id="SVJ-2",
            allowed_building_ids=frozenset({"OBJ-C"}),
            realm=svj.CLIENT_REALM,
            client_id=svj.CLIENT_ID,
            roles=("svj-vybor",),
        ),
    }


class TestM15PerBuildingAcl(unittest.TestCase):
    """Testy přísného serverového řízení přístupu po jednotlivých objektech."""

    def setUp(self) -> None:
        self.portal = svj.SvjPortalService(qr_secret=TEST_QR_SECRET)
        self.sessions = _make_sessions()

    def test_01_allow_own_building_spravce_obj_a(self) -> None:
        s_a = self.sessions["spravce_a"]
        listed = self.portal.list_allowed_buildings(s_a)
        self.assertEqual([b["building_id"] for b in listed], ["OBJ-A"])

        card = self.portal.get_building_card("OBJ-A", s_a)
        self.assertEqual(card["building"]["building_id"], "OBJ-A")
        self.assertEqual(card["realm"], "polarita-klienti")
        self.assertEqual(card["client_id"], "svj-portal")
        self.assertEqual(len(card["paperless_revizni_zpravy"]["platne"]), 1)
        self.assertEqual(len(card["paperless_revizni_zpravy"]["historicke"]), 1)

        spis = self.portal.get_spis("POL-2026-00101", s_a)
        self.assertEqual(spis["building_id"], "OBJ-A")

        doc = self.portal.download_document("DOC-A-01", s_a)
        self.assertEqual(doc["content_type"], "application/pdf")
        self.assertTrue(doc["pdf_bytes"].startswith(b"%PDF-1.4"))

    def test_02_deny_same_org_other_building_obj_b_for_building_spis_pdf(self) -> None:
        s_a = self.sessions["spravce_a"]

        with self.assertRaises(svj.ForbiddenBuildingAclError) as ctx_b:
            self.portal.get_building_card("OBJ-B", s_a)
        self.assertEqual(ctx_b.exception.status_code, 403)
        self.assertEqual(ctx_b.exception.error_code, "FORBIDDEN_BUILDING_ACL")

        with self.assertRaises(svj.ForbiddenBuildingAclError) as ctx_spis:
            self.portal.get_spis("POL-2026-00201", s_a)
        self.assertEqual(ctx_spis.exception.status_code, 403)
        self.assertEqual(ctx_spis.exception.error_code, "FORBIDDEN_BUILDING_ACL")

        with self.assertRaises(svj.ForbiddenBuildingAclError) as ctx_doc:
            self.portal.download_document("DOC-B-01", s_a)
        self.assertEqual(ctx_doc.exception.status_code, 403)
        self.assertEqual(ctx_doc.exception.error_code, "FORBIDDEN_BUILDING_ACL")

        denies = [e for e in self.portal.acl.audit_log if e.outcome == "DENY"]
        self.assertEqual(len(denies), 3)
        self.assertTrue(all(e.http_status == 403 and e.error_code == "FORBIDDEN_BUILDING_ACL" for e in denies))
        self.assertEqual({e.resource_type for e in denies}, {"building", "spis", "document"})

    def test_03_deny_foreign_svj_building_obj_c_bidirectional(self) -> None:
        s_a = self.sessions["spravce_a"]
        s_c = self.sessions["svj_c"]

        for call in (
            lambda: self.portal.get_building_card("OBJ-C", s_a),
            lambda: self.portal.get_spis("POL-2026-00301", s_a),
            lambda: self.portal.download_document("DOC-C-01", s_a),
        ):
            with self.assertRaises(svj.ForbiddenBuildingAclError) as ctx:
                call()
            self.assertEqual(ctx.exception.status_code, 403)
            self.assertEqual(ctx.exception.error_code, "FORBIDDEN_BUILDING_ACL")

        # SVJ-2 smí do OBJ-C, ale nikdy do OBJ-A ani OBJ-B
        card_c = self.portal.get_building_card("OBJ-C", s_c)
        self.assertEqual(card_c["building"]["org_id"], "SVJ-2")
        for forbidden_bid in ("OBJ-A", "OBJ-B"):
            with self.assertRaises(svj.ForbiddenBuildingAclError):
                self.portal.get_building_card(forbidden_bid, s_c)

    def test_04_multi_building_manager_explicit_acl(self) -> None:
        s_ab = self.sessions["spravce_ab"]
        listed = self.portal.list_allowed_buildings(s_ab)
        self.assertEqual([b["building_id"] for b in listed], ["OBJ-A", "OBJ-B"])
        self.assertEqual(self.portal.get_building_card("OBJ-A", s_ab)["building"]["building_id"], "OBJ-A")
        self.assertEqual(self.portal.get_building_card("OBJ-B", s_ab)["building"]["building_id"], "OBJ-B")
        with self.assertRaises(svj.ForbiddenBuildingAclError):
            self.portal.get_building_card("OBJ-C", s_ab)

    def test_05_realm_isolation_rejects_internal_keycloak_realm_and_client(self) -> None:
        for bad_realm, bad_client in (
            ("polarita", "svj-portal"),
            ("master", "svj-portal"),
            ("polarita-klienti", "polarita-kokpit"),
        ):
            bad_sess = svj.ClientSession(
                principal_id="3701-ondrej-nemec",
                org_id="POLARITA",
                allowed_building_ids=frozenset({"OBJ-A"}),
                realm=bad_realm,
                client_id=bad_client,
                roles=("spravce-objektu",),
            )
            with self.assertRaises(svj.ForbiddenBuildingAclError) as ctx:
                self.portal.get_building_card("OBJ-A", bad_sess)
            self.assertEqual(ctx.exception.status_code, 403)
            self.assertEqual(ctx.exception.error_code, "REALM_ISOLATION_VIOLATION")

    def test_06_role_isolation_never_mixes_internal_employee_roles(self) -> None:
        for bad_roles in (
            ("interni-zamestnanec",),
            ("spravce-objektu", "realm-admin"),
            ("role-3701",),
            ("3403-revizak",),
            (),
        ):
            mixed_sess = svj.ClientSession(
                principal_id="3702-filip-urban",
                org_id="SPRAVCE-1",
                allowed_building_ids=frozenset({"OBJ-A"}),
                realm="polarita-klienti",
                client_id="svj-portal",
                roles=bad_roles,
            )
            with self.assertRaises(svj.ForbiddenBuildingAclError) as ctx:
                self.portal.get_building_card("OBJ-A", mixed_sess)
            self.assertEqual(ctx.exception.status_code, 403)
            self.assertEqual(ctx.exception.error_code, "REALM_ISOLATION_VIOLATION")

    def test_07_missing_or_expired_session_returns_401(self) -> None:
        with self.assertRaises(svj.UnauthorizedSessionError) as ctx_none:
            self.portal.get_building_card("OBJ-A", None)
        self.assertEqual(ctx_none.exception.status_code, 401)

        expired = svj.ClientSession(
            principal_id="spravce.objA@alfa-facility.cz",
            org_id="SPRAVCE-1",
            allowed_building_ids=frozenset({"OBJ-A"}),
            realm="polarita-klienti",
            client_id="svj-portal",
            roles=("spravce-objektu",),
            expires_at=1000,
        )
        with self.assertRaises(svj.UnauthorizedSessionError) as ctx_exp:
            self.portal.get_building_card("OBJ-A", expired, now=2000)
        self.assertEqual(ctx_exp.exception.status_code, 401)
        self.assertEqual(ctx_exp.exception.error_code, "SESSION_EXPIRED")

    def test_08_idor_mismatched_building_and_resource_parameters_blocked(self) -> None:
        s_a = self.sessions["spravce_a"]

        with self.assertRaises(svj.ForbiddenBuildingAclError) as ctx1:
            self.portal.get_building_card("OBJ-A", s_a, requested_spis_id="POL-2026-00201")
        self.assertEqual(ctx1.exception.error_code, "FORBIDDEN_BUILDING_ACL")

        with self.assertRaises(svj.ForbiddenBuildingAclError) as ctx2:
            self.portal.get_building_card("OBJ-A", s_a, requested_document_id="DOC-B-01")
        self.assertEqual(ctx2.exception.error_code, "FORBIDDEN_BUILDING_ACL")

        with self.assertRaises(svj.ForbiddenBuildingAclError) as ctx3:
            self.portal.get_spis("POL-2026-00201", s_a, requested_building_id="OBJ-A")
        self.assertEqual(ctx3.exception.error_code, "FORBIDDEN_BUILDING_ACL")

        idor_events = [e for e in self.portal.acl.audit_log if e.event_type == "IDOR_BLOCKED"]
        self.assertEqual(len(idor_events), 3)

    def test_09_path_traversal_and_identifier_injection_blocked(self) -> None:
        s_a = self.sessions["spravce_a"]
        bad_inputs = (
            "../OBJ-B",
            "..%2FOBJ-B",
            "OBJ-A/../../etc/passwd",
            "OBJ-A\\OBJ-B",
            "OBJ-A\x00OBJ-B",
            "OBJ-A;SELECT",
        )
        for bad in bad_inputs:
            with self.subTest(bad=bad):
                with self.assertRaises(svj.InvalidResourceIdentifierError) as ctx:
                    self.portal.get_building_card(bad, s_a)
                self.assertEqual(ctx.exception.status_code, 400)
                self.assertEqual(ctx.exception.error_code, "PATH_TRAVERSAL_BLOCKED")

    def test_10_http_parameter_pollution_duplicate_query_params_blocked(self) -> None:
        router = svj.SvjPortalRouter(self.portal)
        self.portal.register_session_token("tok-spravce-a-test", self.sessions["spravce_a"])

        status, _, body = router.handle(
            "GET",
            "/portal/spisy/POL-2026-00101?building_id=OBJ-A&building_id=OBJ-B",
            {"Authorization": "Bearer tok-spravce-a-test"},
        )
        data = json.loads(body.decode("utf-8"))
        self.assertEqual(status, 403)
        self.assertEqual(data["error_code"], "FORBIDDEN_BUILDING_ACL")
        self.assertTrue(
            any(e.event_type == "QUERY_MANIPULATION_BLOCKED" for e in self.portal.acl.audit_log)
        )


class TestM15QrBookAndServiceRequests(unittest.TestCase):
    """Testy QR Digitální knihy objektu, servisních požadavků, HTML, WSGI/HTTP a CLI."""

    def setUp(self) -> None:
        self.portal = svj.SvjPortalService(qr_secret=TEST_QR_SECRET)
        self.sessions = _make_sessions()
        self.qr_a = self.portal.issue_qr_token("OBJ-A", "ROZ-A1", issued_at=1000, ttl_seconds=3600)
        self.qr_b = self.portal.issue_qr_token("OBJ-B", "ROZ-B1", issued_at=1000, ttl_seconds=3600)

    def test_11_qr_card_authorized_returns_full_digital_book(self) -> None:
        card = svj.resolve_qr_card(
            self.qr_a,
            self.sessions["spravce_a"],
            service=self.portal,
            now=1500,
        )
        self.assertTrue(card["qr_context"]["verified"])
        self.assertEqual(card["qr_context"]["building_id"], "OBJ-A")
        self.assertEqual(card["selected_switchboard"]["switchboard_id"], "ROZ-A1")
        self.assertEqual(len(card["paperless_revizni_zpravy"]["platne"]), 1)
        self.assertEqual(len(card["paperless_revizni_zpravy"]["historicke"]), 1)
        self.assertGreaterEqual(len(card["lhutnik_lhuty"]), 1)
        self.assertGreaterEqual(len(card["zavady"]), 1)
        self.assertGreaterEqual(len(card["fotodokumentace"]), 1)

    def test_12_qr_card_unauthorized_building_returns_403(self) -> None:
        with self.assertRaises(svj.ForbiddenBuildingAclError) as ctx:
            svj.resolve_qr_card(
                self.qr_b,
                self.sessions["spravce_a"],
                service=self.portal,
                now=1500,
            )
        self.assertEqual(ctx.exception.status_code, 403)
        self.assertEqual(ctx.exception.error_code, "FORBIDDEN_BUILDING_ACL")

        # Také nesmí projít manipulace s ?building_id=OBJ-A u tokenu pro OBJ-B
        with self.assertRaises(svj.ForbiddenBuildingAclError) as ctx_mismatch:
            svj.resolve_qr_card(
                self.qr_b,
                self.sessions["spravce_a"],
                service=self.portal,
                requested_building_id="OBJ-A",
                now=1500,
            )
        self.assertEqual(ctx_mismatch.exception.status_code, 403)

    def test_13_qr_card_forged_or_expired_signature_returns_401(self) -> None:
        forged = self.qr_a[:-5] + ("AAAAA" if self.qr_a[-5:] != "AAAAA" else "BBBBB")
        with self.assertRaises(svj.UnauthorizedSessionError) as ctx_forged:
            svj.resolve_qr_card(forged, self.sessions["spravce_a"], service=self.portal, now=1500)
        self.assertEqual(ctx_forged.exception.status_code, 401)
        self.assertEqual(ctx_forged.exception.error_code, "INVALID_QR_SIGNATURE")

        with self.assertRaises(svj.UnauthorizedSessionError) as ctx_expired:
            svj.resolve_qr_card(self.qr_a, self.sessions["spravce_a"], service=self.portal, now=99999)
        self.assertEqual(ctx_expired.exception.status_code, 401)
        self.assertEqual(ctx_expired.exception.error_code, "EXPIRED_QR_TOKEN")

    def test_14_create_service_request_and_track_status_axis(self) -> None:
        created = svj.create_service_request(
            self.sessions["spravce_a"],
            building_id="OBJ-A",
            title="Výměna stykače veřejného osvětlení",
            description="Stykač v rozváděči RH-A1 hlučí při sepnutí.",
            priority="P2",
            switchboard_id="ROZ-A1",
            service=self.portal,
        )
        req_id = created["request_id"]
        self.assertTrue(req_id.startswith("REQ-SVJ-"))
        self.assertEqual(created["building_id"], "OBJ-A")
        self.assertEqual(created["status"], "prijato")
        self.assertTrue(created["bez_emailoveho_ping_pongu"])
        self.assertEqual(
            [s["status"] for s in created["stavova_osa"]],
            ["prijato", "naplanovano", "v_reseni", "hotovo"],
        )

        # Přechody stavové osy: prijato -> naplanovano -> v_reseni -> hotovo
        self.portal.advance_service_request_status(req_id, "naplanovano", actor="3405", note="Termín pátek 09:00")
        self.portal.advance_service_request_status(req_id, "v_reseni", actor="3403", note="Technik na místě")
        done = self.portal.advance_service_request_status(req_id, "hotovo", actor="3403", note="Stykač vyměněn")
        self.assertEqual(done["status"], "hotovo")
        self.assertTrue(all(step["completed"] for step in done["stavova_osa"]))

        # Přeskočení nebo neplatný přechod musí selhat
        with self.assertRaises(svj.InvalidResourceIdentifierError):
            self.portal.advance_service_request_status(req_id, "prijato", actor="3403")

        # Klient vidí založený návrh spisu i aktuální stav tiketu
        spis = self.portal.get_spis(created["spis_id"], self.sessions["spravce_a"])
        self.assertEqual(spis["request_id"], req_id)
        fetched = self.portal.get_service_request(req_id, self.sessions["spravce_a"])
        self.assertEqual(fetched["status"], "hotovo")

    def test_15_create_and_read_service_request_forbidden_building_403(self) -> None:
        with self.assertRaises(svj.ForbiddenBuildingAclError) as ctx_create:
            svj.create_service_request(
                self.sessions["spravce_a"],
                building_id="OBJ-B",
                title="Neoprávněný požadavek",
                description="Pokus zadat požadavek na cizí dům téže firmy.",
                service=self.portal,
            )
        self.assertEqual(ctx_create.exception.status_code, 403)
        self.assertEqual(ctx_create.exception.error_code, "FORBIDDEN_BUILDING_ACL")

        # Založí správce B na OBJ-B, správce A nesmí ani číst stav
        created_b = svj.create_service_request(
            self.sessions["spravce_b"],
            building_id="OBJ-B",
            title="Kontrola svorkovnice RH-B1",
            description="Dotah vývodů stoupačky B.",
            service=self.portal,
        )
        with self.assertRaises(svj.ForbiddenBuildingAclError) as ctx_read:
            self.portal.get_service_request(created_b["request_id"], self.sessions["spravce_a"])
        self.assertEqual(ctx_read.exception.status_code, 403)

    def test_16_html_rendering_xss_safe_and_isolated(self) -> None:
        html_out = svj.render_svj_portal_html(
            self.sessions["spravce_a"],
            service=self.portal,
            message="<script>alert(1)</script>",
        )
        self.assertIn("realm: polarita-klienti", html_out)
        self.assertIn("client: svj-portal", html_out)
        self.assertIn("OBJ-A", html_out)
        self.assertNotIn("OBJ-B", html_out)
        self.assertNotIn("OBJ-C", html_out)
        self.assertNotIn("<script>alert(1)</script>", html_out)
        self.assertIn("&lt;script&gt;alert(1)&lt;/script&gt;", html_out)

    def test_17_wsgi_and_live_http_endpoints_end_to_end(self) -> None:
        self.portal.register_session_token("tok-http-a", self.sessions["spravce_a"])
        wsgi_app = svj.make_wsgi_app(self.portal)

        captured_status: list[str] = []

        def start_response(status: str, _headers: list[tuple[str, str]]) -> None:
            captured_status.append(status)

        wsgi_body = b"".join(
            wsgi_app(
                {
                    "REQUEST_METHOD": "GET",
                    "PATH_INFO": "/portal/buildings/OBJ-B",
                    "QUERY_STRING": "",
                    "HTTP_AUTHORIZATION": "Bearer tok-http-a",
                },
                start_response,
            )
        )
        self.assertEqual(captured_status[0], "403 Forbidden")
        self.assertEqual(json.loads(wsgi_body.decode("utf-8"))["error_code"], "FORBIDDEN_BUILDING_ACL")

        # Živý lokální ThreadingHTTPServer na náhodném portu
        server = svj.create_http_server(host="127.0.0.1", port=0, service=self.portal)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/healthz", timeout=3) as resp:
                self.assertEqual(resp.status, 200)
                health = json.loads(resp.read().decode("utf-8"))
                self.assertEqual(health["realm"], "polarita-klienti")
                self.assertEqual(health["version"], "3.35")

            req_ok = urllib.request.Request(
                f"http://127.0.0.1:{port}/portal/buildings/OBJ-A",
                headers={"Authorization": "Bearer tok-http-a"},
            )
            with urllib.request.urlopen(req_ok, timeout=3) as resp:
                self.assertEqual(resp.status, 200)
                self.assertEqual(json.loads(resp.read().decode("utf-8"))["building"]["building_id"], "OBJ-A")

            req_deny = urllib.request.Request(
                f"http://127.0.0.1:{port}/portal/buildings/OBJ-B",
                headers={"Authorization": "Bearer tok-http-a"},
            )
            with self.assertRaises(urllib.error.HTTPError) as http_err:
                urllib.request.urlopen(req_deny, timeout=3)
            self.assertEqual(http_err.exception.code, 403)
            err_body = http_err.exception.read().decode("utf-8")
            http_err.exception.close()
            self.assertEqual(
                json.loads(err_body)["error_code"],
                "FORBIDDEN_BUILDING_ACL",
            )
        finally:
            server.shutdown()
            server.server_close()

    def test_18_cli_run_acl_pentest_json(self) -> None:
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = svj.main(["--run-acl-pentest", "--json"])
        self.assertEqual(rc, 0)
        report = json.loads(buf.getvalue())
        self.assertTrue(report["passed"])
        self.assertEqual(report["failed_checks"], 0)
        self.assertGreaterEqual(report["total_checks"], 15)
        self.assertEqual(report["realm"], "polarita-klienti")
        self.assertEqual(report["client_id"], "svj-portal")

        proc = subprocess.run(
            [sys.executable, str(PORTAL_PY), "--run-acl-pentest", "--json"],
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertEqual(proc.returncode, 0)
        cli_json = json.loads(proc.stdout)
        self.assertTrue(cli_json["passed"])

    def test_19_security_auth_bypass_qr_bool_lhutnik_url_and_switchboard(self) -> None:
        router = svj.SvjPortalRouter(self.portal)
        self.portal.register_session_token("tok-spravce-a-sec", self.sessions["spravce_a"])

        # 1. Neplatný Bearer nesmí spadnout do fallbacku na X-Auth-* hlavičky
        st_fb, _, body_fb = router.handle(
            "GET",
            "/portal/buildings/OBJ-A",
            {
                "Authorization": "Bearer spatny-token",
                "X-Auth-Principal": "spravce.objA@alfa-facility.cz",
                "X-Auth-Org-Id": "SPRAVCE-1",
                "X-Auth-Realm": svj.CLIENT_REALM,
                "X-Auth-Client-Id": svj.CLIENT_ID,
                "X-Auth-Buildings": "OBJ-A",
            },
        )
        self.assertEqual(st_fb, 401)
        self.assertEqual(json.loads(body_fb.decode("utf-8"))["error_code"], "INVALID_SESSION_TOKEN")

        # 2. Výchozí router nepřijme X-Auth-* hlavičky; router s proxy_shared_secret ano jen při shodě tajemství
        st_no_trust, _, _ = router.handle(
            "GET",
            "/portal/buildings/OBJ-A",
            {
                "X-Auth-Principal": "spravce.objA@alfa-facility.cz",
                "X-Auth-Org-Id": "SPRAVCE-1",
                "X-Auth-Realm": svj.CLIENT_REALM,
                "X-Auth-Client-Id": svj.CLIENT_ID,
                "X-Auth-Buildings": "OBJ-A",
            },
        )
        self.assertEqual(st_no_trust, 401)

        trusted = svj.SvjPortalRouter(
            self.portal,
            trust_proxy_headers=True,
            proxy_shared_secret="tajny-proxy-klic-123",
        )
        st_bad_sec, _, _ = trusted.handle(
            "GET",
            "/portal/buildings/OBJ-A",
            {
                "X-Polarita-Proxy-Secret": "spatny",
                "X-Auth-Principal": "spravce.objA@alfa-facility.cz",
                "X-Auth-Org-Id": "SPRAVCE-1",
                "X-Auth-Realm": svj.CLIENT_REALM,
                "X-Auth-Client-Id": svj.CLIENT_ID,
                "X-Auth-Buildings": "OBJ-A",
            },
        )
        self.assertEqual(st_bad_sec, 401)

        # Nečíselný X-Auth-Expires-At musí vrátit 401
        st_bad_exp, _, _ = trusted.handle(
            "GET",
            "/portal/buildings/OBJ-A",
            {
                "X-Polarita-Proxy-Secret": "tajny-proxy-klic-123",
                "X-Auth-Principal": "spravce.objA@alfa-facility.cz",
                "X-Auth-Org-Id": "SPRAVCE-1",
                "X-Auth-Realm": svj.CLIENT_REALM,
                "X-Auth-Client-Id": svj.CLIENT_ID,
                "X-Auth-Buildings": "OBJ-A",
                "X-Auth-Expires-At": "necislo",
            },
        )
        self.assertEqual(st_bad_exp, 401)

        # 3. QR token s exp=True (bool) musí být odmítnut
        payload_b64 = svj._b64url_encode(
            json.dumps({"bid": "OBJ-A", "swid": "ROZ-A1", "iat": 1000, "exp": True}).encode("utf-8")
        )
        import hmac as _hmac
        import hashlib as _hashlib
        sig_b64 = svj._b64url_encode(
            _hmac.new(TEST_QR_SECRET.encode("utf-8"), f"v1.{payload_b64}".encode("ascii"), _hashlib.sha256).digest()
        )
        with self.assertRaises(svj.UnauthorizedSessionError):
            svj.verify_qr_token(f"v1.{payload_b64}.{sig_b64}", secret=TEST_QR_SECRET, now=0)

        # 4. lhutnik_url s nebezpečným schématem javascript: je v HTML zneškodněno
        self.portal._buildings["OBJ-A"]["lhuty"].append(
            {"typ": "XSS test", "platnost_do": "2027-01-01", "stav": "platna", "lhutnik_url": "javascript:alert(1)"}
        )
        html_out = svj.render_svj_portal_html(self.sessions["spravce_a"], building_id="OBJ-A", service=self.portal)
        self.assertNotIn("javascript:alert(1)", html_out)

        # 5. switchboard_id z jiné budovy je odmítnut
        with self.assertRaises(svj.ForbiddenBuildingAclError):
            self.portal.create_service_request(
                self.sessions["spravce_a"],
                building_id="OBJ-A",
                title="Test",
                description="Test cizího rozváděče",
                switchboard_id="ROZ-B1",
            )

        # 6. HTTP Content-Length limity (400 nečíselný, 413 > 1 MiB)
        server = svj.create_http_server(host="127.0.0.1", port=0, service=self.portal)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            for cl_val, expected_code in (("abc", 400), (str(1_048_577), 413)):
                req = urllib.request.Request(
                    f"http://127.0.0.1:{port}/portal/service-request",
                    data=b"{}",
                    headers={
                        "Authorization": "Bearer tok-spravce-a-sec",
                        "Content-Type": "application/json",
                        "Content-Length": cl_val,
                    },
                    method="POST",
                )
                with self.assertRaises(urllib.error.HTTPError) as http_err:
                    urllib.request.urlopen(req, timeout=3)
                self.assertEqual(http_err.exception.code, expected_code)
                http_err.exception.close()
        finally:
            server.shutdown()
            server.server_close()


if __name__ == "__main__":
    unittest.main()
