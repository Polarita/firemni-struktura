import argparse
from copy import deepcopy
import importlib.util
import io
import json
from pathlib import Path
import sys
import tempfile
import types
import unittest
from unittest.mock import patch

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

    def test_n22_zulip13_django_shell_branch_signatures_and_lifecycle(self):
        """N22: Výchozí Django shell větev pro Zulip 13.3 (bez REST proměnných) musí projít přes přesné signatury Zulip 13.3."""
        # Simulace přesné struktury a signatur Zulip 13.3 (ověřeno proti zulip-test):
        # - do_reactivate_user je v zerver.actions.create_user (NIKOLI zerver.actions.users!)
        # - do_change_user_role(user_profile, value, *, acting_user, notify) vyžaduje povinný keyword parametr notify!
        class _FakeRealm:
            def __init__(self, rid):
                self.id = rid

        class _FakeStream:
            def __init__(self, name, recipient_id, deactivated=False):
                self.name = name
                self.recipient_id = recipient_id
                self.deactivated = deactivated

        class _FakeUser:
            def __init__(self, uid, email, full_name, role, is_active=True):
                self.id = uid
                self.delivery_email = email
                self.full_name = full_name
                self.role = role
                self.is_active = is_active

            def refresh_from_db(self):
                return None

        state = {
            "realm": _FakeRealm(2),
            "users": [],
            "streams": [
                _FakeStream("11-vedeni", 11),
                _FakeStream("14-elektro-a-zakazky", 14),
                _FakeStream("16-finance-a-kancelar", 16),
                _FakeStream("general", 99),
            ],
            "subs": {},  # user_id -> set(recipient_id)
            "calls": [],
        }

        class _QS(list):
            def first(self):
                return self[0] if self else None

            def values_list(self, field, flat=False):
                return [getattr(item, field) for item in self]

        class _RealmMgr:
            def get(self, **kw):
                assert kw == {"id": 2}
                return state["realm"]

        class _UserMgr:
            def filter(self, **kw):
                email = kw.get("delivery_email__iexact", "").lower()
                out = [u for u in state["users"] if u.delivery_email.lower() == email]
                if "is_active" in kw:
                    out = [u for u in out if u.is_active == kw["is_active"]]
                return _QS(out)

        class _StreamMgr:
            def filter(self, **kw):
                names = set(kw.get("name__in") or [])
                out = [s for s in state["streams"] if s.name in names]
                if "deactivated" in kw:
                    out = [s for s in out if s.deactivated == kw["deactivated"]]
                return _QS(out)

        class _SubObj:
            def __init__(self, rid):
                self.recipient_id = rid

        class _SubMgr:
            def filter(self, **kw):
                u = kw["user_profile"]
                rids = set(kw.get("recipient_id__in") or [])
                active = state["subs"].get(u.id, set())
                return _QS([_SubObj(rid) for rid in active if rid in rids])

        Realm = type("Realm", (), {"objects": _RealmMgr()})
        UserProfile = type("UserProfile", (), {"objects": _UserMgr()})
        Stream = type("Stream", (), {"objects": _StreamMgr()})
        Subscription = type("Subscription", (), {"objects": _SubMgr()})

        def do_create_user(email, password, realm, full_name, role=400, *, acting_user):
            u = _FakeUser(len(state["users"]) + 1, email, full_name, role, is_active=True)
            state["users"].append(u)
            state["subs"][u.id] = set()
            state["calls"].append(("create", email, role))
            return u

        def do_reactivate_user(user_profile, *, acting_user):
            user_profile.is_active = True
            state["calls"].append(("reactivate", user_profile.delivery_email))

        def do_change_user_role(user_profile, value, *, acting_user, notify):
            # Přesná signatura Zulip 13.3: notify je povinný keyword-only parametr!
            if not isinstance(notify, bool):
                raise TypeError("notify must be bool")
            user_profile.role = value
            state["calls"].append(("role", user_profile.delivery_email, value, notify))

        def bulk_add_subscriptions(realm, streams, users, *, acting_user):
            for u in users:
                for s in streams:
                    state["subs"].setdefault(u.id, set()).add(s.recipient_id)

        def bulk_remove_subscriptions(realm, users, streams, *, acting_user):
            for u in users:
                for s in streams:
                    state["subs"].setdefault(u.id, set()).discard(s.recipient_id)

        zerver_mod = types.ModuleType("zerver")
        models_mod = types.ModuleType("zerver.models")
        models_mod.Realm = Realm
        models_mod.Stream = Stream
        models_mod.Subscription = Subscription
        models_mod.UserProfile = UserProfile
        actions_mod = types.ModuleType("zerver.actions")
        create_user_mod = types.ModuleType("zerver.actions.create_user")
        create_user_mod.do_create_user = do_create_user
        create_user_mod.do_reactivate_user = do_reactivate_user
        users_mod = types.ModuleType("zerver.actions.users")
        users_mod.do_change_user_role = do_change_user_role
        # Schválně NEEXISTUJE do_reactivate_user v zerver.actions.users — přesně jako v Zulipu 13.3!
        streams_mod = types.ModuleType("zerver.actions.streams")
        streams_mod.bulk_add_subscriptions = bulk_add_subscriptions
        streams_mod.bulk_remove_subscriptions = bulk_remove_subscriptions

        stub_modules = {
            "zerver": zerver_mod,
            "zerver.models": models_mod,
            "zerver.actions": actions_mod,
            "zerver.actions.create_user": create_user_mod,
            "zerver.actions.users": users_mod,
            "zerver.actions.streams": streams_mod,
        }

        def run_script(**kwargs):
            code = self.nz.build_zulip_sync_shell_script(**kwargs)
            buf = io.StringIO()
            with tempfile.TemporaryDirectory() as td:
                script_path = Path(td) / "zulip13_shell.py"
                script_path.write_text(code, encoding="utf-8")
                spec = importlib.util.spec_from_file_location("_zulip13_shell_test", script_path)
                mod = importlib.util.module_from_spec(spec)
                with patch.dict(sys.modules, stub_modules), patch("sys.stdout", buf):
                    spec.loader.exec_module(mod)
            out = buf.getvalue()
            line = [ln for ln in out.splitlines() if ln.startswith("ZULIP_SYNC_OK:")][0]
            return json.loads(line.split("ZULIP_SYNC_OK:", 1)[1].strip())

        # 1. Nástup do 11-vedeni -> role 100 + kanál 11-vedeni
        r1 = run_script(
            email="z13.test@polarita.cz",
            kancelar="11-vedeni",
            full_name="Test Zulip13",
            create_if_missing=True,
            reactivate=True,
        )
        self.assertEqual(r1["role"], 100)
        self.assertTrue(r1["created"])
        self.assertEqual(state["subs"][1], {11, 99})

        # 2. Přesun z 11-vedeni do 14-elektro-revize -> role 400 (s notify=False), odebrán 11-vedeni
        r2 = run_script(
            email="z13.test@polarita.cz",
            kancelar="14-elektro-revize",
            create_if_missing=False,
            reactivate=False,
        )
        self.assertEqual(r2["role"], 400)
        self.assertTrue(r2["role_changed"])
        self.assertIn("11-vedeni", r2["removed_streams"])
        self.assertEqual(state["subs"][1], {14, 99})

        # 3. Deaktivace + návrat do 16-finance-kancelar -> do_reactivate_user z zerver.actions.create_user
        state["users"][0].is_active = False
        r3 = run_script(
            email="z13.test@polarita.cz",
            kancelar="16-finance-kancelar",
            create_if_missing=True,
            reactivate=True,
        )
        self.assertTrue(r3["reactivated"])
        self.assertTrue(r3["is_active"])
        self.assertEqual(r3["role"], 400)
        self.assertEqual(state["subs"][1], {16, 99})
        self.assertIn(("reactivate", "z13.test@polarita.cz"), state["calls"])
        self.assertIn(("role", "z13.test@polarita.cz", 400, False), state["calls"])

    def test_x07_contractor_presun_rejects_unapproved_internal_transfer_and_supports_safe_retry(self):
        """X07: Externista SUB nesmí přesunem získat interní skupinu bez schváleného --typ a nikdy nemá obě skupiny současně."""
        email = "externi.partner@polarita.cz"
        kc_user = {
            "id": "kc-sub-1",
            "username": email,
            "email": email,
            "firstName": "Karel",
            "lastName": "Externí",
            "enabled": True,
            "attributes": {
                "employee_id": ["8101"],
                "branch_id": ["CZ-101"],
                "employment_type": ["SUB"],
            },
        }
        kc_groups = {
            "g-sub": {"id": "g-sub", "name": "sub-externi", "path": "/partneri/sub-externi"},
            "g-14": {"id": "g-14", "name": "14-elektro-revize", "path": "/kancelare/14-elektro-revize"},
        }
        user_group_ids = {"g-sub"}
        mutations = []
        fail_once = {"put_group": True}

        def fake_kc_req(_tok, method, path, data=None, ok_codes=(200, 201, 204)):
            if method == "GET" and path.startswith("/admin/realms/polarita/users?"):
                return [deepcopy(kc_user)]
            if method == "GET" and path == "/admin/realms/polarita/groups?briefRepresentation=false":
                return [{"id": "g-root-k", "name": "kancelare"}, {"id": "g-root-p", "name": "partneri"}]
            if method == "GET" and path == "/admin/realms/polarita/groups/g-root-k/children":
                return [kc_groups["g-14"]]
            if method == "GET" and path == "/admin/realms/polarita/groups/g-root-p/children":
                return [kc_groups["g-sub"]]
            if method == "GET" and path == "/admin/realms/polarita/users/kc-sub-1/groups":
                return [kc_groups[gid] for gid in sorted(user_group_ids)]
            mutations.append((method, path))
            if method == "DELETE" and path.startswith("/admin/realms/polarita/users/kc-sub-1/groups/"):
                user_group_ids.discard(path.rsplit("/", 1)[-1])
                return None
            if method == "PUT" and path == "/admin/realms/polarita/users/kc-sub-1":
                kc_user.update(deepcopy(data))
                return None
            if method == "PUT" and path.startswith("/admin/realms/polarita/users/kc-sub-1/groups/"):
                if fail_once["put_group"]:
                    fail_once["put_group"] = False
                    raise RuntimeError("Dočasný výpadek sítě při PUT group")
                # Nikdy nesmí držet zároveň /partneri/ i /kancelare/!
                gid = path.rsplit("/", 1)[-1]
                user_group_ids.add(gid)
                paths = [kc_groups[g]["path"] for g in user_group_ids]
                has_ext = any(p.startswith("/partneri/") for p in paths)
                has_int = any(p.startswith("/kancelare/") for p in paths)
                self.assertFalse(has_ext and has_int, f"Souběžné interní i externí skupiny: {paths}")
                return None
            if method == "POST" and path == "/admin/realms/polarita/users/kc-sub-1/logout":
                return None
            raise AssertionError(f"Neočekávané KC volání: {method} {path}")

        with patch.object(self.nz, "kc_req", side_effect=fake_kc_req), \
                patch.object(self.nz, "sync_zulip_user", return_value={"status": "ok", "role": 400}) as mock_sync:
            # 1. Přesun externisty bez výslovného --typ MUSÍ selhat před jakoukoli mutací.
            with self.assertRaises(ValueError):
                self.nz.do_presun("tok", argparse.Namespace(email=email, kancelar="14-elektro-revize"))
            self.assertEqual(mutations, [])
            self.assertEqual(user_group_ids, {"g-sub"})
            self.assertEqual(kc_user["attributes"]["employment_type"], ["SUB"])
            mock_sync.assert_not_called()

            # 2. Schválený převod externisty (--typ EMP) s částečným selháním při PUT group:
            with self.assertRaisesRegex(RuntimeError, "Dočasný výpadek"):
                self.nz.do_presun("tok", argparse.Namespace(email=email, kancelar="14-elektro-revize", typ="EMP"))
            # Po částečném selhání je externí skupina již odebrána a interní není souběžně přidělena.
            self.assertEqual(user_group_ids, set())

            # 3. Bezpečné zopakování přesunu po částečném selhání dokončí převod čistě.
            res = self.nz.do_presun("tok", argparse.Namespace(email=email, kancelar="14-elektro-revize", typ="EMP"))
            self.assertEqual(res["group_path"], "/kancelare/14-elektro-revize")
            self.assertEqual(res["employment_type"], "EMP")
            self.assertEqual(user_group_ids, {"g-14"})
            self.assertEqual(kc_user["attributes"]["employment_type"], ["EMP"])
            mock_sync.assert_called_once()
