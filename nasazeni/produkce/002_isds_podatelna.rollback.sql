-- Rollback migrace 002 (polarita_isds).
BEGIN;
DROP TABLE IF EXISTS polarita_isds.isds_sync_beh;
DROP TABLE IF EXISTS polarita_isds.isds_zprava;
DROP SCHEMA IF EXISTS polarita_isds;
COMMIT;
