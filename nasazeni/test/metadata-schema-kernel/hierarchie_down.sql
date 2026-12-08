\set ON_ERROR_STOP on
BEGIN;
SELECT pg_advisory_xact_lock(hashtextextended('polarita.hierarchie_spisu_m01', 0));
SET LOCAL ROLE pol_metadata_ddl;

DROP VIEW IF EXISTS polarita_test_spisy.stream_360;
DROP VIEW IF EXISTS polarita_test_spisy.prehled_spisu;
DROP FUNCTION IF EXISTS polarita_test_spisy.pridej_stream_udalost(text,text,text,text,text,text,text,jsonb,timestamptz);
DROP FUNCTION IF EXISTS polarita_test_spisy.uloz_vazbu_spisu(text,uuid,uuid,uuid,text,text,text,text,date);
DROP FUNCTION IF EXISTS polarita_test_spisy.zaloz_zarizeni(uuid,text,text,text,text,integer,date);
DROP FUNCTION IF EXISTS polarita_test_spisy.zaloz_objekt(uuid,text,text,text,text,text,double precision,double precision,text);
DROP FUNCTION IF EXISTS polarita_test_spisy.zaloz_klienta(text,text,text,text,text,text,text,text,integer,text);
DROP TABLE IF EXISTS polarita_test_spisy.stream_udalost;
DROP TABLE IF EXISTS polarita_test_spisy.spis_vazba;
DROP TABLE IF EXISTS polarita_test_spisy.zarizeni;
DROP TABLE IF EXISTS polarita_test_spisy.objekt;
DROP TABLE IF EXISTS polarita_test_spisy.klient;
COMMIT;
