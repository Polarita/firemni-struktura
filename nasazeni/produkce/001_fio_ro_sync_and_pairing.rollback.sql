-- Rollback migrace 001: Odstraní tabulky a schéma polarita_finance (POL-295 / POL-372)
BEGIN;

DROP INDEX IF EXISTS polarita_finance.idx_fio_sync_beh_started;
DROP TABLE IF EXISTS polarita_finance.fio_sync_beh;

DROP INDEX IF EXISTS polarita_finance.idx_fio_pohyb_pairing_status;
DROP INDEX IF EXISTS polarita_finance.idx_fio_pohyb_vs;
DROP INDEX IF EXISTS polarita_finance.idx_fio_pohyb_tx_date;
DROP TABLE IF EXISTS polarita_finance.fio_pohyb;

DROP SCHEMA IF EXISTS polarita_finance;

COMMIT;
