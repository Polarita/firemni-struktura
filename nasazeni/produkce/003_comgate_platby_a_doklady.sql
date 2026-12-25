-- Migrace 003 (Krok D, POL-294 / POL-300): Schéma polarita_platby pro Comgate, doklady FAK-RRRR-NNNNN, B2B kódy a frontu Moodle.
-- DŮLEŽITÉ: Vytváří se uvnitř stávající databáze db_erp_lhutnik (počet uživatelských DB zůstává přesně 16 kvůli otisk.py).

BEGIN;

CREATE SCHEMA IF NOT EXISTS polarita_platby;

CREATE TABLE IF NOT EXISTS polarita_platby.comgate_transakce (
    id                     BIGSERIAL PRIMARY KEY,
    trans_id               TEXT NOT NULL UNIQUE,
    order_id               TEXT NOT NULL,
    vs                     TEXT NOT NULL DEFAULT '',
    amount_halere          BIGINT NOT NULL CHECK (amount_halere > 0),
    currency               TEXT NOT NULL DEFAULT 'CZK' CHECK (currency ~ '^[A-Z]{3}$'),
    status                 TEXT NOT NULL CHECK (status IN ('INIT', 'PENDING', 'AUTHORIZED', 'PAID', 'CANCELLED', 'REFUNDED', 'MISMATCH', 'ERROR')),
    verified_status        TEXT NOT NULL DEFAULT '',
    verified_amount_halere BIGINT,
    verified_at            TIMESTAMPTZ,
    test_mode              BOOLEAN NOT NULL DEFAULT TRUE,
    redirect_url           TEXT NOT NULL DEFAULT '',
    created_at             TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at             TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_comgate_tx_order_id
    ON polarita_platby.comgate_transakce (order_id, updated_at DESC);
CREATE INDEX IF NOT EXISTS idx_comgate_tx_status
    ON polarita_platby.comgate_transakce (status);

CREATE TABLE IF NOT EXISTS polarita_platby.platba_webhook_log (
    id               BIGSERIAL PRIMARY KEY,
    provider         TEXT NOT NULL DEFAULT 'comgate',
    trans_id         TEXT NOT NULL DEFAULT '',
    order_id         TEXT NOT NULL DEFAULT '',
    http_status      INTEGER NOT NULL,
    outcome          TEXT NOT NULL,
    detail_sanitized TEXT NOT NULL DEFAULT '',
    received_at      TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_platba_webhook_log_received
    ON polarita_platby.platba_webhook_log (received_at DESC);

CREATE SEQUENCE IF NOT EXISTS polarita_platby.seq_danovy_doklad_2026 START 1 INCREMENT 1 NO MINVALUE NO MAXVALUE CACHE 1;

CREATE TABLE IF NOT EXISTS polarita_platby.danovy_doklad (
    id              BIGSERIAL PRIMARY KEY,
    order_id        TEXT NOT NULL UNIQUE,
    doklad_cislo    TEXT NOT NULL UNIQUE,
    trans_id        TEXT NOT NULL DEFAULT '',
    duzp            DATE NOT NULL,
    issued_at       TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    buyer_email     TEXT NOT NULL DEFAULT '',
    subtotal_halere BIGINT NOT NULL CHECK (subtotal_halere >= 0),
    vat_halere      BIGINT NOT NULL CHECK (vat_halere >= 0),
    phe_halere      BIGINT NOT NULL DEFAULT 0 CHECK (phe_halere >= 0),
    total_halere    BIGINT NOT NULL CHECK (total_halere > 0),
    currency        TEXT NOT NULL DEFAULT 'CZK',
    payment_method  TEXT NOT NULL DEFAULT 'comgate',
    items_json      JSONB NOT NULL DEFAULT '[]'::jsonb,
    email_sent_at   TIMESTAMPTZ
);

CREATE INDEX IF NOT EXISTS idx_danovy_doklad_issued
    ON polarita_platby.danovy_doklad (issued_at DESC);

CREATE TABLE IF NOT EXISTS polarita_platby.b2b_aktivacni_kod (
    id               BIGSERIAL PRIMARY KEY,
    order_id         TEXT NOT NULL,
    course_shortname TEXT NOT NULL,
    seat_index       INTEGER NOT NULL CHECK (seat_index >= 1),
    code_hash        TEXT NOT NULL UNIQUE,
    code_prefix      TEXT NOT NULL,
    status           TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'redeemed', 'cancelled')),
    created_at       TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    redeemed_at      TIMESTAMPTZ,
    UNIQUE (order_id, course_shortname, seat_index)
);

CREATE TABLE IF NOT EXISTS polarita_platby.moodle_zapis_fronta (
    id               BIGSERIAL PRIMARY KEY,
    order_id         TEXT NOT NULL,
    course_shortname TEXT NOT NULL,
    trans_id         TEXT NOT NULL DEFAULT '',
    buyer_email      TEXT NOT NULL DEFAULT '',
    quantity         INTEGER NOT NULL CHECK (quantity >= 1),
    mode             TEXT NOT NULL CHECK (mode IN ('b2c', 'b2b')),
    status           TEXT NOT NULL CHECK (status IN ('done', 'retry_pending', 'dead_letter')),
    attempts         INTEGER NOT NULL DEFAULT 0,
    last_error       TEXT NOT NULL DEFAULT '',
    next_retry_at    TIMESTAMPTZ,
    updated_at       TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE (order_id, course_shortname)
);

CREATE INDEX IF NOT EXISTS idx_moodle_zapis_fronta_retry
    ON polarita_platby.moodle_zapis_fronta (status, next_retry_at);

COMMIT;
