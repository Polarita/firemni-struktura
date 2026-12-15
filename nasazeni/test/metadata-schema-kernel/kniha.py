"""Kontrolované termíny v interní digitální knize objektu TEST."""
from datetime import date
import re

from zaznamy import Problem, identifier, query


POVOLENE_DRUHY_REVIZE = frozenset({"revizni-zprava", "revize"})
PLATNE_DRUHY_DOKUMENTU = frozenset({"revizni-zprava", "revize", "faktura", "objednavka", "priloha", "neovereno", "jiny"})
ZAKAZANE_DRUHY_REVIZE = frozenset(
    {
        "",
        "faktura",
        "invoice",
        "neovereno",
        "neklasifikovano",
        "pending_ocr",
        "ke-kontrole",
        "objednavka",
        "priloha",
        "jiny",
    }
)
NEOVERENE_STAVY_OCR = frozenset({"ke-kontrole", "ke kontrole", "neovereno", "pending_ocr", "v-karantene", "odmitnuto"})
OBJEKT_ZARIZENI_RE = re.compile(r"[A-Z0-9][A-Z0-9_-]{0,47}")
ROZSAH_POLOZKA_RE = re.compile(r"[A-Z0-9][A-Z0-9_/-]{0,96}")


def over_zpusobilost_prilohy(priloha):
    """Ověří, zda příloha smí založit platný termín revize v knize objektu (R4).

    Vyžaduje dokončené OCR ('ocr-hotovo'), ručně potvrzený druh dokumentu
    (`druh_potvrzen is True`, nikdy `'legacy-auto'`), explicitní typ
    `'revizni-zprava'` nebo `'revize'` a platné ID dokumentu.
    """
    if not isinstance(priloha, dict) or not priloha.get("dokument"):
        return False, "Příloha nemá archivovaný dokument."
    if "objekt" in priloha:
        obj = str(priloha.get("objekt") or "").strip()
        if not obj or not OBJEKT_ZARIZENI_RE.fullmatch(obj):
            return False, "Chybí platná vazba revizní zprávy na objekt."
    stav = str(priloha.get("stav") or "").strip().lower()
    if stav != "ocr-hotovo" or stav in NEOVERENE_STAVY_OCR:
        return False, "Neověřené OCR (stav ke kontrole / neověřeno / pending_ocr) nesmí založit termín revize."
    if str(priloha.get("druh_zdroj") or "").strip().lower() == "legacy-auto":
        return False, "Historický automatický typ (legacy-auto) vyžaduje ruční potvrzení technika."
    if priloha.get("druh_potvrzen") is not True:
        return False, "Druh dokumentu nebyl ručně potvrzen technikem (druh_potvrzen není True)."
    raw_druh = priloha.get("druh_dokumentu")
    if raw_druh is None:
        return False, "Příloha nemá klasifikovaný druh dokumentu (druh_dokumentu je NULL)."
    druh = str(raw_druh).strip().lower()
    if not druh or druh in ZAKAZANE_DRUHY_REVIZE or druh not in POVOLENE_DRUHY_REVIZE:
        return False, f"Příloha typu '{druh or 'neklasifikovano'}' nesmí založit platný termín revize."
    return True, "ok"


def oznaceni(kod):
    if not re.fullmatch(r"POL-[0-9]{4}-[0-9]{5}", kod):
        raise Problem(400, "Neplatné číslo spisu.")
    return kod


def prehled(data, kod):
    rows = query(data, """
        SELECT coalesce((SELECT jsonb_agg(to_jsonb(r) ORDER BY objekt,zarizeni)
            FROM polarita_test_spisy.kniha_objektu r WHERE r.case_id=k.case_id),'[]'::jsonb)
        FROM polarita_test_spisy.karty k WHERE k.case_id=:'kod';""", kod=oznaceni(kod))
    if rows is None:
        raise Problem(404, "Spis nebyl nalezen.")
    return rows


def historie(data, kod):
    rows = query(data, """
        SELECT coalesce((SELECT jsonb_agg(to_jsonb(r) ORDER BY objekt,zarizeni,revize DESC,verze DESC)
            FROM polarita_test_spisy.kniha_objektu_historie r WHERE r.case_id=k.case_id),'[]'::jsonb)
        FROM polarita_test_spisy.karty k WHERE k.case_id=:'kod';""", kod=oznaceni(kod))
    if rows is None:
        raise Problem(404, "Spis nebyl nalezen.")
    return rows


def potvrdit_druh(data, kod, priloha_id, body):
    """Aplikační cesta technika pro potvrzení druhu dokumentu (a případného rozsahu více zařízení) po OCR."""
    clean_kod = oznaceni(kod)
    clean_id = identifier(priloha_id)
    if not isinstance(body, dict):
        raise Problem(400, "Zadejte druh dokumentu k potvrzení.")
    allowed_keys = {"druh_dokumentu", "vice_zarizeni", "rozsah_zarizeni"}
    if "druh_dokumentu" not in body or not set(body.keys()).issubset(allowed_keys):
        raise Problem(400, "Vyplňte druh_dokumentu (volitelně vice_zarizeni a rozsah_zarizeni).")
    druh = str(body.get("druh_dokumentu") or "").strip().lower()
    if druh not in PLATNE_DRUHY_DOKUMENTU:
        raise Problem(400, f"Neplatný druh dokumentu '{druh}'.")

    raw_vice = body.get("vice_zarizeni", False)
    if isinstance(raw_vice, bool):
        vice = raw_vice
    elif isinstance(raw_vice, str):
        vice = raw_vice.strip().lower() in {"1", "true", "ano", "on"}
    else:
        raise Problem(400, "Pole vice_zarizeni musí být logická hodnota.")

    rozsah: list[str] = []
    if vice:
        raw_rozsah = body.get("rozsah_zarizeni")
        if isinstance(raw_rozsah, str):
            raw_list = [x.strip() for x in raw_rozsah.split(",") if x.strip()]
        elif isinstance(raw_rozsah, list):
            raw_list = [str(x).strip() for x in raw_rozsah if str(x).strip()]
        else:
            raw_list = []
        if not raw_list:
            raise Problem(400, "Při volbě vice_zarizeni=True zadejte alespoň jedno zařízení v poli rozsah_zarizeni.")
        for item in raw_list:
            if not ROZSAH_POLOZKA_RE.fullmatch(item):
                raise Problem(400, f"Neplatné označení zařízení v rozsahu: '{item}'.")
            if item not in rozsah:
                rozsah.append(item)

    ok = query(
        data,
        """SELECT to_jsonb(polarita_test_spisy.oznac_druh_sanonu(
            :'id'::uuid, :'kod', :'druh', :'vice'::boolean,
            CASE WHEN :'rozsah_csv' = '' THEN ARRAY[]::text[] ELSE string_to_array(:'rozsah_csv', ',') END
        ));""",
        id=clean_id,
        kod=clean_kod,
        druh=druh,
        vice="true" if vice else "false",
        rozsah_csv=",".join(rozsah),
    )
    if not ok:
        raise Problem(404, "Příloha nebyla pro daný spis nalezena nebo nelze nastavit zadaný druh.")
    row = query(
        data,
        """SELECT to_jsonb(p) FROM polarita_test_spisy.potvrzeni_sanonu p
           WHERE p.priloha=:'id'::uuid AND p.case_id=:'kod';""",
        id=clean_id,
        kod=clean_kod,
    )
    if row is None:
        raise Problem(404, "Potvrzená příloha nebyla nalezena.")
    return row


def zaznam(data, kod, body):
    required_fields = {"objekt", "zarizeni", "priloha", "revize", "upozornit", "platnost"}
    optional_fields = {"oprava", "duvod_opravy", "ocekavana_verze", "ocekavana_revize_id", "idempotency_klic"}
    if not isinstance(body, dict):
        raise Problem(400, "Vyplňte zařízení, doklad i všechny termíny.")
    keys = set(body.keys())
    if not required_fields.issubset(keys) or not keys.issubset(required_fields | optional_fields):
        raise Problem(400, "Vyplňte zařízení, doklad i všechny termíny.")
    if not all(isinstance(body[k], str) for k in required_fields):
        raise Problem(400, "Vyplňte zařízení, doklad i všechny termíny.")
    for key in ("objekt", "zarizeni"):
        if not OBJEKT_ZARIZENI_RE.fullmatch(body[key]):
            raise Problem(400, "Označení může obsahovat velká písmena A–Z, číslice, pomlčku a podtržítko.")
    for key in ("revize", "upozornit", "platnost"):
        try:
            if date.fromisoformat(body[key]).isoformat() != body[key]:
                raise ValueError
        except ValueError:
            raise Problem(400, "Zadejte platná data.") from None
    identifier(body["priloha"])

    raw_oprava = body.get("oprava", False)
    if isinstance(raw_oprava, bool):
        je_oprava = raw_oprava
    elif isinstance(raw_oprava, str):
        je_oprava = raw_oprava.strip().lower() in {"1", "true", "ano", "on"}
    else:
        raise Problem(400, "Neplatný příznak řízené opravy.")

    duvod_opravy = str(body.get("duvod_opravy") or "").strip()
    clean_kod = oznaceni(kod)
    base_params = {k: body[k] for k in required_fields}

    if je_oprava:
        if len(duvod_opravy) < 3:
            raise Problem(400, "Řízená oprava revize ze stejného dne vyžaduje důvod opravy (min. 3 znaky).")
        raw_ver = body.get("ocekavana_verze")
        ocekavana_verze_str = ""
        if raw_ver not in (None, ""):
            if isinstance(raw_ver, bool):
                raise Problem(400, "Neplatná očekávaná verze.")
            try:
                ver_int = int(raw_ver)
                if ver_int < 1:
                    raise ValueError
            except (TypeError, ValueError):
                raise Problem(400, "Očekávaná verze musí být kladné celé číslo.") from None
            ocekavana_verze_str = str(ver_int)

        raw_rev_id = body.get("ocekavana_revize_id")
        ocekavana_revize_id_str = ""
        if raw_rev_id not in (None, ""):
            ocekavana_revize_id_str = identifier(str(raw_rev_id))

        idemp_klic = str(body.get("idempotency_klic") or "").strip()
        if len(idemp_klic) > 128:
            raise Problem(400, "Idempotency klíč je příliš dlouhý (max. 128 znaků).")

        result = query(
            data,
            """SELECT to_jsonb(polarita_test_spisy.oprav_revizi(
                :'kod',:'objekt',:'zarizeni',:'priloha'::uuid,
                :'revize'::date,:'upozornit'::date,:'platnost'::date,:'duvod_opravy',
                nullif(:'ocekavana_verze','')::integer,
                nullif(:'ocekavana_revize_id','')::uuid,
                :'idempotency_klic'
            ));""",
            kod=clean_kod,
            duvod_opravy=duvod_opravy,
            ocekavana_verze=ocekavana_verze_str,
            ocekavana_revize_id=ocekavana_revize_id_str,
            idempotency_klic=idemp_klic,
            **base_params,
        )
        if result == "objekt":
            raise Problem(400, "Chybí platné označení objektu nebo zařízení.")
        if result == "duvod":
            raise Problem(400, "Řízená oprava revize vyžaduje důvod opravy.")
        if result == "datum":
            raise Problem(400, "Zkontrolujte datum uskutečněné revize, připomenutí a konce platnosti.")
        if result == "doklad":
            raise Problem(409, "Vyberte technikem potvrzenou revizní zprávu z tohoto spisu s dokončeným OCR (druh_potvrzen = true).")
        if result == "rozsah":
            raise Problem(409, "Tato příloha (nebo totožný soubor SHA-256) je již přiřazena jinému zařízení/termínu — bez explicitního rozsahu více zařízení ji nelze znovu použít.")
        if result == "nenalezeno":
            raise Problem(404, "Pro daný objekt, zařízení a den neexistuje původní revize k opravě.")
        if result == "konflikt":
            aktualni = query(
                data,
                """SELECT to_jsonb(r) FROM polarita_test_spisy.kniha_objektu r
                   WHERE r.case_id=:'kod' AND r.objekt=:'objekt' AND r.zarizeni=:'zarizeni';""",
                kod=clean_kod,
                objekt=body["objekt"],
                zarizeni=body["zarizeni"],
            )
            info = ""
            if isinstance(aktualni, dict):
                info = f" Aktuální je verze {aktualni.get('verze')} (platnost do {aktualni.get('platnost')})."
            raise Problem(
                409,
                f"Konflikt verzí: revize byla mezitím změněna novější opravou.{info} Obnovte záznam a potvrďte opravu nad aktuální verzí.",
                details={"aktualni": aktualni} if isinstance(aktualni, dict) else None,
            )
        if result not in {"opraveno", "jiz-opraveno", "ulozeno"}:
            raise RuntimeError("Databáze nepotvrdila řízenou opravu.")
        return {"stav": result}

    result = query(
        data,
        """SELECT to_jsonb(polarita_test_spisy.zapis_revizi(:'kod',:'objekt',:'zarizeni',
            :'priloha'::uuid,:'revize'::date,:'upozornit'::date,:'platnost'::date));""",
        kod=clean_kod,
        **base_params,
    )
    if result == "objekt":
        raise Problem(400, "Chybí platné označení objektu nebo zařízení.")
    if result == "datum":
        raise Problem(400, "Zkontrolujte datum uskutečněné revize, připomenutí a konce platnosti.")
    if result == "doklad":
        raise Problem(409, "Vyberte technikem potvrzenou revizní zprávu z tohoto spisu s dokončeným OCR (neklasifikovaný doklad, legacy-auto, faktura ani stav ke kontrole nemůže založit termín revize).")
    if result == "rozsah":
        raise Problem(409, "Tato příloha (nebo totožný soubor SHA-256) je již přiřazena jinému zařízení/termínu. Pro každé zařízení použijte vlastní zprávu nebo explicitní rozsah více zařízení.")
    if result == "kolize":
        raise Problem(409, "Pro stejné zařízení a den je už zapsána jiná revize. Pro opravu téhož dne použijte řízenou opravu s verzováním (oprava + duvod_opravy).")
    if result != "ulozeno":
        raise RuntimeError("Databáze nepotvrdila zápis.")
    return {"stav": result}
