\set ON_ERROR_STOP on
BEGIN;
SET LOCAL ROLE pol_metadata_ddl;
SELECT pg_advisory_xact_lock(hashtextextended('polarita.kniha_objektu',0));

CREATE TABLE IF NOT EXISTS polarita_test_spisy.revize_objektu (
    spis uuid NOT NULL REFERENCES polarita_test_spisy.spis(pozadavek),
    objekt text NOT NULL CHECK (objekt ~ '^[A-Z0-9][A-Z0-9_-]{0,47}$'),
    zarizeni text NOT NULL CHECK (zarizeni ~ '^[A-Z0-9][A-Z0-9_-]{0,47}$'),
    revize date NOT NULL,
    upozornit date NOT NULL,
    platnost date NOT NULL,
    priloha uuid NOT NULL REFERENCES polarita_test_spisy.prijem_sanonu,
    zapsano timestamptz NOT NULL DEFAULT clock_timestamp(),
    revize_id uuid NOT NULL DEFAULT gen_random_uuid(),
    verze integer NOT NULL DEFAULT 1 CHECK (verze >= 1),
    je_aktualni_verze boolean NOT NULL DEFAULT true,
    nahrazuje_revizi_id uuid REFERENCES polarita_test_spisy.revize_objektu(revize_id),
    duvod_opravy text NOT NULL DEFAULT '',
    idempotency_klic text NOT NULL DEFAULT '',
    PRIMARY KEY (spis,objekt,zarizeni,revize,verze),
    UNIQUE (revize_id),
    CHECK (revize <= upozornit AND upozornit <= platnost)
);

-- Idempotentní migrace pro stávající instalace revize_objektu (přidání verzování bez ztráty historie).
ALTER TABLE polarita_test_spisy.revize_objektu
    ADD COLUMN IF NOT EXISTS revize_id uuid NOT NULL DEFAULT gen_random_uuid(),
    ADD COLUMN IF NOT EXISTS verze integer NOT NULL DEFAULT 1,
    ADD COLUMN IF NOT EXISTS je_aktualni_verze boolean NOT NULL DEFAULT true,
    ADD COLUMN IF NOT EXISTS duvod_opravy text NOT NULL DEFAULT '',
    ADD COLUMN IF NOT EXISTS idempotency_klic text NOT NULL DEFAULT '';

DO $mig$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint
        WHERE conrelid = 'polarita_test_spisy.revize_objektu'::regclass
          AND conname = 'revize_objektu_verze_check'
    ) THEN
        ALTER TABLE polarita_test_spisy.revize_objektu
            ADD CONSTRAINT revize_objektu_verze_check CHECK (verze >= 1);
    END IF;

    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint
        WHERE conrelid = 'polarita_test_spisy.revize_objektu'::regclass
          AND contype = 'u'
          AND pg_get_constraintdef(oid) = 'UNIQUE (revize_id)'
    ) THEN
        ALTER TABLE polarita_test_spisy.revize_objektu
            ADD CONSTRAINT revize_objektu_revize_id_key UNIQUE (revize_id);
    END IF;

    IF NOT EXISTS (
        SELECT 1 FROM information_schema.columns
        WHERE table_schema = 'polarita_test_spisy'
          AND table_name = 'revize_objektu'
          AND column_name = 'nahrazuje_revizi_id'
    ) THEN
        ALTER TABLE polarita_test_spisy.revize_objektu
            ADD COLUMN nahrazuje_revizi_id uuid REFERENCES polarita_test_spisy.revize_objektu(revize_id);
    END IF;

    IF EXISTS (
        SELECT 1 FROM pg_constraint
        WHERE conrelid = 'polarita_test_spisy.revize_objektu'::regclass
          AND conname = 'revize_objektu_pkey'
          AND pg_get_constraintdef(oid) NOT LIKE '%verze%'
    ) THEN
        ALTER TABLE polarita_test_spisy.revize_objektu DROP CONSTRAINT revize_objektu_pkey;
        ALTER TABLE polarita_test_spisy.revize_objektu
            ADD CONSTRAINT revize_objektu_pkey PRIMARY KEY (spis,objekt,zarizeni,revize,verze);
    END IF;
END $mig$;

CREATE UNIQUE INDEX IF NOT EXISTS revize_objektu_aktualni_uq
    ON polarita_test_spisy.revize_objektu (spis,objekt,zarizeni,revize)
    WHERE je_aktualni_verze;

CREATE UNIQUE INDEX IF NOT EXISTS revize_objektu_idemp_uq
    ON polarita_test_spisy.revize_objektu (spis,objekt,zarizeni,revize,idempotency_klic)
    WHERE idempotency_klic <> '';

-- R4: druh_dokumentu nesmí mít výchozí hodnotu 'revizni-zprava' — neklasifikovaný dokument má NULL,
-- historické nepotvrzené řádky se označí jako 'legacy-auto' s druh_potvrzen = false (bez výmazu dat).
ALTER TABLE polarita_test_spisy.prijem_sanonu
    ADD COLUMN IF NOT EXISTS druh_dokumentu text DEFAULT NULL
        CHECK (druh_dokumentu IN ('revizni-zprava','revize','faktura','objednavka','priloha','neovereno','jiny')),
    ADD COLUMN IF NOT EXISTS druh_potvrzen boolean NOT NULL DEFAULT false,
    ADD COLUMN IF NOT EXISTS druh_zdroj text NOT NULL DEFAULT 'neklasifikovano'
        CHECK (druh_zdroj IN ('neklasifikovano','legacy-auto','potvrzeno-technikem')),
    ADD COLUMN IF NOT EXISTS vice_zarizeni boolean NOT NULL DEFAULT false,
    ADD COLUMN IF NOT EXISTS rozsah_zarizeni text[] NOT NULL DEFAULT ARRAY[]::text[];
ALTER TABLE polarita_test_spisy.prijem_sanonu
    ALTER COLUMN druh_dokumentu DROP NOT NULL,
    ALTER COLUMN druh_dokumentu DROP DEFAULT;

UPDATE polarita_test_spisy.prijem_sanonu
   SET druh_zdroj = 'legacy-auto',
       druh_potvrzen = false
 WHERE druh_dokumentu IS NOT NULL
   AND druh_potvrzen = false
   AND druh_zdroj = 'neklasifikovano';

CREATE OR REPLACE VIEW polarita_test_spisy.kniha_objektu AS
SELECT DISTINCT ON (r.spis,r.objekt,r.zarizeni)
       k.case_id,r.objekt,r.zarizeni,r.revize,r.upozornit,
       r.platnost,r.priloha,p.dokument,r.zapsano,
       CASE WHEN (now() AT TIME ZONE 'Europe/Prague')::date > r.platnost THEN 'po-lhute'
            WHEN (now() AT TIME ZONE 'Europe/Prague')::date >= r.upozornit THEN 'blizi-se'
            ELSE 've-lhute' END AS stav,
       r.verze,
       r.je_aktualni_verze,
       r.revize_id,
       r.nahrazuje_revizi_id,
       r.duvod_opravy
FROM polarita_test_spisy.revize_objektu r
JOIN polarita_test_spisy.karty k ON k.pozadavek=r.spis
JOIN polarita_test_spisy.prijem_sanonu p ON p.priloha=r.priloha AND p.spis=r.spis
WHERE r.je_aktualni_verze
  AND p.stav = 'ocr-hotovo'
  AND p.druh_potvrzen
  AND p.druh_dokumentu IS NOT NULL
  AND lower(p.druh_dokumentu) IN ('revizni-zprava','revize')
ORDER BY r.spis,r.objekt,r.zarizeni,r.revize DESC,r.verze DESC;

CREATE OR REPLACE VIEW polarita_test_spisy.kniha_objektu_historie AS
SELECT k.case_id,r.revize_id,r.objekt,r.zarizeni,r.revize,r.verze,r.je_aktualni_verze,
       r.nahrazuje_revizi_id,r.duvod_opravy,r.upozornit,r.platnost,r.priloha,p.dokument,
       p.stav AS stav_prilohy,p.druh_dokumentu,r.zapsano,
       p.druh_potvrzen,p.druh_zdroj,r.idempotency_klic,
       EXISTS (
           SELECT 1 FROM polarita_test_spisy.kniha_objektu ko
           WHERE ko.revize_id = r.revize_id
       ) AS urcuje_aktivni_termin
FROM polarita_test_spisy.revize_objektu r
JOIN polarita_test_spisy.karty k ON k.pozadavek=r.spis
JOIN polarita_test_spisy.prijem_sanonu p ON p.priloha=r.priloha AND p.spis=r.spis
ORDER BY r.spis,r.objekt,r.zarizeni,r.revize DESC,r.verze DESC;

-- Sjednocená interní serializace (SHA otisky v lexikografickém pořadí -> spis -> slot) a kontrola dokladu/rozsahu.
CREATE OR REPLACE FUNCTION polarita_test_spisy._over_rozsah_a_zamkni_revizi(
    spis_id uuid,ozn_objekt text,ozn_zarizeni text,zprava uuid,provedena date
)
RETURNS text LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog,pg_temp AS $$
DECLARE
    v_priloha polarita_test_spisy.prijem_sanonu%ROWTYPE;
    sha_val text;
BEGIN
    -- Předběžné načtení otisků přílohy pro získání všech společných SHA zámků v pevném pořadí.
    SELECT p.* INTO v_priloha
    FROM polarita_test_spisy.prijem_sanonu p
    WHERE p.spis = spis_id AND p.priloha = zprava;
    IF NOT FOUND THEN
        RETURN 'doklad';
    END IF;

    -- 1. Zámky pro všechny SHA-256 otisky přílohy (originál i výstup OCR) v pevném vzestupném pořadí (bez deadlocku).
    FOR sha_val IN
        SELECT DISTINCT s
        FROM unnest(ARRAY[v_priloha.otisk, v_priloha.vystup_sha256]) AS s
        WHERE s IS NOT NULL AND s <> ''
        ORDER BY s
    LOOP
        PERFORM pg_advisory_xact_lock(hashtextextended('polarita.revize.sha|' || sha_val, 0));
    END LOOP;

    -- 2. Zámek spisu a 3. zámek konkrétního slotu (vždy až po SHA zámcích -> acyklická hierarchie).
    PERFORM pg_advisory_xact_lock(hashtextextended('polarita.revize.spis|' || spis_id::text, 0));
    PERFORM pg_advisory_xact_lock(hashtextextended(spis_id::text || '|' || ozn_objekt || '|' || ozn_zarizeni || '|' || provedena::text, 0));

    -- Čerstvá kontrola způsobilosti přílohy až po získání všech zámků.
    SELECT p.* INTO v_priloha
    FROM polarita_test_spisy.prijem_sanonu p
    WHERE p.spis = spis_id
      AND p.priloha = zprava
      AND p.dokument IS NOT NULL
      AND p.stav = 'ocr-hotovo'
      AND p.druh_potvrzen
      AND p.druh_dokumentu IS NOT NULL
      AND lower(p.druh_dokumentu) IN ('revizni-zprava','revize')
      AND lower(p.druh_dokumentu) NOT IN ('faktura','invoice','neovereno','neklasifikovano','pending_ocr','ke-kontrole');
    IF NOT FOUND THEN
        RETURN 'doklad';
    END IF;

    -- Sjednocená kontrola rozsahu pro zapis_revizi i oprav_revizi:
    -- (a) Týž doklad (priloha nebo shodný SHA-256 originálu/výstupu) NESMÍ projít v jiném spisu ani pro jiný den provedení!
    IF EXISTS (
        SELECT 1
        FROM polarita_test_spisy.revize_objektu r
        JOIN polarita_test_spisy.prijem_sanonu p2 ON p2.priloha = r.priloha
        WHERE (r.priloha = zprava
               OR p2.otisk = v_priloha.otisk
               OR (v_priloha.vystup_sha256 IS NOT NULL AND p2.vystup_sha256 = v_priloha.vystup_sha256))
          AND (r.spis <> spis_id OR r.revize <> provedena)
    ) THEN
        RETURN 'rozsah';
    END IF;

    -- (b) Kontrola zařízení: vice_zarizeni dovolí pouze vyjmenovaná zařízení téhož spisu a téhož dne; jinak 1 příloha = 1 (objekt, zarizeni).
    IF v_priloha.vice_zarizeni THEN
        IF cardinality(v_priloha.rozsah_zarizeni) < 1
           OR NOT (ozn_zarizeni = ANY(v_priloha.rozsah_zarizeni)
                   OR (ozn_objekt || '/' || ozn_zarizeni) = ANY(v_priloha.rozsah_zarizeni))
        THEN
            RETURN 'rozsah';
        END IF;
    ELSE
        IF EXISTS (
            SELECT 1
            FROM polarita_test_spisy.revize_objektu r
            JOIN polarita_test_spisy.prijem_sanonu p2 ON p2.priloha = r.priloha
            WHERE (r.priloha = zprava
                   OR p2.otisk = v_priloha.otisk
                   OR (v_priloha.vystup_sha256 IS NOT NULL AND p2.vystup_sha256 = v_priloha.vystup_sha256))
              AND (r.objekt, r.zarizeni) IS DISTINCT FROM (ozn_objekt, ozn_zarizeni)
        ) THEN
            RETURN 'rozsah';
        END IF;
    END IF;

    RETURN 'ok';
END $$;

CREATE OR REPLACE FUNCTION polarita_test_spisy.zapis_revizi(kod text,ozn_objekt text,ozn_zarizeni text,
    zprava uuid,provedena date,pripomenout date,do_dne date)
RETURNS text LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog,pg_temp AS $$
DECLARE
    spis_id uuid;
    kontrola text;
    ulozena polarita_test_spisy.revize_objektu%ROWTYPE;
    puvodni_platna boolean := false;
    nova_verze integer;
BEGIN
    IF ozn_objekt IS NULL OR ozn_zarizeni IS NULL
       OR ozn_objekt !~ '^[A-Z0-9][A-Z0-9_-]{0,47}$'
       OR ozn_zarizeni !~ '^[A-Z0-9][A-Z0-9_-]{0,47}$'
    THEN RETURN 'objekt'; END IF;

    IF provedena IS NULL OR pripomenout IS NULL OR do_dne IS NULL OR provedena > pripomenout
       OR pripomenout > do_dne OR provedena > (now() AT TIME ZONE 'Europe/Prague')::date
    THEN RETURN 'datum'; END IF;

    SELECT k.pozadavek INTO spis_id FROM polarita_test_spisy.karty k WHERE k.case_id = kod;
    IF NOT FOUND THEN RETURN 'doklad'; END IF;

    kontrola := polarita_test_spisy._over_rozsah_a_zamkni_revizi(spis_id, ozn_objekt, ozn_zarizeni, zprava, provedena);
    IF kontrola <> 'ok' THEN
        RETURN kontrola;
    END IF;

    SELECT * INTO ulozena FROM polarita_test_spisy.revize_objektu
    WHERE spis=spis_id AND objekt=ozn_objekt AND zarizeni=ozn_zarizeni
      AND revize=provedena AND je_aktualni_verze;

    IF NOT FOUND THEN
        SELECT coalesce(max(verze), 0) + 1 INTO nova_verze
        FROM polarita_test_spisy.revize_objektu
        WHERE spis=spis_id AND objekt=ozn_objekt AND zarizeni=ozn_zarizeni AND revize=provedena;

        INSERT INTO polarita_test_spisy.revize_objektu(
            spis,objekt,zarizeni,revize,upozornit,platnost,priloha,verze,je_aktualni_verze
        ) VALUES (
            spis_id,ozn_objekt,ozn_zarizeni,provedena,pripomenout,do_dne,zprava,nova_verze,true
        );
        RETURN 'ulozeno';
    END IF;

    IF (ulozena.priloha,ulozena.upozornit,ulozena.platnost) IS NOT DISTINCT FROM (zprava,pripomenout,do_dne) THEN
        RETURN 'ulozeno';
    END IF;

    -- Pokud byla původní příloha dodatečně přeznačena (např. na fakturu), nahradí ji nová verze bez ztráty historie.
    SELECT EXISTS (
        SELECT 1 FROM polarita_test_spisy.prijem_sanonu p
        WHERE p.priloha=ulozena.priloha
          AND p.spis=ulozena.spis
          AND p.dokument IS NOT NULL
          AND p.stav = 'ocr-hotovo'
          AND p.druh_potvrzen
          AND p.druh_dokumentu IS NOT NULL
          AND lower(p.druh_dokumentu) IN ('revizni-zprava','revize')
    ) INTO puvodni_platna;

    IF NOT puvodni_platna THEN
        UPDATE polarita_test_spisy.revize_objektu
        SET je_aktualni_verze = false
        WHERE revize_id = ulozena.revize_id;

        SELECT coalesce(max(verze), 0) + 1 INTO nova_verze
        FROM polarita_test_spisy.revize_objektu
        WHERE spis=spis_id AND objekt=ozn_objekt AND zarizeni=ozn_zarizeni AND revize=provedena;

        INSERT INTO polarita_test_spisy.revize_objektu(
            spis,objekt,zarizeni,revize,upozornit,platnost,priloha,
            verze,je_aktualni_verze,nahrazuje_revizi_id,duvod_opravy
        ) VALUES (
            spis_id,ozn_objekt,ozn_zarizeni,provedena,pripomenout,do_dne,zprava,
            nova_verze,true,ulozena.revize_id,'nahrazeni-neplatneho-dokladu'
        );
        RETURN 'ulozeno';
    END IF;

    RETURN 'kolize';
END $$;

CREATE OR REPLACE FUNCTION polarita_test_spisy.oprav_revizi(
    kod text,ozn_objekt text,ozn_zarizeni text,
    zprava uuid,provedena date,pripomenout date,do_dne date,duvod text,
    ocekavana_verze integer,ocekavana_revize_id uuid,idemp_klic text
)
RETURNS text LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog,pg_temp AS $$
DECLARE
    spis_id uuid;
    kontrola text;
    stara polarita_test_spisy.revize_objektu%ROWTYPE;
    nova_verze integer;
    clean_duvod text := trim(coalesce(duvod, ''));
    clean_klic text := trim(coalesce(idemp_klic, ''));
BEGIN
    IF ozn_objekt IS NULL OR ozn_zarizeni IS NULL
       OR ozn_objekt !~ '^[A-Z0-9][A-Z0-9_-]{0,47}$'
       OR ozn_zarizeni !~ '^[A-Z0-9][A-Z0-9_-]{0,47}$'
    THEN RETURN 'objekt'; END IF;

    IF length(clean_duvod) < 3 THEN
        RETURN 'duvod';
    END IF;

    IF provedena IS NULL OR pripomenout IS NULL OR do_dne IS NULL OR provedena > pripomenout
       OR pripomenout > do_dne OR provedena > (now() AT TIME ZONE 'Europe/Prague')::date
    THEN RETURN 'datum'; END IF;

    SELECT k.pozadavek INTO spis_id FROM polarita_test_spisy.karty k WHERE k.case_id = kod;
    IF NOT FOUND THEN RETURN 'doklad'; END IF;

    kontrola := polarita_test_spisy._over_rozsah_a_zamkni_revizi(spis_id, ozn_objekt, ozn_zarizeni, zprava, provedena);
    IF kontrola <> 'ok' THEN
        RETURN kontrola;
    END IF;

    SELECT * INTO stara FROM polarita_test_spisy.revize_objektu
    WHERE spis=spis_id AND objekt=ozn_objekt AND zarizeni=ozn_zarizeni
      AND revize=provedena AND je_aktualni_verze;

    IF NOT FOUND THEN
        RETURN 'nenalezeno';
    END IF;

    -- 1. Kontrola idempotency klíče proti aktuální i starší historii
    IF clean_klic <> '' THEN
        IF stara.idempotency_klic = clean_klic THEN
            IF (stara.priloha, stara.upozornit, stara.platnost) IS NOT DISTINCT FROM (zprava, pripomenout, do_dne) THEN
                RETURN 'jiz-opraveno';
            END IF;
            RETURN 'konflikt';
        END IF;
        IF EXISTS (
            SELECT 1 FROM polarita_test_spisy.revize_objektu r
            WHERE r.spis=spis_id AND r.objekt=ozn_objekt AND r.zarizeni=ozn_zarizeni
              AND r.revize=provedena AND r.idempotency_klic = clean_klic
        ) THEN
            RETURN 'konflikt';
        END IF;
    END IF;

    -- 2. Optimistická kontrola očekávané verze / revize_id proti souběžné či novější opravě
    IF ocekavana_verze IS NOT NULL AND stara.verze <> ocekavana_verze THEN
        IF stara.verze = ocekavana_verze + 1
           AND (stara.priloha, stara.upozornit, stara.platnost, stara.duvod_opravy)
               IS NOT DISTINCT FROM (zprava, pripomenout, do_dne, clean_duvod)
        THEN
            RETURN 'jiz-opraveno';
        END IF;
        RETURN 'konflikt';
    END IF;

    IF ocekavana_revize_id IS NOT NULL AND stara.revize_id <> ocekavana_revize_id THEN
        IF stara.nahrazuje_revizi_id = ocekavana_revize_id
           AND (stara.priloha, stara.upozornit, stara.platnost, stara.duvod_opravy)
               IS NOT DISTINCT FROM (zprava, pripomenout, do_dne, clean_duvod)
        THEN
            RETURN 'jiz-opraveno';
        END IF;
        RETURN 'konflikt';
    END IF;

    -- 3. Identická oprava vůči aktuální verzi -> idempotentní bez zakládání nové verze
    IF (stara.priloha, stara.upozornit, stara.platnost) IS NOT DISTINCT FROM (zprava, pripomenout, do_dne) THEN
        RETURN 'jiz-opraveno';
    END IF;

    -- 4. Ochrana před opožděným opakováním již překonané starší opravy bez očekávané verze
    IF ocekavana_verze IS NULL AND ocekavana_revize_id IS NULL THEN
        IF EXISTS (
            SELECT 1 FROM polarita_test_spisy.revize_objektu r
            WHERE r.spis=spis_id AND r.objekt=ozn_objekt AND r.zarizeni=ozn_zarizeni
              AND r.revize=provedena AND NOT r.je_aktualni_verze
              AND (r.priloha, r.upozornit, r.platnost) IS NOT DISTINCT FROM (zprava, pripomenout, do_dne)
        ) THEN
            RETURN 'konflikt';
        END IF;
    END IF;

    -- Původní verze zůstane navždy zachována v historii, pouze se označí jako neaktuální.
    UPDATE polarita_test_spisy.revize_objektu
    SET je_aktualni_verze = false
    WHERE revize_id = stara.revize_id;

    SELECT coalesce(max(verze), 0) + 1 INTO nova_verze
    FROM polarita_test_spisy.revize_objektu
    WHERE spis=spis_id AND objekt=ozn_objekt AND zarizeni=ozn_zarizeni AND revize=provedena;

    INSERT INTO polarita_test_spisy.revize_objektu(
        spis,objekt,zarizeni,revize,upozornit,platnost,priloha,
        verze,je_aktualni_verze,nahrazuje_revizi_id,duvod_opravy,idempotency_klic
    ) VALUES (
        spis_id,ozn_objekt,ozn_zarizeni,provedena,pripomenout,do_dne,zprava,
        nova_verze,true,stara.revize_id,clean_duvod,clean_klic
    );
    RETURN 'opraveno';
END $$;

CREATE OR REPLACE FUNCTION polarita_test_spisy.oprav_revizi(kod text,ozn_objekt text,ozn_zarizeni text,
    zprava uuid,provedena date,pripomenout date,do_dne date,duvod text)
RETURNS text LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog,pg_temp AS $$
BEGIN
    RETURN polarita_test_spisy.oprav_revizi(
        kod, ozn_objekt, ozn_zarizeni, zprava, provedena, pripomenout, do_dne, duvod, NULL, NULL, ''
    );
END $$;

REVOKE ALL ON FUNCTION polarita_test_spisy._over_rozsah_a_zamkni_revizi(uuid,text,text,uuid,date) FROM PUBLIC;
REVOKE ALL ON FUNCTION polarita_test_spisy.zapis_revizi(text,text,text,uuid,date,date,date) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION polarita_test_spisy.zapis_revizi(text,text,text,uuid,date,date,date) TO pol_metadata_api;
REVOKE ALL ON FUNCTION polarita_test_spisy.oprav_revizi(text,text,text,uuid,date,date,date,text) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION polarita_test_spisy.oprav_revizi(text,text,text,uuid,date,date,date,text) TO pol_metadata_api;
REVOKE ALL ON FUNCTION polarita_test_spisy.oprav_revizi(text,text,text,uuid,date,date,date,text,integer,uuid,text) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION polarita_test_spisy.oprav_revizi(text,text,text,uuid,date,date,date,text,integer,uuid,text) TO pol_metadata_api;
GRANT SELECT ON polarita_test_spisy.kniha_objektu TO pol_metadata_api,pol_metadata_read;
GRANT SELECT ON polarita_test_spisy.kniha_objektu_historie TO pol_metadata_api,pol_metadata_read;
COMMIT;
