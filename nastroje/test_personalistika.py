from copy import deepcopy
import importlib.util
import json
from pathlib import Path
import unittest

source = Path(__file__).resolve().parents[1] / "nasazeni/test/personalistika/pracovnici.py"
spec = importlib.util.spec_from_file_location("pracovnici_test", source)
pracovnici = importlib.util.module_from_spec(spec)
spec.loader.exec_module(pracovnici)


class ZkouskaNastupu(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        data = json.loads((pracovnici.S2 / "eval_suite_polarita_extended.json").read_bytes())
        cls.nastupy = [s for s in data["scenarios"] if s["event"]["type"] == "worker_release"]

    def test_prehled_zachova_kazdy_scenar_bez_osobnich_podkladu(self):
        vysledky = pracovnici.vyhodnot(self.nastupy)
        self.assertEqual({p["scenar"] for p in vysledky}, {s["id"] for s in self.nastupy})
        self.assertEqual(len({p["person_no"] for p in vysledky}), len(self.nastupy))
        for p in vysledky:
            self.assertEqual(set(p), {"scenar", "person_no", "rozhodnuti", "duvod", "otisk"})

    def test_predloha_se_musi_shodovat_i_v_akcich(self):
        scenare = deepcopy(self.nastupy)
        scenare[0]["expected"]["required_actions"].append("release_to_calendar")
        with self.assertRaisesRegex(ValueError, scenare[0]["id"]):
            pracovnici.vyhodnot(scenare)


class ZkouskaZulipZivotnihoCyklu(unittest.TestCase):
    """Regresní testy nálezu N22 pro `novy-zamestnanec.py` (presun a navrat)."""

    @classmethod
    def setUpClass(cls):
        nz_source = Path(__file__).resolve().parents[1] / "nasazeni/produkce/novy-zamestnanec.py"
        nz_spec = importlib.util.spec_from_file_location("novy_zamestnanec_personalistika", nz_source)
        cls.nz = importlib.util.module_from_spec(nz_spec)
        nz_spec.loader.exec_module(cls.nz)

    def test_presun_z_vedeni_odebere_vlastnickou_roli_i_kanal_vedeni(self):
        class _FakeClient:
            def __init__(self):
                self.user = {
                    "user_id": 77,
                    "email": "eva.vedeni@polarita.cz",
                    "delivery_email": "eva.vedeni@polarita.cz",
                    "is_active": True,
                    "role": 100,
                }
                self.calls = []

            def find_user_by_email(self, email):
                return self.user if email == self.user["email"] else None

            def update_user_role(self, user_id, role):
                self.calls.append(("role", user_id, role))
                self.user["role"] = role
                return {"result": "success"}

            def remove_subscriptions(self, email, streams):
                self.calls.append(("remove", email, list(streams)))
                return {"result": "success"}

            def add_subscriptions(self, email, streams):
                self.calls.append(("add", email, list(streams)))
                return {"result": "success"}

        client = _FakeClient()
        res = self.nz.sync_zulip_user_via_rest(
            client,
            email="eva.vedeni@polarita.cz",
            kancelar="14-elektro-revize",
            create_if_missing=False,
            reactivate=False,
        )
        self.assertEqual(res["role"], 400)
        self.assertTrue(res["role_changed"])
        self.assertEqual(client.user["role"], 400)
        self.assertIn("11-vedeni", res["removed_streams"])
        self.assertEqual(res["added_streams"], ["14-elektro-a-zakazky", "general"])

    def test_navrat_reaktivuje_deaktivovany_ucet_a_idempotentne_obnovi_prava(self):
        class _FakeClient:
            def __init__(self):
                self.user = {
                    "user_id": 88,
                    "email": "pavel.navrat@polarita.cz",
                    "delivery_email": "pavel.navrat@polarita.cz",
                    "is_active": False,
                    "role": 100,
                }
                self.reactivate_count = 0

            def find_user_by_email(self, email):
                return self.user if email == self.user["email"] else None

            def reactivate_user(self, user_id):
                self.reactivate_count += 1
                self.user["is_active"] = True
                return {"result": "success"}

            def update_user_role(self, user_id, role):
                self.user["role"] = role
                return {"result": "success"}

            def remove_subscriptions(self, email, streams):
                return {"result": "success"}

            def add_subscriptions(self, email, streams):
                return {"result": "success"}

        client = _FakeClient()
        first = self.nz.sync_zulip_user_via_rest(
            client,
            email="pavel.navrat@polarita.cz",
            kancelar="16-finance-kancelar",
            create_if_missing=True,
            reactivate=True,
        )
        self.assertTrue(first["reactivated"])
        self.assertTrue(client.user["is_active"])
        self.assertEqual(client.user["role"], 400)
        self.assertEqual(client.reactivate_count, 1)

        second = self.nz.sync_zulip_user_via_rest(
            client,
            email="pavel.navrat@polarita.cz",
            kancelar="16-finance-kancelar",
            create_if_missing=True,
            reactivate=True,
        )
        self.assertFalse(second["reactivated"])
        self.assertEqual(client.reactivate_count, 1)
