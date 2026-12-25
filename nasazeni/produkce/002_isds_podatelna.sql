-- Migrace 002 (Krok C, POL-296): Schéma polarita_isds pro přísně read-only datovou schránku ISDS w9bbdva.
-- DŮLEŽITÉ: Vytváří se uvnitř stávající databáze db_erp_lhutnik (počet DB zůstává přesně 16 kvůli otisk.py).

BEGIN;

CREATE SCHEMA IF NOT EXISTS polarita_isds;

CREATE TABLE IF NOT EXISTS polarita_isds.isds_zprava (
    id                   BIGSERIAL PRIMARY KEY,
    databox_id           TEXT NOT NULL,
    dm_id                TEXT NOT NULL,
    env_mode             TEXT NOT NULL CHECK (env_mode IN ('czebox', 'prod')),
    sender_id            TEXT NOT NULL DEFAULT '',
    sender_name          TEXT NOT NULL DEFAULT '',
    annotation_sanitized TEXT NOT NULL DEFAULT '',
    ref_number           TEXT NOT NULL DEFAULT '',
    delivery_time        TIMESTAMPTZ,
    acceptance_time      TIMESTAMPTZ,
    fikce_doruceni_at    TIMESTAMPTZ,
    legal_deadline_at    TIMESTAMPTZ,
    priority             TEXT NOT NULL DEFAULT 'P2' CHECK (priority IN ('P1', 'P2', 'P3')),
    target_agent_id      TEXT NOT NULL DEFAULT '3602',
    case_id              TEXT NOT NULL DEFAULT '',
    zfo_path             TEXT NOT NULL DEFAULT '',
    zfo_sha256           TEXT NOT NULL DEFAULT '',
    attachment_names     JSONB NOT NULL DEFAULT '[]'::jsonb,
    camel_flagged        BOOLEAN NOT NULL DEFAULT FALSE,
    status               TEXT NOT NULL DEFAULT 'prijata' CHECK (status IN ('prijata', 'prirazena', 'vyrizena', 'archivovana')),
    created_at           TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE (databox_id, dm_id)
);

CREATE INDEX IF NOT EXISTS idx_isds_zprava_delivery
    ON polarita_isds.isds_zprava (delivery_time DESC NULLS LAST, id DESC);
CREATE INDEX IF NOT EXISTS idx_isds_zprava_priority_status
    ON polarita_isds.isds_zprava (priority, status);

CREATE TABLE IF NOT EXISTS polarita_isds.isds_sync_beh (
    run_id          UUID PRIMARY KEY,
    started_at      TIMESTAMPTZ NOT NULL,
    finished_at     TIMESTAMPTZ NOT NULL,
    databox_id      TEXT NOT NULL,
    env_mode        TEXT NOT NULL,
    isds_mode       TEXT NOT NULL,
    http_status     INTEGER,
    messages_listed INTEGER NOT NULL DEFAULT 0,
    messages_new    INTEGER NOT NULL DEFAULT 0,
    zfo_archived    INTEGER NOT NULL DEFAULT 0,
    status          TEXT NOT NULL,
    error_sanitized TEXT NOT NULL DEFAULT ''
);

CREATE INDEX IF NOT EXISTS idx_isds_sync_beh_started
    ON polarita_isds.isds_sync_beh (started_at DESC);

COMMIT;
