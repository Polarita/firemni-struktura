\set ON_ERROR_STOP on
BEGIN;
SELECT pg_advisory_xact_lock(hashtextextended('polarita.hierarchie_spisu_m01', 0));
SET LOCAL ROLE pol_metadata_ddl;

-- 1. Entita Klient (firma / SVJ / OSVČ / FO / obec)
CREATE TABLE IF NOT EXISTS polarita_test_spisy.klient (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    typ text NOT NULL CHECK (typ IN ('svj','firma','osvc','fo','obec')),
    nazev text NOT NULL CHECK (length(trim(nazev)) BETWEEN 2 AND 200),
    ico text CHECK (ico IS NULL OR ico ~ '^[0-9]{8}$'),
    dic text CHECK (dic IS NULL OR dic ~ '^[A-Z]{2}[0-9]{8,10}$'),
    sidlo text NOT NULL DEFAULT '' CHECK (length(sidlo) <= 300),
    kontakt_jmeno text NOT NULL DEFAULT '' CHECK (length(kontakt_jmeno) <= 160),
    kontakt_email text NOT NULL DEFAULT '' CHECK (length(kontakt_email) <= 160),
    kontakt_telefon text NOT NULL DEFAULT '' CHECK (length(kontakt_telefon) <= 40),
    branch_id integer NOT NULL DEFAULT 101 REFERENCES polarita_test_spisy.pobocka(branch_id),
    poznamka text NOT NULL DEFAULT '' CHECK (length(poznamka) <= 1000),
    vytvoreno timestamptz NOT NULL DEFAULT now()
);
CREATE UNIQUE INDEX IF NOT EXISTS klient_ico_uq
    ON polarita_test_spisy.klient (ico) WHERE ico IS NOT NULL;
CREATE INDEX IF NOT EXISTS klient_branch_nazev_idx
    ON polarita_test_spisy.klient (branch_id, lower(nazev));

-- 2. Entita Objekt (budova / adresa / GPS) pod Klientem
CREATE TABLE IF NOT EXISTS polarita_test_spisy.objekt (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    klient_id uuid NOT NULL REFERENCES polarita_test_spisy.klient(id) ON DELETE RESTRICT,
    kod text NOT NULL CHECK (kod ~ '^[A-Z0-9][A-Z0-9_-]{0,47}$'),
    nazev text NOT NULL CHECK (length(trim(nazev)) BETWEEN 2 AND 200),
    ulice text NOT NULL DEFAULT '' CHECK (length(ulice) <= 200),
    mesto text NOT NULL DEFAULT '' CHECK (length(mesto) <= 120),
    psc text NOT NULL DEFAULT '' CHECK (psc = '' OR psc ~ '^[0-9]{3} ?[0-9]{2}$'),
    gps_lat double precision CHECK (gps_lat IS NULL OR gps_lat BETWEEN -90 AND 90),
    gps_lon double precision CHECK (gps_lon IS NULL OR gps_lon BETWEEN -180 AND 180),
    poznamka text NOT NULL DEFAULT '' CHECK (length(poznamka) <= 1000),
    vytvoreno timestamptz NOT NULL DEFAULT now(),
    UNIQUE (klient_id, kod)
);
CREATE INDEX IF NOT EXISTS objekt_klient_idx ON polarita_test_spisy.objekt (klient_id);
CREATE INDEX IF NOT EXISTS objekt_mesto_idx ON polarita_test_spisy.objekt (lower(mesto));

-- 3. Entita Zařízení pod Objektem
CREATE TABLE IF NOT EXISTS polarita_test_spisy.zarizeni (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    objekt_id uuid NOT NULL REFERENCES polarita_test_spisy.objekt(id) ON DELETE RESTRICT,
    kod text NOT NULL CHECK (kod ~ '^[A-Z0-9][A-Z0-9_-]{0,47}$'),
    nazev text NOT NULL CHECK (length(trim(nazev)) BETWEEN 2 AND 200),
    kategorie text NOT NULL DEFAULT 'instalace'
        CHECK (kategorie IN ('instalace','rozvadec','hromosvod','spotrebice','ev','fve','jine')),
    vyrobni_cislo text NOT NULL DEFAULT '' CHECK (length(vyrobni_cislo) <= 80),
    interval_revize_mesice integer CHECK (interval_revize_mesice IS NULL OR interval_revize_mesice BETWEEN 1 AND 120),
    dalsi_revize date,
    vytvoreno timestamptz NOT NULL DEFAULT now(),
    UNIQUE (objekt_id, kod)
);
CREATE INDEX IF NOT EXISTS zarizeni_objekt_idx ON polarita_test_spisy.zarizeni (objekt_id);
CREATE INDEX IF NOT EXISTS zarizeni_dalsi_revize_idx ON polarita_test_spisy.zarizeni (dalsi_revize) WHERE dalsi_revize IS NOT NULL;

-- 4. Vazba Spisu na hierarchii Klient -> Objekt -> Zařízení + operativní filtry
CREATE TABLE IF NOT EXISTS polarita_test_spisy.spis_vazba (
    spis uuid PRIMARY KEY REFERENCES polarita_test_spisy.spis(pozadavek) ON DELETE CASCADE,
    klient_id uuid REFERENCES polarita_test_spisy.klient(id) ON DELETE RESTRICT,
    objekt_id uuid REFERENCES polarita_test_spisy.objekt(id) ON DELETE RESTRICT,
    zarizeni_id uuid REFERENCES polarita_test_spisy.zarizeni(id) ON DELETE RESTRICT,
    predmet text NOT NULL DEFAULT '' CHECK (length(predmet) <= 240),
    typ_zakazky text NOT NULL DEFAULT 'revize'
        CHECK (typ_zakazky IN ('revize','servis','montaz','rozvadec','projekce','havarie','skoleni','jine')),
    stav text NOT NULL DEFAULT 'novy'
        CHECK (stav IN ('novy','v_reseni','ceka_klient','ceka_decisions','dokonceny','archivovany')),
    odpovedna_osoba text NOT NULL DEFAULT '3405' CHECK (length(trim(odpovedna_osoba)) BETWEEN 1 AND 80),
    termin_revize date,
    upraveno timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS spis_vazba_klient_idx ON polarita_test_spisy.spis_vazba (klient_id);
CREATE INDEX IF NOT EXISTS spis_vazba_objekt_idx ON polarita_test_spisy.spis_vazba (objekt_id);
CREATE INDEX IF NOT EXISTS spis_vazba_filtry_idx
    ON polarita_test_spisy.spis_vazba (stav, typ_zakazky, odpovedna_osoba, termin_revize);

-- 5. Jednotná tabulka událostí 360° Streamu (Stalwart, Asterisk, Vikunja, Paperless, Lhůtník, Decisions)
CREATE TABLE IF NOT EXISTS polarita_test_spisy.stream_udalost (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    spis uuid NOT NULL REFERENCES polarita_test_spisy.spis(pozadavek) ON DELETE CASCADE,
    cas timestamptz NOT NULL DEFAULT clock_timestamp(),
    zdroj text NOT NULL CHECK (zdroj IN ('email','hovor','ukol','dokument','lhutnik','decisions','poznamka','spis')),
    titulek text NOT NULL CHECK (length(trim(titulek)) BETWEEN 1 AND 240),
    popis text NOT NULL DEFAULT '' CHECK (length(popis) <= 4000),
    autor text NOT NULL DEFAULT '' CHECK (length(autor) <= 120),
    odkaz_url text NOT NULL DEFAULT '' CHECK (length(odkaz_url) <= 500),
    externi_id text NOT NULL DEFAULT '' CHECK (length(externi_id) <= 160),
    meta jsonb NOT NULL DEFAULT '{}'::jsonb
);
CREATE INDEX IF NOT EXISTS stream_udalost_spis_cas_idx
    ON polarita_test_spisy.stream_udalost (spis, cas DESC);
CREATE INDEX IF NOT EXISTS stream_udalost_zdroj_idx
    ON polarita_test_spisy.stream_udalost (spis, zdroj);
CREATE UNIQUE INDEX IF NOT EXISTS stream_udalost_ext_uq
    ON polarita_test_spisy.stream_udalost (spis, zdroj, externi_id) WHERE externi_id <> '';

-- 6. Sjednocený přehled spisů s hierarchií, lhůtou revize a počtem událostí ve Streamu
CREATE OR REPLACE VIEW polarita_test_spisy.prehled_spisu AS
WITH nejblizsi_kniha AS (
    SELECT case_id, min(platnost) AS kniha_platnost
    FROM polarita_test_spisy.kniha_objektu
    GROUP BY case_id
),
pocty_streamu AS (
    SELECT spis, count(*)::integer AS pocet_stream
    FROM polarita_test_spisy.stream_udalost
    GROUP BY spis
)
SELECT
    k.pozadavek,
    k.case_id,
    k.alias,
    k.branch_id,
    k.zalozeno,
    coalesce(v.stav, 'novy') AS stav,
    coalesce(v.typ_zakazky, 'revize') AS typ_zakazky,
    coalesce(v.odpovedna_osoba, '3405') AS odpovedna_osoba,
    coalesce(v.predmet, '') AS predmet,
    v.klient_id,
    kl.typ AS klient_typ,
    kl.nazev AS klient_nazev,
    kl.ico AS klient_ico,
    v.objekt_id,
    o.kod AS objekt_kod,
    o.nazev AS objekt_nazev,
    o.ulice AS objekt_ulice,
    o.mesto AS objekt_mesto,
    o.gps_lat AS objekt_gps_lat,
    o.gps_lon AS objekt_gps_lon,
    v.zarizeni_id,
    z.kod AS zarizeni_kod,
    z.nazev AS zarizeni_nazev,
    z.kategorie AS zarizeni_kategorie,
    coalesce(v.termin_revize, nk.kniha_platnost, z.dalsi_revize) AS nejblizsi_revize,
    CASE
        WHEN coalesce(v.termin_revize, nk.kniha_platnost, z.dalsi_revize) IS NULL THEN false
        WHEN coalesce(v.termin_revize, nk.kniha_platnost, z.dalsi_revize)
             <= ((now() AT TIME ZONE 'Europe/Prague')::date + 30) THEN true
        ELSE false
    END AS blizi_se_revize,
    CASE
        WHEN coalesce(v.termin_revize, nk.kniha_platnost, z.dalsi_revize) IS NULL THEN 'bez-terminu'
        WHEN coalesce(v.termin_revize, nk.kniha_platnost, z.dalsi_revize)
             < (now() AT TIME ZONE 'Europe/Prague')::date THEN 'po-lhute'
        WHEN coalesce(v.termin_revize, nk.kniha_platnost, z.dalsi_revize)
             <= ((now() AT TIME ZONE 'Europe/Prague')::date + 30) THEN 'blizi-se'
        ELSE 've-lhute'
    END AS stav_revize,
    coalesce(ps.pocet_stream, 0) + 1 AS pocet_udalosti_stream
FROM polarita_test_spisy.karty k
LEFT JOIN polarita_test_spisy.spis_vazba v ON v.spis = k.pozadavek
LEFT JOIN polarita_test_spisy.klient kl ON kl.id = v.klient_id
LEFT JOIN polarita_test_spisy.objekt o ON o.id = v.objekt_id
LEFT JOIN polarita_test_spisy.zarizeni z ON z.id = v.zarizeni_id
LEFT JOIN nejblizsi_kniha nk ON nk.case_id = k.case_id
LEFT JOIN pocty_streamu ps ON ps.spis = k.pozadavek;

-- 7. Sjednocený 360° Stream spisu (zpětně kompatibilní s casova_osa + sjednocuje všech 6 zdrojů)
CREATE OR REPLACE VIEW polarita_test_spisy.stream_360 AS
WITH udalosti(spis, cas, klic, zdroj, titulek, popis, autor, odkaz_url, dokument, meta) AS (
    SELECT
        s.pozadavek,
        s.zalozeno,
        '1.spis',
        'spis',
        'Založen spis pro pobočku CZ-' || s.branch_id,
        'Spis vytvořen v pobočce CZ-' || s.branch_id,
        'system',
        '/spisy?spis=' || k.case_id,
        NULL::bigint,
        jsonb_build_object('branch_id', s.branch_id)
    FROM polarita_test_spisy.spis s
    JOIN polarita_test_spisy.karty k ON k.pozadavek = s.pozadavek

    UNION ALL
    SELECT
        p.spis,
        p.prijato,
        '2.' || p.priloha::text,
        'dokument',
        'Převzato PDF do karantény (' || p.bajtu || ' B)',
        'Příloha ' || p.priloha::text || ' přijata ke zpracování',
        'paperless',
        CASE WHEN p.dokument IS NOT NULL THEN '/archiv/documents/' || p.dokument || '/details' ELSE '' END,
        p.dokument,
        jsonb_build_object('priloha', p.priloha, 'bajtu', p.bajtu, 'stav', p.stav)
    FROM polarita_test_spisy.prijem_sanonu p

    UNION ALL
    SELECT
        p.spis,
        p.uzavreno,
        '3.' || p.priloha::text,
        'dokument',
        CASE p.stav
            WHEN 'odmitnuto' THEN 'Karanténa odmítla přílohu'
            WHEN 'ocr-hotovo' THEN 'Dokument archivován v Paperless-ngx (OCR hotovo)'
            WHEN 'ke-kontrole' THEN 'Dokument archivován v Paperless-ngx (ke kontrole)'
        END,
        'Archivní stav: ' || p.stav,
        'paperless',
        CASE WHEN p.dokument IS NOT NULL THEN '/archiv/documents/' || p.dokument || '/details' ELSE '' END,
        p.dokument,
        jsonb_build_object('priloha', p.priloha, 'stav', p.stav)
    FROM polarita_test_spisy.prijem_sanonu p
    WHERE p.uzavreno IS NOT NULL

    UNION ALL
    SELECT
        r.spis,
        r.zapsano,
        '4.' || r.objekt || '.' || r.zarizeni || '.' || to_char(r.revize, 'YYYY-MM-DD'),
        'lhutnik',
        'Revize ' || r.objekt || ' / ' || r.zarizeni || ' · platnost do ' || to_char(r.platnost, 'DD.MM.YYYY'),
        'Provedena ' || to_char(r.revize, 'DD.MM.YYYY') || ', připomínka od ' || to_char(r.upozornit, 'DD.MM.YYYY'),
        'lhutnik',
        '/lhutnik/',
        p.dokument,
        jsonb_build_object('objekt', r.objekt, 'zarizeni', r.zarizeni, 'revize', r.revize, 'platnost', r.platnost)
    FROM polarita_test_spisy.revize_objektu r
    JOIN polarita_test_spisy.prijem_sanonu p ON (p.spis, p.priloha) = (r.spis, r.priloha)

    UNION ALL
    SELECT
        su.spis,
        su.cas,
        '5.' || su.id::text,
        su.zdroj,
        su.titulek,
        su.popis,
        su.autor,
        su.odkaz_url,
        NULL::bigint,
        su.meta
    FROM polarita_test_spisy.stream_udalost su
)
SELECT
    k.case_id,
    u.cas,
    u.zdroj,
    u.titulek,
    u.popis,
    u.autor,
    u.odkaz_url,
    u.dokument,
    u.meta,
    (to_char(u.cas AT TIME ZONE 'UTC', 'YYYYMMDDHH24MISSUS') || '.' || u.klic) COLLATE "C" AS pozice
FROM udalosti u
JOIN polarita_test_spisy.karty k ON k.pozadavek = u.spis;

-- 8. Řízené SECURITY DEFINER funkce pro pol_metadata_api (žádný přímý DDL/DELETE pro API účet)
CREATE OR REPLACE FUNCTION polarita_test_spisy.zaloz_klienta(
    p_typ text, p_nazev text, p_ico text, p_dic text, p_sidlo text,
    p_kontakt_jmeno text, p_kontakt_email text, p_kontakt_telefon text,
    p_branch_id integer, p_poznamka text
) RETURNS jsonb LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
DECLARE
    v_row polarita_test_spisy.klient%ROWTYPE;
    v_ico text := nullif(trim(coalesce(p_ico, '')), '');
    v_dic text := nullif(upper(trim(coalesce(p_dic, ''))), '');
BEGIN
    IF v_ico IS NOT NULL THEN
        SELECT * INTO v_row FROM polarita_test_spisy.klient WHERE ico = v_ico;
        IF FOUND THEN
            RETURN to_jsonb(v_row);
        END IF;
    END IF;
    INSERT INTO polarita_test_spisy.klient(
        typ, nazev, ico, dic, sidlo, kontakt_jmeno, kontakt_email, kontakt_telefon, branch_id, poznamka
    ) VALUES (
        p_typ, trim(p_nazev), v_ico, v_dic, coalesce(p_sidlo, ''),
        coalesce(p_kontakt_jmeno, ''), coalesce(p_kontakt_email, ''), coalesce(p_kontakt_telefon, ''),
        coalesce(p_branch_id, 101), coalesce(p_poznamka, '')
    ) RETURNING * INTO STRICT v_row;
    RETURN to_jsonb(v_row);
END $$;

CREATE OR REPLACE FUNCTION polarita_test_spisy.zaloz_objekt(
    p_klient_id uuid, p_kod text, p_nazev text, p_ulice text, p_mesto text,
    p_psc text, p_gps_lat double precision, p_gps_lon double precision, p_poznamka text
) RETURNS jsonb LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
DECLARE
    v_row polarita_test_spisy.objekt%ROWTYPE;
BEGIN
    INSERT INTO polarita_test_spisy.objekt(
        klient_id, kod, nazev, ulice, mesto, psc, gps_lat, gps_lon, poznamka
    ) VALUES (
        p_klient_id, upper(trim(p_kod)), trim(p_nazev), coalesce(p_ulice, ''), coalesce(p_mesto, ''),
        coalesce(p_psc, ''), p_gps_lat, p_gps_lon, coalesce(p_poznamka, '')
    )
    ON CONFLICT (klient_id, kod) DO UPDATE SET
        nazev = EXCLUDED.nazev,
        ulice = EXCLUDED.ulice,
        mesto = EXCLUDED.mesto,
        psc = EXCLUDED.psc,
        gps_lat = EXCLUDED.gps_lat,
        gps_lon = EXCLUDED.gps_lon,
        poznamka = EXCLUDED.poznamka
    RETURNING * INTO STRICT v_row;
    RETURN to_jsonb(v_row);
END $$;

CREATE OR REPLACE FUNCTION polarita_test_spisy.zaloz_zarizeni(
    p_objekt_id uuid, p_kod text, p_nazev text, p_kategorie text,
    p_vyrobni_cislo text, p_interval integer, p_dalsi_revize date
) RETURNS jsonb LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
DECLARE
    v_row polarita_test_spisy.zarizeni%ROWTYPE;
BEGIN
    INSERT INTO polarita_test_spisy.zarizeni(
        objekt_id, kod, nazev, kategorie, vyrobni_cislo, interval_revize_mesice, dalsi_revize
    ) VALUES (
        p_objekt_id, upper(trim(p_kod)), trim(p_nazev), coalesce(p_kategorie, 'instalace'),
        coalesce(p_vyrobni_cislo, ''), p_interval, p_dalsi_revize
    )
    ON CONFLICT (objekt_id, kod) DO UPDATE SET
        nazev = EXCLUDED.nazev,
        kategorie = EXCLUDED.kategorie,
        vyrobni_cislo = EXCLUDED.vyrobni_cislo,
        interval_revize_mesice = EXCLUDED.interval_revize_mesice,
        dalsi_revize = EXCLUDED.dalsi_revize
    RETURNING * INTO STRICT v_row;
    RETURN to_jsonb(v_row);
END $$;

CREATE OR REPLACE FUNCTION polarita_test_spisy.uloz_vazbu_spisu(
    p_case_id text, p_klient_id uuid, p_objekt_id uuid, p_zarizeni_id uuid,
    p_predmet text, p_typ_zakazky text, p_stav text, p_odpovedna_osoba text, p_termin_revize date
) RETURNS jsonb LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
DECLARE
    v_spis uuid;
    v_obj_klient uuid;
    v_zar_objekt uuid;
    v_res jsonb;
BEGIN
    SELECT pozadavek INTO v_spis FROM polarita_test_spisy.karty WHERE case_id = p_case_id;
    IF NOT FOUND THEN
        RETURN jsonb_build_object('chyba', 'spis_nenalezen');
    END IF;
    IF p_zarizeni_id IS NOT NULL THEN
        SELECT objekt_id INTO v_zar_objekt FROM polarita_test_spisy.zarizeni WHERE id = p_zarizeni_id;
        IF NOT FOUND THEN RETURN jsonb_build_object('chyba', 'zarizeni_nenalezeno'); END IF;
        IF p_objekt_id IS NOT NULL AND p_objekt_id <> v_zar_objekt THEN
            RETURN jsonb_build_object('chyba', 'neshoda_objekt_zarizeni');
        END IF;
        p_objekt_id := v_zar_objekt;
    END IF;
    IF p_objekt_id IS NOT NULL THEN
        SELECT klient_id INTO v_obj_klient FROM polarita_test_spisy.objekt WHERE id = p_objekt_id;
        IF NOT FOUND THEN RETURN jsonb_build_object('chyba', 'objekt_nenalezen'); END IF;
        IF p_klient_id IS NOT NULL AND p_klient_id <> v_obj_klient THEN
            RETURN jsonb_build_object('chyba', 'neshoda_klient_objekt');
        END IF;
        p_klient_id := v_obj_klient;
    END IF;
    INSERT INTO polarita_test_spisy.spis_vazba(
        spis, klient_id, objekt_id, zarizeni_id, predmet, typ_zakazky, stav, odpovedna_osoba, termin_revize, upraveno
    ) VALUES (
        v_spis, p_klient_id, p_objekt_id, p_zarizeni_id, coalesce(p_predmet, ''),
        coalesce(p_typ_zakazky, 'revize'), coalesce(p_stav, 'novy'),
        coalesce(nullif(trim(p_odpovedna_osoba), ''), '3405'), p_termin_revize, now()
    )
    ON CONFLICT (spis) DO UPDATE SET
        klient_id = EXCLUDED.klient_id,
        objekt_id = EXCLUDED.objekt_id,
        zarizeni_id = EXCLUDED.zarizeni_id,
        predmet = EXCLUDED.predmet,
        typ_zakazky = EXCLUDED.typ_zakazky,
        stav = EXCLUDED.stav,
        odpovedna_osoba = EXCLUDED.odpovedna_osoba,
        termin_revize = EXCLUDED.termin_revize,
        upraveno = now();
    SELECT to_jsonb(p) INTO v_res FROM polarita_test_spisy.prehled_spisu p WHERE p.case_id = p_case_id;
    RETURN v_res;
END $$;

CREATE OR REPLACE FUNCTION polarita_test_spisy.pridej_stream_udalost(
    p_case_id text, p_zdroj text, p_titulek text, p_popis text,
    p_autor text, p_odkaz_url text, p_externi_id text, p_meta jsonb, p_cas timestamptz
) RETURNS jsonb LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
DECLARE
    v_spis uuid;
    v_row polarita_test_spisy.stream_udalost%ROWTYPE;
    v_ext text := trim(coalesce(p_externi_id, ''));
BEGIN
    SELECT pozadavek INTO v_spis FROM polarita_test_spisy.karty WHERE case_id = p_case_id;
    IF NOT FOUND THEN
        RETURN jsonb_build_object('chyba', 'spis_nenalezen');
    END IF;
    IF v_ext <> '' THEN
        SELECT * INTO v_row FROM polarita_test_spisy.stream_udalost
        WHERE spis = v_spis AND zdroj = p_zdroj AND externi_id = v_ext;
        IF FOUND THEN
            RETURN to_jsonb(v_row);
        END IF;
    END IF;
    INSERT INTO polarita_test_spisy.stream_udalost(
        spis, cas, zdroj, titulek, popis, autor, odkaz_url, externi_id, meta
    ) VALUES (
        v_spis, coalesce(p_cas, clock_timestamp()), p_zdroj, trim(p_titulek),
        coalesce(p_popis, ''), coalesce(p_autor, ''), coalesce(p_odkaz_url, ''),
        v_ext, coalesce(p_meta, '{}'::jsonb)
    ) RETURNING * INTO STRICT v_row;
    RETURN to_jsonb(v_row);
END $$;

-- Oprávnění rolí
REVOKE ALL ON polarita_test_spisy.klient, polarita_test_spisy.objekt,
    polarita_test_spisy.zarizeni, polarita_test_spisy.spis_vazba,
    polarita_test_spisy.stream_udalost FROM PUBLIC;
GRANT SELECT ON polarita_test_spisy.klient, polarita_test_spisy.objekt,
    polarita_test_spisy.zarizeni, polarita_test_spisy.spis_vazba,
    polarita_test_spisy.stream_udalost, polarita_test_spisy.prehled_spisu,
    polarita_test_spisy.stream_360 TO pol_metadata_read, pol_metadata_api;

REVOKE ALL ON FUNCTION polarita_test_spisy.zaloz_klienta(text,text,text,text,text,text,text,text,integer,text) FROM PUBLIC;
REVOKE ALL ON FUNCTION polarita_test_spisy.zaloz_objekt(uuid,text,text,text,text,text,double precision,double precision,text) FROM PUBLIC;
REVOKE ALL ON FUNCTION polarita_test_spisy.zaloz_zarizeni(uuid,text,text,text,text,integer,date) FROM PUBLIC;
REVOKE ALL ON FUNCTION polarita_test_spisy.uloz_vazbu_spisu(text,uuid,uuid,uuid,text,text,text,text,date) FROM PUBLIC;
REVOKE ALL ON FUNCTION polarita_test_spisy.pridej_stream_udalost(text,text,text,text,text,text,text,jsonb,timestamptz) FROM PUBLIC;

GRANT EXECUTE ON FUNCTION polarita_test_spisy.zaloz_klienta(text,text,text,text,text,text,text,text,integer,text) TO pol_metadata_api;
GRANT EXECUTE ON FUNCTION polarita_test_spisy.zaloz_objekt(uuid,text,text,text,text,text,double precision,double precision,text) TO pol_metadata_api;
GRANT EXECUTE ON FUNCTION polarita_test_spisy.zaloz_zarizeni(uuid,text,text,text,text,integer,date) TO pol_metadata_api;
GRANT EXECUTE ON FUNCTION polarita_test_spisy.uloz_vazbu_spisu(text,uuid,uuid,uuid,text,text,text,text,date) TO pol_metadata_api;
GRANT EXECUTE ON FUNCTION polarita_test_spisy.pridej_stream_udalost(text,text,text,text,text,text,text,jsonb,timestamptz) TO pol_metadata_api;
COMMIT;
