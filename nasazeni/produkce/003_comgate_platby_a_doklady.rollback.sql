-- Rollback migrace 003 (Krok D, POL-294 / POL-300): Odstranění schématu polarita_platby.

BEGIN;

DROP TABLE IF EXISTS polarita_platby.moodle_zapis_fronta;
DROP TABLE IF EXISTS polarita_platby.b2b_aktivacni_kod;
DROP TABLE IF EXISTS polarita_platby.danovy_doklad;
DROP SEQUENCE IF EXISTS polarita_platby.seq_danovy_doklad_2026;
DROP TABLE IF EXISTS polarita_platby.platba_webhook_log;
DROP TABLE IF EXISTS polarita_platby.comgate_transakce;
DROP SCHEMA IF EXISTS polarita_platby;

COMMIT;
