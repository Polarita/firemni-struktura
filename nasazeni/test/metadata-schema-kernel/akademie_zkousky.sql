\set ON_ERROR_STOP on
BEGIN;
SELECT pg_advisory_xact_lock(hashtextextended('polarita.akademie_zkousky_a05', 0));

CREATE SCHEMA IF NOT EXISTS polarita_test_lhutnik;

-- Rozšíření tabulky polarita_test_lhutnik.zkousky pro krok A-05 se zachováním stávajících řádků.
ALTER TABLE polarita_test_lhutnik.zkousky
    ADD COLUMN IF NOT EXISTS druh text NOT NULL DEFAULT 'elektrotechnik',
    ADD COLUMN IF NOT EXISTS ucastnik_kod text NOT NULL DEFAULT '',
    ADD COLUMN IF NOT EXISTS cislo_osvedceni text,
    ADD COLUMN IF NOT EXISTS overeni_kod text,
    ADD COLUMN IF NOT EXISTS kurz_kod text NOT NULL DEFAULT '',
    ADD COLUMN IF NOT EXISTS skore_pct numeric(5,2),
    ADD COLUMN IF NOT EXISTS stav text NOT NULL DEFAULT 'platne',
    ADD COLUMN IF NOT EXISTS pripominka_90_at timestamptz,
    ADD COLUMN IF NOT EXISTS pripominka_30_at timestamptz,
    ADD COLUMN IF NOT EXISTS pripominka_7_at timestamptz,
    ADD COLUMN IF NOT EXISTS pripominka_exp_at timestamptz;

CREATE UNIQUE INDEX IF NOT EXISTS zkousky_cislo_osvedceni_uidx
    ON polarita_test_lhutnik.zkousky (cislo_osvedceni)
    WHERE cislo_osvedceni IS NOT NULL;

CREATE UNIQUE INDEX IF NOT EXISTS zkousky_overeni_kod_uidx
    ON polarita_test_lhutnik.zkousky (overeni_kod)
    WHERE overeni_kod IS NOT NULL;

-- Bezpečná idempotentní obnova CHECK omezení nad existujícími i novými řádky.
DO $$
DECLARE
    r record;
BEGIN
    FOR r IN
        SELECT conname
        FROM pg_constraint
        WHERE conrelid = 'polarita_test_lhutnik.zkousky'::regclass
          AND contype = 'c'
    LOOP
        EXECUTE format('ALTER TABLE polarita_test_lhutnik.zkousky DROP CONSTRAINT IF EXISTS %I', r.conname);
    END LOOP;
END $$;

ALTER TABLE polarita_test_lhutnik.zkousky
    ADD CONSTRAINT zkousky_spis_check
        CHECK (spis ~ '^POL-(?:[0-9]{4}-[0-9]{5}|[0-9]+)$'),
    ADD CONSTRAINT zkousky_druh_check
        CHECK (druh IN ('pouceni', 'elektrotechnik', 'vedouci')),
    ADD CONSTRAINT zkousky_stav_check
        CHECK (stav IN ('platne', 'ceka_decisions', 'zneplatneno')),
    ADD CONSTRAINT zkousky_platnost_do_check
        CHECK (
            (druh = 'pouceni' AND platnost_do > provedeno AND platnost_do <= (provedeno + interval '3 years')::date)
            OR (druh IN ('elektrotechnik', 'vedouci') AND platnost_do = (provedeno + interval '3 years')::date)
        );

-- Přehledový GDPR-safe pohled bez osobních údajů pro Lhůtník /zkousky a hlídku expirací.
CREATE OR REPLACE VIEW polarita_test_lhutnik.prehled_zkousek AS
SELECT
    protokol,
    rozhodnuti,
    spis,
    druh,
    ucastnik_kod,
    cislo_osvedceni,
    overeni_kod,
    kurz_kod,
    skore_pct,
    stav,
    provedeno,
    platnost_do,
    (platnost_do - current_date) AS zbyva_dnu,
    CASE
        WHEN platnost_do IS NULL OR (platnost_do - current_date) < 0 THEN 'expirovano'
        WHEN (platnost_do - current_date) <= 7 THEN 't7'
        WHEN (platnost_do - current_date) <= 30 THEN 't30'
        WHEN (platnost_do - current_date) <= 90 THEN 't90'
        ELSE 'ok'
    END AS semafor,
    pripominka_90_at,
    pripominka_30_at,
    pripominka_7_at,
    pripominka_exp_at,
    (stav = 'platne' AND platnost_do IS NOT NULL AND (platnost_do - current_date) >= 0) AS platne
FROM polarita_test_lhutnik.zkousky;

REVOKE ALL ON polarita_test_lhutnik.prehled_zkousek FROM PUBLIC;
GRANT USAGE ON SCHEMA polarita_test_lhutnik TO pol_metadata_api, pol_metadata_ddl, db_erp_lhutnik;
GRANT SELECT ON polarita_test_lhutnik.zkousky, polarita_test_lhutnik.prehled_zkousek TO pol_metadata_api, pol_metadata_ddl;
GRANT SELECT, INSERT, UPDATE ON polarita_test_lhutnik.zkousky TO db_erp_lhutnik;
GRANT SELECT ON polarita_test_lhutnik.prehled_zkousek TO db_erp_lhutnik;

COMMIT;
