\set ON_ERROR_STOP on
BEGIN;
SELECT pg_advisory_xact_lock(hashtextextended('polarita.akademie_zkousky_a05', 0));

DROP VIEW IF EXISTS polarita_test_lhutnik.prehled_zkousek;

DROP INDEX IF EXISTS polarita_test_lhutnik.zkousky_cislo_osvedceni_uidx;
DROP INDEX IF EXISTS polarita_test_lhutnik.zkousky_overeni_kod_uidx;

ALTER TABLE IF EXISTS polarita_test_lhutnik.zkousky
    DROP CONSTRAINT IF EXISTS zkousky_spis_check,
    DROP CONSTRAINT IF EXISTS zkousky_druh_check,
    DROP CONSTRAINT IF EXISTS zkousky_stav_check,
    DROP CONSTRAINT IF EXISTS zkousky_platnost_do_check;

ALTER TABLE IF EXISTS polarita_test_lhutnik.zkousky
    DROP COLUMN IF EXISTS pripominka_exp_at,
    DROP COLUMN IF EXISTS pripominka_7_at,
    DROP COLUMN IF EXISTS pripominka_30_at,
    DROP COLUMN IF EXISTS pripominka_90_at,
    DROP COLUMN IF EXISTS stav,
    DROP COLUMN IF EXISTS skore_pct,
    DROP COLUMN IF EXISTS kurz_kod,
    DROP COLUMN IF EXISTS overeni_kod,
    DROP COLUMN IF EXISTS cislo_osvedceni,
    DROP COLUMN IF EXISTS ucastnik_kod,
    DROP COLUMN IF EXISTS druh;

DO $$
BEGIN
    IF to_regclass('polarita_test_lhutnik.zkousky') IS NOT NULL THEN
        IF NOT EXISTS (SELECT 1 FROM polarita_test_lhutnik.zkousky WHERE spis !~ '^POL-[0-9]+$') THEN
            ALTER TABLE polarita_test_lhutnik.zkousky
                ADD CONSTRAINT zkousky_spis_check CHECK (spis ~ '^POL-[0-9]+$');
        END IF;
        IF NOT EXISTS (
            SELECT 1 FROM polarita_test_lhutnik.zkousky
            WHERE platnost_do <> (provedeno + interval '3 years')::date
        ) THEN
            ALTER TABLE polarita_test_lhutnik.zkousky
                ADD CONSTRAINT zkousky_platnost_do_check CHECK (platnost_do = (provedeno + interval '3 years')::date);
        END IF;
    END IF;
END $$;

REVOKE UPDATE ON polarita_test_lhutnik.zkousky FROM db_erp_lhutnik;
REVOKE SELECT ON polarita_test_lhutnik.zkousky FROM pol_metadata_ddl;

COMMIT;
