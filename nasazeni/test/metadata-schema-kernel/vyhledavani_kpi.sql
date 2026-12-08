\set ON_ERROR_STOP on
BEGIN;
SELECT pg_advisory_xact_lock(hashtextextended('polarita.vyhledavani_kpi_m02', 0));

-- 1. Nativní PostgreSQL 18 fulltext + trigram + bezdiakritická normalizace (0 MB extra RAM oproti 295 MB pg_search v 448MiB kontejneru)
CREATE EXTENSION IF NOT EXISTS unaccent WITH SCHEMA public;
CREATE EXTENSION IF NOT EXISTS pg_trgm WITH SCHEMA public;

-- Čtecí přístup pro obnov_vyhledavani() napříč doménovými pohledy v db_erp_lhutnik
GRANT USAGE ON SCHEMA polarita_registr_test, polarita_test_lhutnik, vault_search TO pol_metadata_ddl;
GRANT SELECT ON polarita_registr_test.prehled_dokladu TO pol_metadata_ddl;
GRANT SELECT ON polarita_test_lhutnik.plan TO pol_metadata_ddl;
GRANT SELECT ON vault_search.stranky TO pol_metadata_ddl;

SET LOCAL ROLE pol_metadata_ddl;

CREATE OR REPLACE FUNCTION polarita_test_spisy.bez_diakritiky(vstup text)
RETURNS text LANGUAGE sql IMMUTABLE STRICT PARALLEL SAFE AS $$
    SELECT lower(public.unaccent('public.unaccent', vstup));
$$;

-- 2. Aktivní měsíční paušály MRR (Elektro Správa) pro obchodní KPI
CREATE TABLE IF NOT EXISTS polarita_test_spisy.pausal_mrr (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    klient_id uuid NOT NULL REFERENCES polarita_test_spisy.klient(id) ON DELETE RESTRICT,
    objekt_id uuid REFERENCES polarita_test_spisy.objekt(id) ON DELETE RESTRICT,
    kod_smlouvy text NOT NULL CHECK (kod_smlouvy ~ '^[A-Z0-9][A-Z0-9_-]{1,47}$'),
    nazev text NOT NULL CHECK (length(trim(nazev)) BETWEEN 2 AND 200),
    mesicni_castka_czk integer NOT NULL CHECK (mesicni_castka_czk > 0 AND mesicni_castka_czk <= 10000000),
    aktivni boolean NOT NULL DEFAULT true,
    od_data date NOT NULL DEFAULT (now() AT TIME ZONE 'Europe/Prague')::date,
    do_data date,
    vytvoreno timestamptz NOT NULL DEFAULT now(),
    UNIQUE (kod_smlouvy)
);
CREATE INDEX IF NOT EXISTS pausal_mrr_aktivni_idx ON polarita_test_spisy.pausal_mrr (aktivni, klient_id);

-- 3. Operativní evidence faktur (splatnost a úhrady pro KPI a M-09 chytré upomínky; statutární účetnictví nese ORG-UOL)
CREATE TABLE IF NOT EXISTS polarita_test_spisy.obchodni_faktura (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    cislo text NOT NULL CHECK (cislo ~ '^[A-Z0-9][A-Z0-9_-]{2,47}$'),
    spis uuid REFERENCES polarita_test_spisy.spis(pozadavek) ON DELETE SET NULL,
    klient_id uuid REFERENCES polarita_test_spisy.klient(id) ON DELETE RESTRICT,
    popis text NOT NULL DEFAULT '' CHECK (length(popis) <= 240),
    castka_czk integer NOT NULL CHECK (castka_czk >= 0 AND castka_czk <= 100000000),
    datum_vystaveni date NOT NULL DEFAULT (now() AT TIME ZONE 'Europe/Prague')::date,
    datum_splatnosti date NOT NULL,
    uhrazeno boolean NOT NULL DEFAULT false,
    uhrazeno_dne date,
    vytvoreno timestamptz NOT NULL DEFAULT now(),
    UNIQUE (cislo)
);
CREATE INDEX IF NOT EXISTS obchodni_faktura_splatnost_idx
    ON polarita_test_spisy.obchodni_faktura (uhrazeno, datum_splatnosti);

-- 4. Živý pohled obchodních KPI pro Kokpit a roli 3601 (Read-Only)
CREATE OR REPLACE VIEW polarita_test_spisy.obchodni_kpi AS
SELECT
    coalesce((SELECT sum(mesicni_castka_czk)::bigint FROM polarita_test_spisy.pausal_mrr WHERE aktivni = true), 0)::bigint AS aktivni_mrr_czk,
    (SELECT count(*)::int FROM polarita_test_spisy.pausal_mrr WHERE aktivni = true) AS aktivni_mrr_pocet,
    (SELECT count(*)::int FROM polarita_test_spisy.obchodni_faktura
      WHERE uhrazeno = false AND datum_splatnosti < (now() AT TIME ZONE 'Europe/Prague')::date) AS po_splatnosti_pocet,
    coalesce((SELECT sum(castka_czk)::bigint FROM polarita_test_spisy.obchodni_faktura
      WHERE uhrazeno = false AND datum_splatnosti < (now() AT TIME ZONE 'Europe/Prague')::date), 0)::bigint AS po_splatnosti_czk,
    (SELECT count(*)::int FROM polarita_test_spisy.prehled_spisu WHERE blizi_se_revize = true) AS revize_do_30_dnu,
    (SELECT count(*)::int FROM polarita_test_spisy.prehled_spisu WHERE stav_revize = 'po-lhute') AS revize_po_lhute,
    (SELECT count(*)::int FROM polarita_test_spisy.klient) AS klienti_pocet,
    (SELECT count(*)::int FROM polarita_test_spisy.objekt) AS objekty_pocet,
    (SELECT count(*)::int FROM polarita_test_spisy.spis) AS spisy_celkem;

-- 5. Sjednocený vyhledávací index pro globální Cmd+K (připravený schématem i na budoucí pg_search BM25)
CREATE TABLE IF NOT EXISTS polarita_test_spisy.vyhledavani_index (
    id text PRIMARY KEY,
    druh text NOT NULL CHECK (druh IN ('klient','objekt','spis','faktura','lhuta','vault')),
    titulek text NOT NULL,
    podtitulek text NOT NULL DEFAULT '',
    obsah text NOT NULL DEFAULT '',
    obsah_norm text GENERATED ALWAYS AS (
        polarita_test_spisy.bez_diakritiky(titulek || ' ' || podtitulek || ' ' || obsah)
    ) STORED,
    url text NOT NULL,
    kancelare text[] NOT NULL DEFAULT ARRAY[]::text[],
    upraveno timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS vyhledavani_trgm_idx
    ON polarita_test_spisy.vyhledavani_index USING gin (obsah_norm public.gin_trgm_ops);
CREATE INDEX IF NOT EXISTS vyhledavani_fts_idx
    ON polarita_test_spisy.vyhledavani_index USING gin (to_tsvector('simple', obsah_norm));
CREATE INDEX IF NOT EXISTS vyhledavani_druh_idx
    ON polarita_test_spisy.vyhledavani_index (druh);

-- 6. Obnova sjednoceného indexu nad všemi 6 zdroji (klienti, objekty, spisy, faktury, lhůty, Vault)
CREATE OR REPLACE FUNCTION polarita_test_spisy.obnov_vyhledavani()
RETURNS integer LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, public, pg_temp AS $$
DECLARE
    v_pocet integer := 0;
BEGIN
    DELETE FROM polarita_test_spisy.vyhledavani_index WHERE druh <> 'vault';

    -- Klienti / SVJ
    INSERT INTO polarita_test_spisy.vyhledavani_index(id, druh, titulek, podtitulek, obsah, url, kancelare, upraveno)
    SELECT
        'klient:' || k.id::text,
        'klient',
        k.nazev,
        upper(k.typ) || coalesce(' · IČO ' || k.ico, '') || CASE WHEN k.sidlo <> '' THEN ' · ' || k.sidlo ELSE '' END,
        concat_ws(' ', k.nazev, k.ico, k.dic, k.sidlo, k.kontakt_jmeno, k.kontakt_email, k.kontakt_telefon, 'CZ-' || k.branch_id, k.poznamka),
        '/spisy',
        ARRAY['11','13','14','15','16','17'],
        k.vytvoreno
    FROM polarita_test_spisy.klient k;

    -- Objekty (budovy / adresy / GPS)
    INSERT INTO polarita_test_spisy.vyhledavani_index(id, druh, titulek, podtitulek, obsah, url, kancelare, upraveno)
    SELECT
        'objekt:' || o.id::text,
        'objekt',
        o.kod || ' · ' || o.nazev,
        concat_ws(', ', nullif(o.ulice, ''), nullif(o.mesto, ''), nullif(o.psc, '')) || ' · ' || kl.nazev,
        concat_ws(' ', o.kod, o.nazev, o.ulice, o.mesto, o.psc, kl.nazev, kl.ico, o.poznamka),
        '/spisy',
        ARRAY['11','14','16','17'],
        o.vytvoreno
    FROM polarita_test_spisy.objekt o
    JOIN polarita_test_spisy.klient kl ON kl.id = o.klient_id;

    -- Spisy POL-RRRR-NNNNN (s plnou hierarchií Klient -> Objekt -> Zařízení)
    INSERT INTO polarita_test_spisy.vyhledavani_index(id, druh, titulek, podtitulek, obsah, url, kancelare, upraveno)
    SELECT
        'spis:' || p.case_id,
        'spis',
        p.case_id || CASE WHEN p.predmet <> '' THEN ' · ' || p.predmet ELSE '' END,
        concat_ws(' · ', p.klient_nazev, p.objekt_nazev, p.objekt_ulice, p.objekt_mesto, 'CZ-' || p.branch_id, p.stav),
        concat_ws(' ',
            p.case_id, p.alias, p.predmet, p.typ_zakazky, p.stav, p.odpovedna_osoba,
            p.klient_nazev, p.klient_ico, p.objekt_kod, p.objekt_nazev, p.objekt_ulice, p.objekt_mesto,
            p.zarizeni_kod, p.zarizeni_nazev, p.zarizeni_kategorie, 'CZ-' || p.branch_id
        ),
        '/spisy?spis=' || p.case_id,
        ARRAY['11','13','14','15','16','17'],
        p.zalozeno
    FROM polarita_test_spisy.prehled_spisu p;

    -- Faktury (obchodni_faktura + registr dokladů FAK) — jen vedení 11 a finance 16
    INSERT INTO polarita_test_spisy.vyhledavani_index(id, druh, titulek, podtitulek, obsah, url, kancelare, upraveno)
    SELECT
        'faktura:' || f.cislo,
        'faktura',
        f.cislo || ' · ' || f.castka_czk || ' Kč',
        concat_ws(' · ',
            coalesce(kl.nazev, 'Bez klienta'),
            CASE WHEN f.uhrazeno THEN 'Uhrazeno'
                 WHEN f.datum_splatnosti < (now() AT TIME ZONE 'Europe/Prague')::date THEN 'PO SPLATNOSTI (' || to_char(f.datum_splatnosti, 'DD.MM.YYYY') || ')'
                 ELSE 'Splatnost ' || to_char(f.datum_splatnosti, 'DD.MM.YYYY') END,
            k.case_id
        ),
        concat_ws(' ', f.cislo, f.popis, f.castka_czk::text, kl.nazev, kl.ico, k.case_id, CASE WHEN NOT f.uhrazeno THEN 'po splatnosti neuhrazeno faktura' ELSE 'uhrazeno faktura' END),
        CASE WHEN k.case_id IS NOT NULL THEN '/spisy?spis=' || k.case_id ELSE '/spisy' END,
        ARRAY['11','16'],
        f.vytvoreno
    FROM polarita_test_spisy.obchodni_faktura f
    LEFT JOIN polarita_test_spisy.klient kl ON kl.id = f.klient_id
    LEFT JOIN polarita_test_spisy.karty k ON k.pozadavek = f.spis
    ON CONFLICT (id) DO UPDATE SET
        titulek = EXCLUDED.titulek, podtitulek = EXCLUDED.podtitulek,
        obsah = EXCLUDED.obsah, url = EXCLUDED.url, upraveno = EXCLUDED.upraveno;

    INSERT INTO polarita_test_spisy.vyhledavani_index(id, druh, titulek, podtitulek, obsah, url, kancelare, upraveno)
    SELECT
        'faktura:' || d.cislo,
        'faktura',
        d.cislo || ' (' || d.druh || ')',
        'Spis ' || d.case_id,
        concat_ws(' ', d.cislo, d.druh, d.case_id, 'doklad faktura registr'),
        '/spisy?spis=' || d.case_id,
        ARRAY['11','16'],
        now()
    FROM polarita_registr_test.prehled_dokladu d
    WHERE d.druh IN ('FAK', 'ORG-UOL')
    ON CONFLICT (id) DO NOTHING;

    -- Lhůty (Centrální Lhůtník + revizní termíny zařízení)
    INSERT INTO polarita_test_spisy.vyhledavani_index(id, druh, titulek, podtitulek, obsah, url, kancelare, upraveno)
    SELECT
        'lhuta:plan:' || pl.kod,
        'lhuta',
        pl.kod || ' · ' || pl.popis,
        'Příští kontrola ' || to_char(pl.pristi_kontrola, 'DD.MM.YYYY') || CASE WHEN pl.po_lhute THEN ' · PO LHŮTĚ' ELSE '' END,
        concat_ws(' ', pl.kod, pl.popis, pl.cesta_vault, pl.role, 'lhuta kontrola'),
        '/lhutnik/',
        ARRAY['11','14','15','16','17','18'],
        now()
    FROM polarita_test_lhutnik.plan pl;

    INSERT INTO polarita_test_spisy.vyhledavani_index(id, druh, titulek, podtitulek, obsah, url, kancelare, upraveno)
    SELECT
        'lhuta:zar:' || z.id::text,
        'lhuta',
        'Revize ' || z.kod || ' · ' || z.nazev,
        o.nazev || ' (' || kl.nazev || ') · termín ' || to_char(z.dalsi_revize, 'DD.MM.YYYY'),
        concat_ws(' ', z.kod, z.nazev, z.kategorie, z.vyrobni_cislo, o.kod, o.nazev, o.ulice, o.mesto, kl.nazev, kl.ico, 'revize lhuta'),
        '/lhutnik/',
        ARRAY['11','14','16','17'],
        z.vytvoreno
    FROM polarita_test_spisy.zarizeni z
    JOIN polarita_test_spisy.objekt o ON o.id = z.objekt_id
    JOIN polarita_test_spisy.klient kl ON kl.id = o.klient_id
    WHERE z.dalsi_revize IS NOT NULL;

    -- Zkoušky a osvědčení Elektro Akademie Polarita (GDPR-safe: bez osobních údajů)
    INSERT INTO polarita_test_spisy.vyhledavani_index(id, druh, titulek, podtitulek, obsah, url, kancelare, upraveno)
    SELECT
        'lhuta:zkouska:' || zk.protokol::text,
        'lhuta',
        'Zkouška ' || coalesce(nullif(zk.cislo_osvedceni, ''), zk.spis) || ' · ' || zk.druh,
        'Spis ' || zk.spis || ' · platnost do ' || to_char(zk.platnost_do, 'DD.MM.YYYY')
            || CASE WHEN zk.overeni_kod IS NOT NULL THEN ' · kód ' || zk.overeni_kod ELSE '' END,
        concat_ws(' ', zk.spis, zk.druh, zk.cislo_osvedceni, zk.overeni_kod, zk.ucastnik_kod, zk.kurz_kod, zk.stav, 'zkouska akademie osvedceni lhuta'),
        '/lhutnik/zkousky',
        ARRAY['11','14','15','16','17','18'],
        now()
    FROM polarita_test_lhutnik.zkousky zk;

    -- Dokumenty ve Vaultu (doplnění chybějících z vault_search.stranky)
    INSERT INTO polarita_test_spisy.vyhledavani_index(id, druh, titulek, podtitulek, obsah, url, kancelare, upraveno)
    SELECT
        'vault:' || s.cesta,
        'vault',
        regexp_replace(regexp_replace(s.cesta, '^.*/', ''), '\.md$', ''),
        'Vault · ' || s.cesta,
        replace(replace(s.cesta, '/', ' '), '-', ' ') || ' vault dokumentace metodika',
        '/pamet/' || regexp_replace(s.cesta, '\.md$', ''),
        ARRAY[]::text[],
        now()
    FROM vault_search.stranky s
    ON CONFLICT (id) DO NOTHING;

    SELECT count(*)::int INTO v_pocet FROM polarita_test_spisy.vyhledavani_index;
    RETURN v_pocet;
END $$;

-- 7. Synchronizace obsahu Vault stránky (název + úryvek pro plnotextové Cmd+K hledání ve Vaultu)
CREATE OR REPLACE FUNCTION polarita_test_spisy.uloz_vault_index(
    p_cesta text, p_titulek text, p_obsah text
) RETURNS void LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, public, pg_temp AS $$
BEGIN
    INSERT INTO polarita_test_spisy.vyhledavani_index(id, druh, titulek, podtitulek, obsah, url, kancelare, upraveno)
    VALUES (
        'vault:' || p_cesta,
        'vault',
        coalesce(nullif(trim(p_titulek), ''), p_cesta),
        'Vault · ' || p_cesta,
        left(coalesce(p_obsah, ''), 4000),
        '/pamet/' || regexp_replace(p_cesta, '\.md$', ''),
        ARRAY[]::text[],
        now()
    )
    ON CONFLICT (id) DO UPDATE SET
        titulek = EXCLUDED.titulek,
        podtitulek = EXCLUDED.podtitulek,
        obsah = EXCLUDED.obsah,
        url = EXCLUDED.url,
        upraveno = now();
END $$;

-- 8. Rychlé bezdiakritické globální Cmd+K vyhledávání s RBAC kontrolou kanceláří (< 50 ms přes GIN indexy)
CREATE OR REPLACE FUNCTION polarita_test_spisy.hledat_globalne(
    p_dotaz text,
    p_kancelare text[],
    p_je_vedeni boolean,
    p_limit integer DEFAULT 20
) RETURNS jsonb LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, public, pg_temp AS $$
DECLARE
    v_norm text := trim(polarita_test_spisy.bez_diakritiky(coalesce(p_dotaz, '')));
    v_tsq tsquery;
    v_lim integer := greatest(1, least(coalesce(p_limit, 20), 50));
    v_res jsonb;
BEGIN
    IF length(v_norm) < 1 THEN
        RETURN '[]'::jsonb;
    END IF;
    v_tsq := plainto_tsquery('simple', v_norm);

    SELECT coalesce(jsonb_agg(to_jsonb(r) ORDER BY r.skore DESC, r.druh, r.titulek), '[]'::jsonb)
    INTO v_res
    FROM (
        SELECT
            v.id,
            v.druh,
            v.titulek,
            v.podtitulek,
            v.url,
            round((
                (CASE WHEN v.obsah_norm LIKE '%' || v_norm || '%' THEN 5.0 ELSE 0.0 END)
                + (CASE WHEN polarita_test_spisy.bez_diakritiky(v.titulek) LIKE '%' || v_norm || '%' THEN 4.0 ELSE 0.0 END)
                + coalesce(ts_rank_cd(to_tsvector('simple', v.obsah_norm), v_tsq), 0.0) * 6.0
            )::numeric, 3) AS skore
        FROM polarita_test_spisy.vyhledavani_index v
        WHERE (
            p_je_vedeni = true
            OR cardinality(v.kancelare) = 0
            OR v.kancelare && coalesce(p_kancelare, ARRAY[]::text[])
        )
        AND (
            v.obsah_norm LIKE '%' || v_norm || '%'
            OR to_tsvector('simple', v.obsah_norm) @@ v_tsq
        )
        ORDER BY skore DESC, v.upraveno DESC
        LIMIT v_lim
    ) r;

    RETURN v_res;
END $$;

-- 9. Řízené zápisy pro MRR a obchodní faktury (jen přes pol_metadata_api)
CREATE OR REPLACE FUNCTION polarita_test_spisy.zaloz_pausal_mrr(
    p_klient_id uuid, p_objekt_id uuid, p_kod_smlouvy text, p_nazev text,
    p_castka integer, p_aktivni boolean
) RETURNS jsonb LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
DECLARE
    v_row polarita_test_spisy.pausal_mrr%ROWTYPE;
BEGIN
    INSERT INTO polarita_test_spisy.pausal_mrr(klient_id, objekt_id, kod_smlouvy, nazev, mesicni_castka_czk, aktivni)
    VALUES (p_klient_id, p_objekt_id, upper(trim(p_kod_smlouvy)), trim(p_nazev), p_castka, coalesce(p_aktivni, true))
    ON CONFLICT (kod_smlouvy) DO UPDATE SET
        klient_id = EXCLUDED.klient_id,
        objekt_id = EXCLUDED.objekt_id,
        nazev = EXCLUDED.nazev,
        mesicni_castka_czk = EXCLUDED.mesicni_castka_czk,
        aktivni = EXCLUDED.aktivni
    RETURNING * INTO STRICT v_row;
    RETURN to_jsonb(v_row);
END $$;

CREATE OR REPLACE FUNCTION polarita_test_spisy.zaloz_obchodni_fakturu(
    p_cislo text, p_case_id text, p_klient_id uuid, p_popis text,
    p_castka integer, p_splatnost date, p_uhrazeno boolean
) RETURNS jsonb LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
DECLARE
    v_spis uuid := NULL;
    v_row polarita_test_spisy.obchodni_faktura%ROWTYPE;
BEGIN
    IF coalesce(p_case_id, '') <> '' THEN
        SELECT pozadavek INTO v_spis FROM polarita_test_spisy.karty WHERE case_id = p_case_id;
    END IF;
    INSERT INTO polarita_test_spisy.obchodni_faktura(cislo, spis, klient_id, popis, castka_czk, datum_splatnosti, uhrazeno)
    VALUES (upper(trim(p_cislo)), v_spis, p_klient_id, coalesce(p_popis, ''), p_castka, p_splatnost, coalesce(p_uhrazeno, false))
    ON CONFLICT (cislo) DO UPDATE SET
        spis = EXCLUDED.spis,
        klient_id = EXCLUDED.klient_id,
        popis = EXCLUDED.popis,
        castka_czk = EXCLUDED.castka_czk,
        datum_splatnosti = EXCLUDED.datum_splatnosti,
        uhrazeno = EXCLUDED.uhrazeno
    RETURNING * INTO STRICT v_row;
    RETURN to_jsonb(v_row);
END $$;

-- Oprávnění rolí
REVOKE ALL ON polarita_test_spisy.pausal_mrr, polarita_test_spisy.obchodni_faktura,
    polarita_test_spisy.vyhledavani_index FROM PUBLIC;
GRANT SELECT ON polarita_test_spisy.pausal_mrr, polarita_test_spisy.obchodni_faktura,
    polarita_test_spisy.obchodni_kpi, polarita_test_spisy.vyhledavani_index
    TO pol_metadata_read, pol_metadata_api;

REVOKE ALL ON FUNCTION polarita_test_spisy.obnov_vyhledavani() FROM PUBLIC;
REVOKE ALL ON FUNCTION polarita_test_spisy.uloz_vault_index(text,text,text) FROM PUBLIC;
REVOKE ALL ON FUNCTION polarita_test_spisy.hledat_globalne(text,text[],boolean,integer) FROM PUBLIC;
REVOKE ALL ON FUNCTION polarita_test_spisy.zaloz_pausal_mrr(uuid,uuid,text,text,integer,boolean) FROM PUBLIC;
REVOKE ALL ON FUNCTION polarita_test_spisy.zaloz_obchodni_fakturu(text,text,uuid,text,integer,date,boolean) FROM PUBLIC;

GRANT EXECUTE ON FUNCTION polarita_test_spisy.hledat_globalne(text,text[],boolean,integer) TO pol_metadata_read, pol_metadata_api;
GRANT EXECUTE ON FUNCTION polarita_test_spisy.obnov_vyhledavani() TO pol_metadata_api;
GRANT EXECUTE ON FUNCTION polarita_test_spisy.uloz_vault_index(text,text,text) TO pol_metadata_api;
GRANT EXECUTE ON FUNCTION polarita_test_spisy.zaloz_pausal_mrr(uuid,uuid,text,text,integer,boolean) TO pol_metadata_api;
GRANT EXECUTE ON FUNCTION polarita_test_spisy.zaloz_obchodni_fakturu(text,text,uuid,text,integer,date,boolean) TO pol_metadata_api;
COMMIT;
