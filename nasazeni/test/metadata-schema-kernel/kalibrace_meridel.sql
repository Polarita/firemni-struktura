\set ON_ERROR_STOP on
BEGIN;
SELECT pg_advisory_xact_lock(hashtextextended('polarita.kalibrace_meridel_m08', 0));

CREATE SCHEMA IF NOT EXISTS polarita_test_lhutnik;

-- 1. Evidence měřidel a majetku s vazbou na kalibrační listy v Paperless-ngx (M-08).
CREATE TABLE IF NOT EXISTS polarita_test_lhutnik.meridla (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    evidencni_cislo text NOT NULL UNIQUE CHECK (evidencni_cislo ~ '^[A-Z0-9][A-Z0-9_-]{2,47}$'),
    nazev text NOT NULL,
    vyrobce text NOT NULL DEFAULT '',
    typ_pristroje text NOT NULL DEFAULT 'multifunkcni_revizni'
        CHECK (typ_pristroje IN ('multifunkcni_revizni','termokamera','klestovy_ampermetr','mereni_uzemneni','impedancni','jine')),
    vyrobni_cislo text NOT NULL UNIQUE,
    pobocka text NOT NULL DEFAULT 'CZ-101',
    stav text NOT NULL DEFAULT 'aktivni' CHECK (stav IN ('aktivni','servis','vyrazeno')),
    kalibrace_cislo text NOT NULL,
    kalibrace_laborator text NOT NULL DEFAULT '',
    kalibrace_provedena date NOT NULL,
    kalibrace_platna_do date NOT NULL CHECK (kalibrace_platna_do > kalibrace_provedena),
    paperless_doc_id integer,
    paperless_url text NOT NULL DEFAULT '',
    paperless_sha256 text NOT NULL DEFAULT '',
    upozorneni_60_at timestamptz,
    upozorneni_30_at timestamptz,
    upozorneni_14_at timestamptz,
    upozorneni_exp_at timestamptz,
    vytvoreno timestamptz NOT NULL DEFAULT now(),
    upraveno timestamptz NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS meridla_stav_platnost_idx
    ON polarita_test_lhutnik.meridla (stav, kalibrace_platna_do);

-- 2. Rezervace měřidel a vazba přístrojů na revizní zprávy se snapshotem platného kalibračního listu.
CREATE TABLE IF NOT EXISTS polarita_test_lhutnik.rezervace_meridel (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    meridlo_id uuid NOT NULL REFERENCES polarita_test_lhutnik.meridla(id) ON DELETE RESTRICT,
    spis text NOT NULL CHECK (spis ~ '^POL-(?:[0-9]{4}-[0-9]{5}|[0-9]+)$'),
    ucel text NOT NULL DEFAULT 'rezervace' CHECK (ucel IN ('rezervace','revizni_zprava')),
    od_data date NOT NULL,
    do_data date NOT NULL CHECK (do_data >= od_data),
    technik_kod text NOT NULL DEFAULT 'STAT-1001',
    stav text NOT NULL DEFAULT 'aktivni' CHECK (stav IN ('aktivni','vraceno','zruseno')),
    kalibrace_cislo_snapshot text NOT NULL DEFAULT '',
    kalibrace_platna_do_snapshot date,
    paperless_doc_id_snapshot integer,
    paperless_url_snapshot text NOT NULL DEFAULT '',
    vytvoreno timestamptz NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS rezervace_meridel_spis_idx
    ON polarita_test_lhutnik.rezervace_meridel (spis, stav);
CREATE INDEX IF NOT EXISTS rezervace_meridel_meridlo_idx
    ON polarita_test_lhutnik.rezervace_meridel (meridlo_id, stav);

-- 3. Databázový tvrdý kalibrační zámek na úrovni PostgreSQL triggeru.
CREATE OR REPLACE FUNCTION polarita_test_lhutnik.fn_meridlo_kalibracni_zamek()
RETURNS trigger LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
DECLARE
    m polarita_test_lhutnik.meridla%ROWTYPE;
BEGIN
    IF NEW.stav = 'aktivni' THEN
        SELECT * INTO m FROM polarita_test_lhutnik.meridla WHERE id = NEW.meridlo_id;
        IF NOT FOUND THEN
            RAISE EXCEPTION USING ERRCODE = 'P0422',
                MESSAGE = 'PRISTROJ_NEAKTIVNI: Měřidlo nebylo nalezeno.';
        END IF;
        IF m.stav <> 'aktivni' THEN
            RAISE EXCEPTION USING ERRCODE = 'P0422',
                MESSAGE = format(
                    'PRISTROJ_NEAKTIVNI: Měřidlo %s je ve stavu %s a nelze jej rezervovat ani vložit do revizní zprávy.',
                    m.evidencni_cislo, m.stav
                );
        END IF;
        IF m.kalibrace_platna_do < current_date THEN
            RAISE EXCEPTION USING ERRCODE = 'P0422',
                MESSAGE = format(
                    'KALIBRACE_PROPADLA: Kalibrace měřidla %s (%s) expirovala dne %s.',
                    m.evidencni_cislo, m.kalibrace_cislo, m.kalibrace_platna_do
                );
        END IF;
        IF NEW.do_data > m.kalibrace_platna_do THEN
            RAISE EXCEPTION USING ERRCODE = 'P0422',
                MESSAGE = format(
                    'KALIBRACE_VYPRSI_BEHEM_REZERVACE: Kalibrace měřidla %s platí do %s, požadavek končí %s.',
                    m.evidencni_cislo, m.kalibrace_platna_do, NEW.do_data
                );
        END IF;
        NEW.kalibrace_cislo_snapshot := m.kalibrace_cislo;
        NEW.kalibrace_platna_do_snapshot := m.kalibrace_platna_do;
        NEW.paperless_doc_id_snapshot := m.paperless_doc_id;
        NEW.paperless_url_snapshot := m.paperless_url;
    END IF;
    RETURN NEW;
END $$;

DROP TRIGGER IF EXISTS trg_meridlo_kalibracni_zamek ON polarita_test_lhutnik.rezervace_meridel;
CREATE TRIGGER trg_meridlo_kalibracni_zamek
    BEFORE INSERT OR UPDATE ON polarita_test_lhutnik.rezervace_meridel
    FOR EACH ROW
    EXECUTE FUNCTION polarita_test_lhutnik.fn_meridlo_kalibracni_zamek();

-- 4. Přehledový pohled se semaforem expirace (60 / 30 / 14 dnů a expirováno).
CREATE OR REPLACE VIEW polarita_test_lhutnik.prehled_meridel AS
SELECT
    id,
    evidencni_cislo,
    nazev,
    vyrobce,
    typ_pristroje,
    vyrobni_cislo,
    pobocka,
    stav,
    kalibrace_cislo,
    kalibrace_laborator,
    kalibrace_provedena,
    kalibrace_platna_do,
    paperless_doc_id,
    paperless_url,
    paperless_sha256,
    (kalibrace_platna_do - current_date) AS zbyva_dnu,
    (stav = 'aktivni' AND kalibrace_platna_do >= current_date) AS kalibrace_platna,
    CASE
        WHEN stav = 'servis' THEN 'servis'
        WHEN stav = 'vyrazeno' THEN 'vyrazeno'
        WHEN (kalibrace_platna_do - current_date) < 0 THEN 'expirovano'
        WHEN (kalibrace_platna_do - current_date) <= 14 THEN 't14'
        WHEN (kalibrace_platna_do - current_date) <= 30 THEN 't30'
        WHEN (kalibrace_platna_do - current_date) <= 60 THEN 't60'
        ELSE 'ok'
    END AS semafor,
    upozorneni_60_at,
    upozorneni_30_at,
    upozorneni_14_at,
    upozorneni_exp_at,
    vytvoreno,
    upraveno
FROM polarita_test_lhutnik.meridla;

-- 5. Least-privilege SECURITY DEFINER RPC funkce pro roli pol_metadata_api.
CREATE OR REPLACE FUNCTION polarita_test_lhutnik.uloz_meridlo(
    p_evidencni_cislo text,
    p_nazev text,
    p_vyrobce text DEFAULT '',
    p_typ_pristroje text DEFAULT 'multifunkcni_revizni',
    p_vyrobni_cislo text DEFAULT '',
    p_pobocka text DEFAULT 'CZ-101',
    p_stav text DEFAULT 'aktivni',
    p_kalibrace_cislo text DEFAULT '',
    p_kalibrace_laborator text DEFAULT '',
    p_kalibrace_provedena date DEFAULT current_date,
    p_kalibrace_platna_do date DEFAULT (current_date + 365),
    p_paperless_doc_id integer DEFAULT NULL,
    p_paperless_url text DEFAULT '',
    p_paperless_sha256 text DEFAULT ''
) RETURNS jsonb LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
DECLARE
    v_kod text := upper(trim(p_evidencni_cislo));
    v_res jsonb;
BEGIN
    INSERT INTO polarita_test_lhutnik.meridla (
        evidencni_cislo, nazev, vyrobce, typ_pristroje, vyrobni_cislo, pobocka, stav,
        kalibrace_cislo, kalibrace_laborator, kalibrace_provedena, kalibrace_platna_do,
        paperless_doc_id, paperless_url, paperless_sha256
    ) VALUES (
        v_kod,
        trim(p_nazev),
        coalesce(trim(p_vyrobce), ''),
        coalesce(nullif(trim(p_typ_pristroje), ''), 'multifunkcni_revizni'),
        trim(p_vyrobni_cislo),
        coalesce(nullif(trim(p_pobocka), ''), 'CZ-101'),
        coalesce(nullif(trim(p_stav), ''), 'aktivni'),
        trim(p_kalibrace_cislo),
        coalesce(trim(p_kalibrace_laborator), ''),
        p_kalibrace_provedena,
        p_kalibrace_platna_do,
        p_paperless_doc_id,
        coalesce(trim(p_paperless_url), ''),
        coalesce(trim(p_paperless_sha256), '')
    )
    ON CONFLICT (evidencni_cislo) DO UPDATE SET
        nazev = EXCLUDED.nazev,
        vyrobce = EXCLUDED.vyrobce,
        typ_pristroje = EXCLUDED.typ_pristroje,
        vyrobni_cislo = EXCLUDED.vyrobni_cislo,
        pobocka = EXCLUDED.pobocka,
        stav = EXCLUDED.stav,
        kalibrace_cislo = EXCLUDED.kalibrace_cislo,
        kalibrace_laborator = EXCLUDED.kalibrace_laborator,
        kalibrace_provedena = EXCLUDED.kalibrace_provedena,
        kalibrace_platna_do = EXCLUDED.kalibrace_platna_do,
        paperless_doc_id = EXCLUDED.paperless_doc_id,
        paperless_url = EXCLUDED.paperless_url,
        paperless_sha256 = EXCLUDED.paperless_sha256,
        upozorneni_60_at = CASE
            WHEN (polarita_test_lhutnik.meridla.kalibrace_cislo, polarita_test_lhutnik.meridla.kalibrace_provedena, polarita_test_lhutnik.meridla.kalibrace_platna_do)
                 IS DISTINCT FROM (EXCLUDED.kalibrace_cislo, EXCLUDED.kalibrace_provedena, EXCLUDED.kalibrace_platna_do)
            THEN NULL ELSE polarita_test_lhutnik.meridla.upozorneni_60_at END,
        upozorneni_30_at = CASE
            WHEN (polarita_test_lhutnik.meridla.kalibrace_cislo, polarita_test_lhutnik.meridla.kalibrace_provedena, polarita_test_lhutnik.meridla.kalibrace_platna_do)
                 IS DISTINCT FROM (EXCLUDED.kalibrace_cislo, EXCLUDED.kalibrace_provedena, EXCLUDED.kalibrace_platna_do)
            THEN NULL ELSE polarita_test_lhutnik.meridla.upozorneni_30_at END,
        upozorneni_14_at = CASE
            WHEN (polarita_test_lhutnik.meridla.kalibrace_cislo, polarita_test_lhutnik.meridla.kalibrace_provedena, polarita_test_lhutnik.meridla.kalibrace_platna_do)
                 IS DISTINCT FROM (EXCLUDED.kalibrace_cislo, EXCLUDED.kalibrace_provedena, EXCLUDED.kalibrace_platna_do)
            THEN NULL ELSE polarita_test_lhutnik.meridla.upozorneni_14_at END,
        upozorneni_exp_at = CASE
            WHEN (polarita_test_lhutnik.meridla.kalibrace_cislo, polarita_test_lhutnik.meridla.kalibrace_provedena, polarita_test_lhutnik.meridla.kalibrace_platna_do)
                 IS DISTINCT FROM (EXCLUDED.kalibrace_cislo, EXCLUDED.kalibrace_provedena, EXCLUDED.kalibrace_platna_do)
            THEN NULL ELSE polarita_test_lhutnik.meridla.upozorneni_exp_at END,
        upraveno = now();

    SELECT to_jsonb(pm) INTO v_res
    FROM polarita_test_lhutnik.prehled_meridel pm
    WHERE pm.evidencni_cislo = v_kod;
    RETURN v_res;
END $$;

CREATE OR REPLACE FUNCTION polarita_test_lhutnik.pripoj_kalibracni_list(
    p_evidencni_cislo text,
    p_kalibrace_cislo text,
    p_kalibrace_provedena date,
    p_kalibrace_platna_do date,
    p_laborator text DEFAULT '',
    p_paperless_doc_id integer DEFAULT NULL,
    p_paperless_url text DEFAULT '',
    p_paperless_sha256 text DEFAULT ''
) RETURNS jsonb LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
DECLARE
    v_kod text := upper(trim(p_evidencni_cislo));
    v_id uuid;
    v_res jsonb;
BEGIN
    UPDATE polarita_test_lhutnik.meridla
    SET kalibrace_cislo = trim(p_kalibrace_cislo),
        kalibrace_provedena = p_kalibrace_provedena,
        kalibrace_platna_do = p_kalibrace_platna_do,
        kalibrace_laborator = coalesce(nullif(trim(p_laborator), ''), kalibrace_laborator),
        paperless_doc_id = coalesce(p_paperless_doc_id, paperless_doc_id),
        paperless_url = coalesce(nullif(trim(p_paperless_url), ''), paperless_url),
        paperless_sha256 = coalesce(nullif(trim(p_paperless_sha256), ''), paperless_sha256),
        upozorneni_60_at = NULL,
        upozorneni_30_at = NULL,
        upozorneni_14_at = NULL,
        upozorneni_exp_at = NULL,
        upraveno = now()
    WHERE evidencni_cislo = v_kod
    RETURNING id INTO v_id;

    IF v_id IS NULL THEN
        RETURN NULL;
    END IF;

    SELECT to_jsonb(pm) INTO v_res
    FROM polarita_test_lhutnik.prehled_meridel pm
    WHERE pm.id = v_id;
    RETURN v_res;
END $$;

CREATE OR REPLACE FUNCTION polarita_test_lhutnik.rezervuj_meridlo(
    p_evidencni_cislo text,
    p_spis text,
    p_ucel text DEFAULT 'rezervace',
    p_od date DEFAULT current_date,
    p_do date DEFAULT current_date,
    p_technik text DEFAULT 'STAT-1001'
) RETURNS jsonb LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
DECLARE
    v_kod text := upper(trim(p_evidencni_cislo));
    v_spis text := upper(trim(p_spis));
    v_m polarita_test_lhutnik.meridla%ROWTYPE;
    v_rez polarita_test_lhutnik.rezervace_meridel%ROWTYPE;
    v_hlavicka jsonb;
BEGIN
    SELECT * INTO v_m FROM polarita_test_lhutnik.meridla WHERE evidencni_cislo = v_kod;
    IF NOT FOUND THEN
        RAISE EXCEPTION USING ERRCODE = 'P0404',
            MESSAGE = format('MERIDLO_NENALEZENO: Měřidlo %s neexistuje.', v_kod);
    END IF;

    INSERT INTO polarita_test_lhutnik.rezervace_meridel (
        meridlo_id, spis, ucel, od_data, do_data, technik_kod, stav
    ) VALUES (
        v_m.id,
        v_spis,
        coalesce(nullif(trim(p_ucel), ''), 'rezervace'),
        coalesce(p_od, current_date),
        coalesce(p_do, coalesce(p_od, current_date)),
        coalesce(nullif(trim(p_technik), ''), 'STAT-1001'),
        'aktivni'
    )
    RETURNING * INTO STRICT v_rez;

    v_hlavicka := jsonb_build_object(
        'meridlo_evidencni_cislo', v_m.evidencni_cislo,
        'meridlo_nazev', v_m.nazev,
        'vyrobce', v_m.vyrobce,
        'vyrobni_cislo', v_m.vyrobni_cislo,
        'kalibracni_list_cislo', v_rez.kalibrace_cislo_snapshot,
        'kalibrace_laborator', v_m.kalibrace_laborator,
        'kalibrace_provedena', v_m.kalibrace_provedena,
        'kalibrace_platna_do', v_rez.kalibrace_platna_do_snapshot,
        'paperless_doc_id', v_rez.paperless_doc_id_snapshot,
        'paperless_pdf_url', v_rez.paperless_url_snapshot,
        'paperless_sha256', v_m.paperless_sha256,
        'spis', v_rez.spis,
        'rezervace_id', v_rez.id::text,
        'overeno_k_datu', current_date::text
    );

    RETURN jsonb_build_object(
        'rezervace', to_jsonb(v_rez) || jsonb_build_object(
            'evidencni_cislo', v_m.evidencni_cislo,
            'nazev', v_m.nazev,
            'vyrobce', v_m.vyrobce,
            'vyrobni_cislo', v_m.vyrobni_cislo
        ),
        'revizni_hlavicka', v_hlavicka
    );
END $$;

-- 6. Oprávnění rolí.
REVOKE ALL ON polarita_test_lhutnik.meridla, polarita_test_lhutnik.rezervace_meridel,
    polarita_test_lhutnik.prehled_meridel FROM PUBLIC;
GRANT USAGE ON SCHEMA polarita_test_lhutnik TO pol_metadata_api, pol_metadata_ddl, db_erp_lhutnik;
GRANT SELECT ON polarita_test_lhutnik.meridla, polarita_test_lhutnik.rezervace_meridel,
    polarita_test_lhutnik.prehled_meridel TO pol_metadata_api, pol_metadata_ddl, db_erp_lhutnik;
GRANT INSERT, UPDATE ON polarita_test_lhutnik.meridla, polarita_test_lhutnik.rezervace_meridel TO db_erp_lhutnik;

REVOKE ALL ON FUNCTION polarita_test_lhutnik.fn_meridlo_kalibracni_zamek() FROM PUBLIC;
REVOKE ALL ON FUNCTION polarita_test_lhutnik.uloz_meridlo(
    text,text,text,text,text,text,text,text,text,date,date,integer,text,text
) FROM PUBLIC;
REVOKE ALL ON FUNCTION polarita_test_lhutnik.pripoj_kalibracni_list(
    text,text,date,date,text,integer,text,text
) FROM PUBLIC;
REVOKE ALL ON FUNCTION polarita_test_lhutnik.rezervuj_meridlo(
    text,text,text,date,date,text
) FROM PUBLIC;

GRANT EXECUTE ON FUNCTION polarita_test_lhutnik.uloz_meridlo(
    text,text,text,text,text,text,text,text,text,date,date,integer,text,text
) TO pol_metadata_api, pol_metadata_ddl, db_erp_lhutnik;
GRANT EXECUTE ON FUNCTION polarita_test_lhutnik.pripoj_kalibracni_list(
    text,text,date,date,text,integer,text,text
) TO pol_metadata_api, pol_metadata_ddl, db_erp_lhutnik;
GRANT EXECUTE ON FUNCTION polarita_test_lhutnik.rezervuj_meridlo(
    text,text,text,date,date,text
) TO pol_metadata_api, pol_metadata_ddl, db_erp_lhutnik;

-- 7. Idempotentní seed 2 ukázkových přístrojů.
INSERT INTO polarita_test_lhutnik.meridla (
    evidencni_cislo, nazev, vyrobce, typ_pristroje, vyrobni_cislo, pobocka, stav,
    kalibrace_cislo, kalibrace_laborator, kalibrace_provedena, kalibrace_platna_do,
    paperless_doc_id, paperless_url
) VALUES
(
    'MER-E2A-001',
    'Metrel EurotestXD MI 3155',
    'Metrel',
    'multifunkcni_revizni',
    'MI3155-2026-001',
    'CZ-101',
    'aktivni',
    'KL-2026-0412',
    'CMI akreditovana laborator 2215',
    (current_date - 85),
    (current_date + 280),
    1,
    '/archiv/documents/1/download/'
),
(
    'MER-E2A-002',
    'Fluke 1664 FC',
    'Fluke',
    'multifunkcni_revizni',
    'FL1664-2026-002',
    'CZ-101',
    'aktivni',
    'KL-2025-1188',
    'CMI akreditovana laborator 2215',
    (current_date - 340),
    (current_date + 25),
    2,
    '/archiv/documents/2/download/'
)
ON CONFLICT (evidencni_cislo) DO NOTHING;

COMMIT;
