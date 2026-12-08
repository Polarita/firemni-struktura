\set ON_ERROR_STOP on
BEGIN;
SELECT pg_advisory_xact_lock(hashtextextended('polarita.kalibrace_meridel_m08', 0));

DROP TRIGGER IF EXISTS trg_meridlo_kalibracni_zamek ON polarita_test_lhutnik.rezervace_meridel;

DROP FUNCTION IF EXISTS polarita_test_lhutnik.rezervuj_meridlo(text,text,text,date,date,text);
DROP FUNCTION IF EXISTS polarita_test_lhutnik.pripoj_kalibracni_list(text,text,date,date,text,integer,text,text);
DROP FUNCTION IF EXISTS polarita_test_lhutnik.uloz_meridlo(text,text,text,text,text,text,text,text,text,date,date,integer,text,text);
DROP FUNCTION IF EXISTS polarita_test_lhutnik.fn_meridlo_kalibracni_zamek();

DROP VIEW IF EXISTS polarita_test_lhutnik.prehled_meridel;
DROP TABLE IF EXISTS polarita_test_lhutnik.rezervace_meridel;
DROP TABLE IF EXISTS polarita_test_lhutnik.meridla;

COMMIT;
