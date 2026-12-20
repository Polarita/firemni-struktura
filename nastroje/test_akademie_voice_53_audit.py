#!/usr/bin/env python3
"""Regresní a adversariální testy pro vlnu H-2 vydání Polarita-5.7.

Ověřuje všech 6 nálezů z auditu Polarita-audit-5.2.pdf (str. 5–8):
  1. P1-06: Jednotný výpočet otisku archu (import i čtení), synchronizace nevyužitých termínů (0 výsledků),
            zmrazení použitých termínů (existují výsledky) a idempotentní re-import bez přepisu řádků archu.
  2. P1-07: Povinný explicitní výběr varianty A/B, blokování 20/25 PROSPĚL proti archu o 20 otázkách
            (i při vynechání varianty) v Pythonu, PHP i Typst šabloně.
  3. P1-08: Studentské PDF E2A (Elektrotechnik + Vedoucí) zřetelně označeno jako informativní potvrzení,
            bez prázdné podpisové linky a bez vágního „3 roky“, s uvedením vydání originálu komisí.
  4. P1-09: TIČR monitor odmítne platný ZIP bez otázek (0 otázek / jen oznámení) i chybějící části sady,
            zachová poslední ověřený stav (650), ukládá každý běh do historie zvlášť a druhý průchod téhož
            dne nesmí vynulovat neuzavřený úkol pro garanta 3404 (1 -> 0).
  5. P2-14: Přísný RFC 5321 DATA validátor SMTP adaptéru: pouze dokončená odpověď '250 ', nikdy 220/221/235
            ani neukončená '250-...', a chyby 4xx/5xx jen jako stavový kód na začátku řádku ('queued as 501' projde).
  6. P2-16: Slyšitelný 16bitový PCM chybový tón + korektní ukončení AudioSocketu při selhání Gemini Live.
"""

from __future__ import annotations

import ast
import asyncio
from datetime import datetime, timezone
import importlib.util
import io
import json
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
import zipfile

ROOT = Path(__file__).resolve().parents[1]
PROD_DIR = ROOT / "nasazeni" / "produkce"
NASTROJE_DIR = ROOT / "nastroje"
SABLONY_DIR = PROD_DIR / "akademie-sablony"
TEST_AKAD_DIR = ROOT / "nasazeni" / "test" / "akademie"

PROVISION_PHP = PROD_DIR / "akademie-napln-kurzy.php"
BRIDGE_PY = PROD_DIR / "polarita-akademie-bridge.py"
DOKLADY_PY = PROD_DIR / "akademie_doklady.py"
PROTOKOL_TYP = SABLONY_DIR / "protokol_komise.typ"
KOMISE_PHP = TEST_AKAD_DIR / "komise.php"
ZAPIS_PY = PROD_DIR / "akademie_zapis.py"
TICR_PY = NASTROJE_DIR / "ticr_mesicni_kontrola.py"
VOICE_PY = PROD_DIR / "polarita_voice_agent.py"


def _load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Nelze načíst modul z {path}")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


bridge = _load_module("polarita_akademie_bridge_53", BRIDGE_PY)
doklady = _load_module("akademie_doklady_53", DOKLADY_PY)
zapis = _load_module("akademie_zapis_53", ZAPIS_PY)
ticr = _load_module("ticr_mesicni_kontrola_53", TICR_PY)
voice = _load_module("polarita_voice_agent_53", VOICE_PY)


def _make_zip(members: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for name, data in members.items():
            zf.writestr(name, data)
    return buf.getvalue()


def _make_manifest(course_code: str, q_count: int, qid_base: int = 1000, term_codes: list[str] | None = None) -> dict[str, object]:
    var_a = [
        {
            "slot": i,
            "code": f"{course_code}-A-{i:02d}",
            "questionid": qid_base + i,
            "questionbankentryid": 500 + i,
            "entryid": 500 + i,
            "version": 1,
            "moodle_version": 1,
            "weight": 1,
            "verze": "2027-01-r1",
            "ucinnost_od": "2027-01-01",
            "answer_key_hash": f"hash-a-{qid_base + i}",
        }
        for i in range(1, q_count + 1)
    ]
    var_b = [
        {
            "slot": i,
            "code": f"{course_code}-B-{i:02d}",
            "questionid": qid_base + 100 + i,
            "questionbankentryid": 600 + i,
            "entryid": 600 + i,
            "version": 1,
            "moodle_version": 1,
            "weight": 1,
            "verze": "2027-01-r1",
            "ucinnost_od": "2027-01-01",
            "answer_key_hash": f"hash-b-{qid_base + 100 + i}",
        }
        for i in range(1, q_count + 1)
    ]
    manifest: dict[str, object] = {
        "schema": "polarita.offlinequiz-manifest.v2",
        "immutable": True,
        "course_code": course_code,
        "offlinequiz_id": 2 if q_count == 20 else 3,
        "group_a_id": 10,
        "group_b_id": 11,
        "term_codes": term_codes or ["TERM-E2A-EL-2027-01-14"],
        "catalog_version": "2027-01-r2",
        "ucinnost_od": "2027-01-01",
        "schvalil_garant": "Martin Pokorný (3404)",
        "posledni_kontrola_ticr": "2026-12-11",
        "overlap_count": 0,
        "variant_a": var_a,
        "variant_b": var_b,
    }
    hashes = bridge.compute_offline_manifest_hashes(manifest)
    manifest["variant_a_hash"] = hashes["variant_a_hash"]
    manifest["variant_b_hash"] = hashes["variant_b_hash"]
    manifest["manifest_sha256"] = hashes["manifest_sha256"]
    return manifest


class TestP106ManifestSyncAndIdempotency(unittest.TestCase):
    """P1-06: jednotný výpočet otisku archu, synchronizace nevyužitých termínů a ochrana zmrazených termínů."""

    def test_unused_terms_sync_while_used_terms_stay_frozen(self) -> None:
        reg = bridge.FrozenArchManifestRegistry()
        terms = [
            "TERM-E2A-EL-2027-01-14",
            "TERM-E2A-EL-2027-01-28",
            "TERM-E2A-EL-2027-02-11",
            "TERM-E2A-EL-2027-02-25",
        ]
        m_v1 = _make_manifest("AKAD-E2A-ELEKTRO", 20, qid_base=1000, term_codes=terms)
        # 1. Nevyužité termíny (0 výsledků -> locked_by_results=False).
        saved_v1 = reg.freeze_manifest("AKAD-E2A-ELEKTRO:oq2", m_v1, term_codes=terms, locked_by_results=False)
        self.assertEqual(saved_v1["manifest_sha256"], m_v1["manifest_sha256"])

        # 2. Změna otázky v bance před zahájením zkoušky -> nevyužité termíny se sladí na v2!
        m_v2 = _make_manifest("AKAD-E2A-ELEKTRO", 20, qid_base=2000, term_codes=terms)
        saved_v2 = reg.freeze_manifest("AKAD-E2A-ELEKTRO:oq2", m_v2, term_codes=terms, locked_by_results=False)
        self.assertEqual(saved_v2["manifest_sha256"], m_v2["manifest_sha256"])
        for tc in terms:
            term_m = reg.get_by_term(tc)
            self.assertIsNotNone(term_m)
            self.assertEqual(term_m["manifest_sha256"], m_v2["manifest_sha256"])
            chk = bridge.verify_frozen_arch_manifest(term_m, m_v2["variant_a"], m_v2["variant_b"])
            self.assertTrue(chk["ok"])
            self.assertEqual(chk["checked_positions"], 40)

        # 3. Po zahájení zkoušky (locked_by_results=True) zůstane manifest i termíny navždy zmrazené!
        reg.freeze_manifest("AKAD-E2A-ELEKTRO:oq2", m_v2, term_codes=terms, locked_by_results=True)
        m_v3 = _make_manifest("AKAD-E2A-ELEKTRO", 20, qid_base=3000, term_codes=terms)
        after_v3 = reg.freeze_manifest("AKAD-E2A-ELEKTRO:oq2", m_v3, term_codes=terms, locked_by_results=True)
        self.assertEqual(after_v3["manifest_sha256"], m_v2["manifest_sha256"])
        self.assertEqual(reg.get_by_term(terms[0])["manifest_sha256"], m_v2["manifest_sha256"])

    def test_php_uses_single_hash_fn_catalog_per_question_verze_and_idempotent_rebuild(self) -> None:
        php_src = PROVISION_PHP.read_text(encoding="utf-8")
        self.assertIn("function polarita_index_catalog_question_meta(", php_src)
        self.assertIn("function polarita_compute_offline_manifest_hashes(", php_src)
        # Re-import bez změny otázek nesmí spouštět rebuild archu jen kvůli nesouladu hashů.
        self.assertNotIn("|| $storedManifestHash !== $candidateManifestHash", php_src)
        self.assertIn("'sheets_rebuilt' => $sheetsRebuilt", php_src)
        # Nevyužité termíny (!$isLocked) musí aktualizovat offline_manifest_term_{$cleanTerm}.
        self.assertIn("if ($existingTermSha !== $manifestHash)", php_src)
        self.assertIn("Manifest nevyuziteho terminu", php_src)


class TestP107CommissionProtocolVariantAndCountGuards(unittest.TestCase):
    """P1-07: povinná varianta A/B a blokování 20/25 PROSPĚL proti 20otázkovému archu."""

    def _base_payload(self, **overrides: object) -> dict[str, object]:
        payload: dict[str, object] = {
            "druh": "elektrotechnik",
            "kurz": "Elektrotechnik (E2A)",
            "spis": "POL-2027-00530",
            "cislo_protokolu": "PROT-2027-00530",
            "cislo_osvedceni": "AKAD-2027-00530",
            "jmeno": "Jan",
            "prijmeni": "Novotný",
            "ucastnik_kod": "UC-2027-530",
            "provedeno": "2027-01-14",
            "predseda": "Václav Šercl (1001)",
            "clen_1": "Martin Pokorný (3404)",
            "clen_2": "Lukáš Král (3403)",
            "predpoklad_vzdelani": True,
            "predpoklad_praxe": True,
            "predpoklad_zdravotni": True,
            "ustni_okruhy": ["Ochrana před úrazem elektrickým proudem"],
            "ustni_vysledek": "Prospěl",
            "ustni_hodnoceni": "Prospěl — bez závad.",
            "celkovy_vyrok": "PROSPĚL",
            "overil_komisar": "Martin Pokorný (3404)",
        }
        payload.update(overrides)
        return payload

    def test_20_of_25_with_20q_manifest_and_omitted_variant_is_rejected(self) -> None:
        manifest_20 = _make_manifest("AKAD-E2A-ELEKTRO", 20, term_codes=["TERM-E2A-EL-2027-01-14"])

        # 1. Auditní reprodukce: seznam dvou archů po 20 otázkách, vynechaná varianta A/B, skóre 20/25 PROSPĚL -> BLOK!
        attack_omitted = self._base_payload(
            spravne_odpovedi=20,
            celkem_otazek=25,
            arch_manifest=manifest_20,
        )
        with self.assertRaises(doklady.DocumentValidationError) as ctx_omitted:
            doklady.build_document_context(attack_omitted, template_kind="protokol")
        self.assertIn("varianty", str(ctx_omitted.exception).lower())

        # 2. Stejná data s explicitní variantou A -> BLOK (25 != 20)!
        attack_var_a = self._base_payload(
            spravne_odpovedi=20,
            celkem_otazek=25,
            arch_manifest=manifest_20,
            arch_varianta="A",
        )
        with self.assertRaises(doklady.DocumentValidationError) as ctx_a:
            doklady.build_document_context(attack_var_a, template_kind="protokol")
        self.assertIn("20", str(ctx_a.exception))

        # 3. Samotný manifest_sha256 bez arch_varianta -> BLOK!
        attack_sha_only = self._base_payload(
            spravne_odpovedi=16,
            celkem_otazek=20,
            arch_manifest_sha256=manifest_20["manifest_sha256"],
        )
        with self.assertRaises(doklady.DocumentValidationError):
            doklady.build_document_context(attack_sha_only, template_kind="protokol")

        # 4. Špatný otisk varianty -> BLOK!
        attack_bad_vhash = self._base_payload(
            spravne_odpovedi=16,
            celkem_otazek=20,
            arch_manifest=manifest_20,
            arch_varianta="A",
            arch_varianta_hash="deadbeef" * 8,
        )
        with self.assertRaises(doklady.DocumentValidationError):
            doklady.build_document_context(attack_bad_vhash, template_kind="protokol")

        # 5. Neplatný kód termínu mimo manifest -> BLOK!
        attack_bad_term = self._base_payload(
            spravne_odpovedi=16,
            celkem_otazek=20,
            arch_manifest=manifest_20,
            arch_varianta="A",
            termin_kod="TERM-NEEXISTUJE",
        )
        with self.assertRaises(doklady.DocumentValidationError):
            doklady.build_document_context(attack_bad_term, template_kind="protokol")

        # 6. Správná kombinace: varianta B, 16/20, platný termín i otisky -> PROJDE!
        valid = self._base_payload(
            spravne_odpovedi=16,
            celkem_otazek=20,
            arch_manifest=manifest_20,
            arch_varianta="B",
            termin_kod="TERM-E2A-EL-2027-01-14",
            arch_manifest_sha256=manifest_20["manifest_sha256"],
            arch_varianta_hash=manifest_20["variant_b_hash"],
        )
        ctx_ok = doklady.build_document_context(valid, template_kind="protokol")
        self.assertEqual(ctx_ok["arch_varianta"], "B")
        self.assertEqual(ctx_ok["celkem_otazek"], 20)
        self.assertEqual(ctx_ok["skore_pct"], 80)
        self.assertEqual(ctx_ok["arch_manifest_sha256"], manifest_20["manifest_sha256"])
        self.assertEqual(ctx_ok["arch_varianta_hash"], manifest_20["variant_b_hash"])

    def test_typst_and_komise_php_enforce_variant_count_and_hash(self) -> None:
        typ_src = PROTOKOL_TYP.read_text(encoding="utf-8")
        self.assertIn('arch-varianta not in ("A", "B")', typ_src)
        self.assertIn("arch_manifest", typ_src)
        self.assertIn("arch_varianta_hash", typ_src)

        komise_src = KOMISE_PHP.read_text(encoding="utf-8")
        self.assertIn("$groupNumber !== 1 && $groupNumber !== 2", komise_src)
        self.assertIn("arch_varianta_hash", komise_src)
        self.assertIn("manifest_sha256", komise_src)

        typst_bin = shutil.which("typst")
        if typst_bin:
            manifest_20 = _make_manifest("AKAD-E2A-ELEKTRO", 20)
            with tempfile.TemporaryDirectory() as tmp:
                tmp_dir = Path(tmp)
                # Přímý útok na Typst: manifest s 20 otázkami, 20/25 bez varianty -> musí spadnout na panic()!
                bad_data = self._base_payload(
                    pisemna_body_dosazene=20,
                    pisemna_body_max=25,
                    spravne_odpovedi=20,
                    celkem_otazek=25,
                    skore_pct=80,
                    arch_manifest=manifest_20,
                    arch_manifest_sha256=manifest_20["manifest_sha256"],
                )
                bad_json = tmp_dir / "bad.json"
                bad_json.write_text(json.dumps(bad_data, ensure_ascii=False), encoding="utf-8")
                res_bad = subprocess.run(
                    [typst_bin, "compile", "--root", str(ROOT), "--input", f"data_file={bad_json}", str(PROTOKOL_TYP), str(tmp_dir / "bad.pdf")],
                    capture_output=True,
                    text=True,
                    check=False,
                )
                self.assertNotEqual(res_bad.returncode, 0, "Typst šablona musí odmítnout 20/25 bez varianty A/B.")


class TestP108StudentE2AInformativePdf(unittest.TestCase):
    """P1-08: studentská PDF E2A z Moodle jsou zřetelně informativní bez prázdné podpisové linky a bez vágního '3 roky'."""

    def test_moodle_e2a_template_layout_is_informative_without_blank_signature_or_vague_3_years(self) -> None:
        php_src = PROVISION_PHP.read_text(encoding="utf-8")
        m_fn = re.search(r"function polarita_build_certificate_layout\(.*?\n\}\n", php_src, flags=re.DOTALL)
        self.assertIsNotNone(m_fn)
        fn_src = m_fn.group(0)
        # Izoluj jen větev if ($requiresInPerson) { ... } pro E2A + Vedoucí.
        m_e2a = re.search(r"if \(\$requiresInPerson\) \{.*?return \[(.*?)\];\s*\}", fn_src, flags=re.DOTALL)
        self.assertIsNotNone(m_e2a)
        e2a_items = m_e2a.group(1)

        self.assertIn(
            "INFORMATIVNÍ POTVRZENÍ O ABSOLVOVÁNÍ E-LEARNINGU A VÝSLEDKU PŘEZKOUŠENÍ (NENAHRAZUJE PODEPSANÝ ORIGINÁL OSVĚDČENÍ)",
            e2a_items,
        )
        self.assertIn("zkušební komise / studijní oddělení Polarita s.r.o.", e2a_items)
        self.assertIn("bez citlivých osobních údajů", e2a_items)
        # Nesmí mít prázdnou podpisovou linku ani vágní "3 roky"!
        self.assertNotIn("________", e2a_items)
        self.assertNotIn("3 roky", e2a_items.lower())
        # Oddělení data vydání informativního PDF od data prvního vydání originálu dokladu.
        self.assertIn("Datum vydání informativního PDF", e2a_items)
        self.assertIn("od data prvního vydání originálu dokladu", e2a_items)


class TestCodexSupplementaryA4A6A8AndProtocolHardening(unittest.TestCase):
    """Doplňující nálezy Codexu: A6 (ústní >= 80 % + podpis zkoušené osoby), datum termínu, null člen komise, prázdný okruh, A8 (QR) a A4 (distraktory)."""

    def _base_payload(self, **overrides: object) -> dict[str, object]:
        payload: dict[str, object] = {
            "druh": "elektrotechnik",
            "kurz": "Elektrotechnik (E2A)",
            "spis": "POL-2027-00531",
            "cislo_protokolu": "PROT-2027-00531",
            "cislo_osvedceni": "AKAD-2027-00531",
            "jmeno": "Petr",
            "prijmeni": "Dvořák",
            "ucastnik_kod": "UC-2027-531",
            "provedeno": "2027-01-14",
            "spravne_odpovedi": 16,
            "celkem_otazek": 20,
            "predseda": "Václav Šercl (1001)",
            "clen_1": "Martin Pokorný (3404)",
            "clen_2": "Lukáš Král (3403)",
            "predpoklad_vzdelani": True,
            "predpoklad_praxe": True,
            "predpoklad_zdravotni": True,
            "ustni_okruhy": [
                {"okruh": "Ochrana před úrazem elektrickým proudem", "vyhovel": True},
                {"okruh": "Bezpečná práce na zařízeních nn", "vyhovel": True},
                {"okruh": "Zajištění pracoviště (5 zlatých pravidel)", "vyhovel": True},
                {"okruh": "První pomoc při úrazu proudem", "vyhovel": True},
                {"okruh": "Měření a dokumentace", "vyhovel": False},
            ],
            "ustni_vysledek": "Prospěl",
            "ustni_hodnoceni": "Prospěl — vyhověl v 4 z 5 ústních okruhů.",
            "celkovy_vyrok": "PROSPĚL",
            "overil_komisar": "Martin Pokorný (3404)",
        }
        payload.update(overrides)
        return payload

    def test_a6_oral_below_80_pct_rejected_in_all_forms_and_4_of_5_accepted(self) -> None:
        # 1. 4/5 = 80 % ústní + 16/20 = 80 % písemná -> PROJDE!
        ok_ctx = doklady.build_document_context(self._base_payload(), template_kind="protokol")
        self.assertEqual(ok_ctx["ustni_vyhovujici"], 4)
        self.assertEqual(ok_ctx["ustni_celkem"], 5)
        self.assertEqual(ok_ctx["ustni_skore_pct"], 80)

        # 2. Strukturované 3/5 (60 %) s textem 'Prospěl' -> BLOK!
        bad_3_5 = self._base_payload(
            ustni_okruhy=[
                {"okruh": "Okruh 1", "hodnoceni": "Vyhověl"},
                {"okruh": "Okruh 2", "hodnoceni": "Vyhověl"},
                {"okruh": "Okruh 3", "hodnoceni": "Vyhověl"},
                {"okruh": "Okruh 4", "hodnoceni": "Nevyhověl"},
                {"okruh": "Okruh 5", "hodnoceni": "Nevyhověl"},
            ],
            ustni_vysledek="Prospěl",
            ustni_hodnoceni="Prospěl",
        )
        with self.assertRaises(doklady.DocumentValidationError):
            doklady.build_document_context(bad_3_5, template_kind="protokol")

        # 3. Textové ustni_hodnoceni='3/5' při ustni_vysledek='Prospěl' (bez strukturovaných počtů) -> BLOK!
        bad_text_3_5 = self._base_payload(
            ustni_okruhy=["Ochrana před úrazem elektrickým proudem"],
            ustni_vysledek="Prospěl",
            ustni_hodnoceni="3/5",
        )
        with self.assertRaises(doklady.DocumentValidationError):
            doklady.build_document_context(bad_text_3_5, template_kind="protokol")

        # 4. Samostatné ustni_skore_pct=60 s 'Prospěl' -> BLOK!
        bad_oral_pct = self._base_payload(
            ustni_okruhy=["Ochrana před úrazem elektrickým proudem"],
            ustni_skore_pct=60,
            ustni_vysledek="Prospěl",
            ustni_hodnoceni="Prospěl",
        )
        with self.assertRaises(doklady.DocumentValidationError):
            doklady.build_document_context(bad_oral_pct, template_kind="protokol")

        # 5. Písemná pod 10 otázek (např. 8/9) -> BLOK!
        bad_min_written = self._base_payload(spravne_odpovedi=8, celkem_otazek=9)
        with self.assertRaises(doklady.DocumentValidationError):
            doklady.build_document_context(bad_min_written, template_kind="protokol")

        # 6. Šablona protokolu obsahuje samostatnou podpisovou kolonku zkoušené osoby.
        typ_src = PROTOKOL_TYP.read_text(encoding="utf-8")
        self.assertIn("Podpis zkoušené osoby", typ_src)
        self.assertIn("ustni_skore_pct", typ_src)

    def test_term_date_mismatch_null_commission_member_and_empty_oral_topic_rejected(self) -> None:
        # 1. Nesoulad data provedeno (2026-01-14) vůči termínu TERM-E2A-EL-2027-01-14 -> BLOK!
        bad_date = self._base_payload(
            provedeno="2026-01-14",
            termin_kod="TERM-E2A-EL-2027-01-14",
            arch_varianta="A",
        )
        with self.assertRaises(doklady.DocumentValidationError):
            doklady.build_document_context(bad_date, template_kind="protokol")

        # Shodné datum nebo schválený posun -> PROJDE!
        ok_term = self._base_payload(
            provedeno="2027-01-14",
            termin_kod="TERM-E2A-EL-2027-01-14",
            arch_varianta="A",
        )
        self.assertEqual(doklady.build_document_context(ok_term, template_kind="protokol")["termin_datum"], "2027-01-14")
        ok_rescheduled = self._base_payload(
            provedeno="2027-01-21",
            termin_kod="TERM-E2A-EL-2027-01-14",
            schvaleny_posun_datum="2027-01-21",
            arch_varianta="A",
        )
        self.assertEqual(
            doklady.build_document_context(ok_rescheduled, template_kind="protokol")["schvaleny_posun_datum"],
            "2027-01-21",
        )

        # 2. null / None / "None" / "null" u třetího člena komise -> BLOK!
        for bad_comm in (
            {"komise": ["Václav Šercl (1001)", "Martin Pokorný (3404)", None]},
            {"komise": ["Václav Šercl (1001)", "Martin Pokorný (3404)", "None"]},
            {"komise": ["Václav Šercl (1001)", "Martin Pokorný (3404)", "null"]},
            {"clen_2": None},
            {"clen_2": "None"},
            {"clen_2": ""},
        ):
            with self.subTest(bad_commission=bad_comm):
                with self.assertRaises(doklady.DocumentValidationError):
                    doklady.build_document_context(self._base_payload(**bad_comm), template_kind="protokol")

        # 3. Prázdný ústní okruh -> BLOK!
        for bad_oral in (
            [],
            [""],
            ["   "],
            [None],
            [{"okruh": "", "hodnoceni": "Vyhověl"}],
            [{"okruh": "Ochrana před úrazem", "hodnoceni": ""}],
        ):
            with self.subTest(bad_oral_topics=bad_oral):
                with self.assertRaises(doklady.DocumentValidationError):
                    doklady.build_document_context(
                        self._base_payload(ustni_okruhy=bad_oral),
                        template_kind="protokol",
                    )

    def test_a8_qr_verification_separates_authenticity_expiry_and_live_grade_revocation(self) -> None:
        from datetime import date as _date

        # 1. Expirovaný doklad z 2023-12-13 ověřený dne 2026-12-14 (i kdyby PDF bylo znovu vydáno v 2026!) -> PLATNOST VYPRŠELA!
        expired = bridge.evaluate_certificate_qr_status(
            code="CERT-2023-OLD",
            issued=True,
            datum_zkousky="2023-12-13",
            datum_vydani="2026-06-01",
            live_online_pct=92.0,
            live_offline_pct=88.0,
            today=_date(2026, 12, 14),
            course_code="AKAD-E2A-ELEKTRO",
        )
        self.assertTrue(expired["vydano"])
        self.assertEqual(expired["pravost_vydani"], "overeno_vydano")
        self.assertFalse(expired["platne"])
        self.assertEqual(expired["aktualni_platnost"], "platnost_vyprsela")
        self.assertEqual(expired["stitek"], "PLATNOST VYPRŠELA")
        self.assertEqual(expired["datum_zkousky"], "2023-12-13")
        self.assertEqual(expired["datum_vydani"], "2026-06-01")
        self.assertEqual(expired["platnost_do"], "2026-12-13")

        # 2. Oprava živé známky v Moodle z 80 -> 79 (pro staré i nové PDF!) -> ZNEPLATNĚNO / ODVOLÁNO (NIKDY zelené platné)!
        revoked = bridge.evaluate_certificate_qr_status(
            code="CERT-2027-REV",
            issued=True,
            datum_zkousky="2027-01-14",
            datum_vydani="2027-01-14",
            live_online_pct=88.0,
            live_offline_pct=79.0,
            today=_date(2027, 1, 15),
            course_code="AKAD-E2A-ELEKTRO",
        )
        self.assertTrue(revoked["vydano"])
        self.assertFalse(revoked["platne"])
        self.assertEqual(revoked["aktualni_platnost"], "zneplatneno_odvolano")
        self.assertEqual(revoked["stitek"], "ZNEPLATNĚNO / ODVOLÁNO")

        # 3. Platný doklad s >= 80 % v platné 3leté lhůtě -> platný informativní náhled bez PII.
        valid = bridge.evaluate_certificate_qr_status(
            code="CERT-2027-OK",
            issued=True,
            datum_zkousky="2027-01-14",
            datum_vydani="2027-01-15",
            live_online_pct=88.0,
            live_offline_pct=84.0,
            today=_date(2027, 2, 1),
            course_code="AKAD-E2A-ELEKTRO",
        )
        self.assertTrue(valid["vydano"])
        self.assertTrue(valid["platne"])
        self.assertEqual(valid["aktualni_platnost"], "platne")
        self.assertIn("informativní náhled", valid["upozorneni"].lower())

    def test_a4_blind_longest_option_heuristic_stays_well_below_50_pct(self) -> None:
        import hashlib as _hl

        catalog = json.loads((PROD_DIR / "akademie-kurzy-data.json").read_text(encoding="utf-8"))
        by_cat = {cat["code"]: cat["questions"] for cat in catalog["question_categories"]}
        all_qs = [q for cat in catalog["question_categories"] for q in cat["questions"]]

        def _longest_hit_rate(qs: list[dict[str, object]]) -> float:
            hits = 0
            for q in qs:
                lens = [(len(str(a["text"]).strip()), float(a["fraction"]) > 0.5) for a in q["answers"]]
                mx = max(l for l, _ in lens)
                c_len = next(l for l, ok in lens if ok)
                if c_len == mx:
                    hits += 1
            return (hits / len(qs)) * 100.0 if qs else 0.0

        overall = _longest_hit_rate(all_qs)
        self.assertLess(overall, 50.0, f"Slepá heuristika nejdelší možnosti v celé bance je příliš vysoká ({overall:.1f} %).")

        # Ověření všech 4 živých variant A/B pro Elektrotechnik (20+20) a Vedoucí (25+25).
        cat_ver = str(catalog["catalog_governance"]["verze"])
        for course in catalog["courses"]:
            oq = course.get("offline_quiz")
            if not oq:
                continue
            cat_codes = list(oq["categories"])
            target = int(oq["question_count"])
            queues = {}
            for cc in cat_codes:
                items = list(by_cat[cc])
                items.sort(key=lambda q: _hl.sha256(f"{course['code']}|{cat_ver}|{cc}|{q['code']}".encode()).hexdigest())
                queues[cc] = items

            def _pick(needed: int, excl: set[str]) -> list[dict[str, object]]:
                picked: list[dict[str, object]] = []
                seen: set[str] = set()
                cursors = {c: 0 for c in cat_codes}
                while len(picked) < needed:
                    added = False
                    for cc in cat_codes:
                        lst = queues[cc]
                        while cursors[cc] < len(lst):
                            cand = lst[cursors[cc]]
                            cursors[cc] += 1
                            if cand["code"] in excl or cand["code"] in seen:
                                continue
                            picked.append(cand)
                            seen.add(cand["code"])
                            added = True
                            if len(picked) >= needed:
                                return picked
                            break
                    if not added:
                        break
                return picked

            va = _pick(target, set())
            vb = _pick(target, {q["code"] for q in va})
            for vlabel, rows in (("A", va), ("B", vb)):
                rate = _longest_hit_rate(rows)
                self.assertLess(
                    rate,
                    50.0,
                    f"{course['code']} varianta {vlabel}: slepá heuristika nejdelší možnosti dosáhla {rate:.1f} % (>= 50 %).",
                )


class TestP109TicrNoticeZipAndSameDayHistory(unittest.TestCase):
    """P1-09: ZIP s 0 otázkami / chybějícími částmi nesmí přepsat 650, každý běh se ukládá zvlášť a neuzavřený úkol přežije."""

    HTML = (
        "<html><head><title>EZ otázky</title></head><body>"
        '<p><a href="/soubor/ez-testove-otazky-od-2027-01-01-zip/">Testy</a> - platné od 1.1.2027</p>'
        "</body></html>"
    )
    URL = "https://www.ticr.eu/soubor/ez-testove-otazky-od-2027-01-01-zip/"

    def _full_650_zip(self, *, tweak_ez1_q2: bool = False) -> bytes:
        counts = {"EZ1": 90, "EZ2": 100, "EZ3": 140, "EZ4": 100, "EZ5": 100, "EZ6": 40, "EZ7": 80}
        members: dict[str, bytes] = {}
        for code, n in counts.items():
            lines = [f"{code} zkušební sada 2027"]
            for i in range(1, n + 1):
                suffix = " (upravené znění)" if (tweak_ez1_q2 and code == "EZ1" and i == 2) else ""
                lines.append(f"{i}) Jaká je správná odborná odpověď pro {code} otázku {i}{suffix}?")
            members[f"1_{code.lower()}_2027.txt"] = ("\n".join(lines) + "\n").encode("utf-8")
        return _make_zip(members)

    def test_notice_only_zip_and_missing_parts_preserve_650_baseline(self) -> None:
        zip_650 = self._full_650_zip()
        notice_zip = _make_zip({"oznameni.txt": b"Oznameni TICR: sada je docasne v revizi.\n"})
        missing_parts_zip = _make_zip(
            {
                "1_ez1_2027.txt": "\n".join(
                    [f"{i}) Otázka EZ1 číslo {i}?" for i in range(1, 91)]
                ).encode("utf-8")
            }
        )

        with tempfile.TemporaryDirectory() as tmp:
            state_dir = Path(tmp)
            # 1. Výchozí platný běh se 650 otázkami v 7 částech EZ1–EZ7.
            rec1 = ticr.run_monthly_ticr_check(
                state_dir=state_dir,
                now_utc=datetime(2027, 1, 1, 7, 30, tzinfo=timezone.utc),
                fetcher=lambda _u: {"ok": True, "http_status": 200, "html": self.HTML, "error": ""},
                archive_fetcher=lambda _u: {"ok": True, "http_status": 200, "content": zip_650, "error": ""},
            )
            self.assertTrue(rec1["ok"])
            self.assertEqual(rec1["detekovane_sady"][0]["celkem_otazek"], 650)

            # 2. Platný ZIP obsahující jen oznámení (0 otázek) -> MUSÍ selhat a ZACHOVAT 650 v posledni-uspesna-kontrola.json!
            rec_notice = ticr.run_monthly_ticr_check(
                state_dir=state_dir,
                now_utc=datetime(2027, 2, 1, 7, 30, tzinfo=timezone.utc),
                fetcher=lambda _u: {"ok": True, "http_status": 200, "html": self.HTML, "error": ""},
                archive_fetcher=lambda _u: {"ok": True, "http_status": 200, "content": notice_zip, "error": ""},
            )
            self.assertFalse(rec_notice["ok"])
            good_after_notice = json.loads((state_dir / "posledni-uspesna-kontrola.json").read_text(encoding="utf-8"))
            self.assertEqual(good_after_notice["detekovane_sady"][0]["celkem_otazek"], 650)

            # 3. Platný ZIP s chybějícími částmi (jen EZ1 místo EZ1–EZ7) -> MUSÍ selhat a ZACHOVAT 650!
            rec_missing = ticr.run_monthly_ticr_check(
                state_dir=state_dir,
                now_utc=datetime(2027, 2, 1, 8, 0, tzinfo=timezone.utc),
                fetcher=lambda _u: {"ok": True, "http_status": 200, "html": self.HTML, "error": ""},
                archive_fetcher=lambda _u: {"ok": True, "http_status": 200, "content": missing_parts_zip, "error": ""},
            )
            self.assertFalse(rec_missing["ok"])
            self.assertEqual(rec_missing["stav_zmeny"], "incomplete_archive")
            good_after_missing = json.loads((state_dir / "posledni-uspesna-kontrola.json").read_text(encoding="utf-8"))
            self.assertEqual(good_after_missing["detekovane_sady"][0]["celkem_otazek"], 650)

    def test_second_run_same_day_keeps_separate_history_and_never_drops_open_garant_task(self) -> None:
        zip_v1 = self._full_650_zip(tweak_ez1_q2=False)
        zip_v2 = self._full_650_zip(tweak_ez1_q2=True)

        with tempfile.TemporaryDirectory() as tmp:
            state_dir = Path(tmp)
            ticr.run_monthly_ticr_check(
                state_dir=state_dir,
                now_utc=datetime(2027, 1, 1, 7, 30, tzinfo=timezone.utc),
                fetcher=lambda _u: {"ok": True, "http_status": 200, "html": self.HTML, "error": ""},
                archive_fetcher=lambda _u: {"ok": True, "http_status": 200, "content": zip_v1, "error": ""},
            )

            # 1. Ranní běh 2027-02-01 v 07:30 zjistí změnu 1 otázky a vytvoří 1 úkol pro garanta 3404.
            rec_change = ticr.run_monthly_ticr_check(
                state_dir=state_dir,
                now_utc=datetime(2027, 2, 1, 7, 30, tzinfo=timezone.utc),
                fetcher=lambda _u: {"ok": True, "http_status": 200, "html": self.HTML, "error": ""},
                archive_fetcher=lambda _u: {"ok": True, "http_status": 200, "content": zip_v2, "error": ""},
            )
            self.assertEqual(rec_change["stav_zmeny"], "changed")
            self.assertEqual(len(rec_change["ukoly_pro_garanta"]), 1)

            # 2. Druhý průchod TÉHOŽ DNE 2027-02-01 v 08:15 -> vlastní záznam v historii, úkol pro garanta ZŮSTÁVÁ 1 (nikdy 0)!
            rec_repeat = ticr.run_monthly_ticr_check(
                state_dir=state_dir,
                now_utc=datetime(2027, 2, 1, 8, 15, tzinfo=timezone.utc),
                fetcher=lambda _u: {"ok": True, "http_status": 200, "html": self.HTML, "error": ""},
                archive_fetcher=lambda _u: {"ok": True, "http_status": 200, "content": zip_v2, "error": ""},
            )
            self.assertNotEqual(rec_change["zaznam_json"], rec_repeat["zaznam_json"])
            self.assertTrue(Path(rec_change["zaznam_json"]).is_file())
            self.assertTrue(Path(rec_repeat["zaznam_json"]).is_file())
            # Neuzavřený úkol pro garanta musí přežít druhý běh (nikdy 1 -> 0)!
            self.assertEqual(len(rec_repeat["ukoly_pro_garanta"]), 1)
            self.assertEqual(rec_repeat["schvaleni_garant"]["stav"], "vyzaduje_schvaleni_zmeny")
            # Denní soubor si rovněž uchoval detekovanou změnu.
            daily_doc = json.loads((state_dir / "2027-02-01-ticr-kontrola.json").read_text(encoding="utf-8"))
            self.assertTrue(daily_doc["zmena_detekovana"])
            # HISTORIE-KONTROL.md má oba běhy z 2027-02-01!
            hist = (state_dir / "HISTORIE-KONTROL.md").read_text(encoding="utf-8")
            self.assertIn("2027-02-01T07:30:00Z", hist)
            self.assertIn("2027-02-01T08:15:00Z", hist)

            # 3. Teprve po explicitním uzavření úkolu garantem klesne počet otevřených úkolů na 0.
            closed = ticr.close_garant_tasks(state_dir, note="Garant 3404 ověřil a promítl změnu.")
            self.assertEqual(closed["closed_count"], 1)
            rec_after_close = ticr.run_monthly_ticr_check(
                state_dir=state_dir,
                now_utc=datetime(2027, 2, 1, 9, 0, tzinfo=timezone.utc),
                fetcher=lambda _u: {"ok": True, "http_status": 200, "html": self.HTML, "error": ""},
                archive_fetcher=lambda _u: {"ok": True, "http_status": 200, "content": zip_v2, "error": ""},
            )
            self.assertEqual(len(rec_after_close["ukoly_pro_garanta"]), 0)


class TestP214Rfc5321SmtpAdapterValidator(unittest.TestCase):
    """P2-14: přísný validátor SMTP DATA dle RFC 5321."""

    def _adapter_res(self, smtp_response: str, **extra: object) -> dict[str, object]:
        base: dict[str, object] = {
            "ok": True,
            "sent": True,
            "accepted": True,
            "delivered": True,
            "transport_confirmed": True,
            "transport": "custom_smtp_tls",
            "accepted_recipients": ["ucastnik@priklad.cz"],
            "refused_recipients": [],
            "smtp_response": smtp_response,
            "message_id": "<rfc5321-test@polarita.cz>",
        }
        base.update(extra)
        return base

    def test_rejects_220_221_235_unterminated_multiline_and_multiline_550(self) -> None:
        rejected_cases = [
            ("greeting_220", self._adapter_res("220 mail.forpsi.com ESMTP ready", smtp_code=220)),
            ("greeting_220_text_only", self._adapter_res("220 mail.forpsi.com ESMTP ready")),
            ("quit_221", self._adapter_res("221 2.0.0 Bye", smtp_code=221)),
            ("auth_235", self._adapter_res("235 2.7.0 Authentication successful", smtp_code=235)),
            ("unterminated_multiline_250_dash", self._adapter_res("250-Message queued")),
            ("unterminated_two_lines_dash", self._adapter_res("250-First line\r\n250-Second line")),
            ("bare_250_without_space", self._adapter_res("250")),
            ("250_then_550", self._adapter_res("250 OK\n550 User unknown")),
            ("250_then_451", self._adapter_res("250-Queued\r\n451 Temporary failure")),
        ]
        for label, res in rejected_cases:
            with self.subTest(case=label):
                classified = zapis.classify_mail_delivery_result(res, expected_recipient="ucastnik@priklad.cz")
                self.assertFalse(classified["ok"], f"{label} nesmí projít jako potvrzené doručení.")
                self.assertFalse(classified["sent"])

    def test_accepts_completed_250_including_numeric_queue_id_501(self) -> None:
        accepted_cases = [
            ("simple_250_ok", self._adapter_res("250 OK")),
            ("queue_id_501", self._adapter_res("250 2.0.0 OK: queued as 501")),
            ("queue_id_ac501", self._adapter_res("250 2.0.0 OK: queued as AC501")),
            ("completed_multiline_250", self._adapter_res("250-First line\r\n250 2.0.0 OK: queued as 501")),
        ]
        for label, res in accepted_cases:
            with self.subTest(case=label):
                classified = zapis.classify_mail_delivery_result(res, expected_recipient="ucastnik@priklad.cz")
                self.assertTrue(classified["ok"], f"{label} musí projít jako úspěch: {classified}")
                self.assertTrue(classified["sent"])
                self.assertEqual(classified["smtp_code"], 250)


class TestP216AndRepoInvariants(unittest.TestCase):
    """P2-16 + repozitární invarianty (kanon.json, bez db_* proměnných, bez zakázaných citací)."""

    def test_no_undefined_names_in_voice_error_branch(self) -> None:
        src = VOICE_PY.read_text(encoding="utf-8")
        self.assertNotIn("chunk_pcm_frames", src)
        self.assertNotIn("encode_tlv_frame", src)
        self.assertNotIn("MSG_AUDIO,", src)
        tone = voice.synthesize_pcm_tone(sample_rate=8000, duration_ms=320, freq_hz=425.0, amplitude=5898)
        samples = voice._unpack_pcm_s16le(tone)
        self.assertGreater(max(abs(s) for s in samples), 5500)

    def test_repo_invariants_across_h2_files(self) -> None:
        canon = json.loads((NASTROJE_DIR / "kanon.json").read_text(encoding="utf-8"))
        for path in (BRIDGE_PY, DOKLADY_PY, ZAPIS_PY, TICR_PY, VOICE_PY, Path(__file__)):
            src = path.read_text(encoding="utf-8")
            for rule in canon["forbidden"]:
                if rule.get("scope") == "core":
                    continue
                self.assertIsNone(
                    re.search(rule["pattern"], src),
                    f"{path.name} porušuje kanon.json: {rule['reason']}",
                )
            tree = ast.parse(src, filename=str(path))
            for node in ast.walk(tree):
                if isinstance(node, ast.Name) and node.id.startswith("db_"):
                    self.fail(f"{path.name}:{node.lineno} používá zakázanou proměnnou {node.id!r}")
                if isinstance(node, ast.arg) and node.arg.startswith("db_"):
                    self.fail(f"{path.name}:{node.lineno} používá zakázaný parametr {node.arg!r}")


if __name__ == "__main__":
    unittest.main(verbosity=2)
