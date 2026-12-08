\set ON_ERROR_STOP on
BEGIN;
SELECT pg_advisory_xact_lock(hashtextextended('polarita.vyhledavani_kpi_m02', 0));
SET LOCAL ROLE pol_metadata_ddl;

DROP FUNCTION IF EXISTS polarita_test_spisy.zaloz_obchodni_fakturu(text,text,uuid,text,integer,date,boolean);
DROP FUNCTION IF EXISTS polarita_test_spisy.zaloz_pausal_mrr(uuid,uuid,text,text,integer,boolean);
DROP FUNCTION IF EXISTS polarita_test_spisy.hledat_globalne(text,text[],boolean,integer);
DROP FUNCTION IF EXISTS polarita_test_spisy.uloz_vault_index(text,text,text);
DROP FUNCTION IF EXISTS polarita_test_spisy.obnov_vyhledavani();
DROP VIEW IF EXISTS polarita_test_spisy.obchodni_kpi;
DROP TABLE IF EXISTS polarita_test_spisy.vyhledavani_index;
DROP TABLE IF EXISTS polarita_test_spisy.obchodni_faktura;
DROP TABLE IF EXISTS polarita_test_spisy.pausal_mrr;
DROP FUNCTION IF EXISTS polarita_test_spisy.bez_diakritiky(text);
COMMIT;
