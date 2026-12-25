-- Migrace 001: Schéma polarita_finance pro Fio banka Read-Only API sync a deterministické párování (POL-295 / POL-372)
-- Idempotentní a bezpečná proti opakovanému spuštění; rollback viz 001_fio_ro_sync_and_pairing.rollback.sql

BEGIN;

CREATE SCHEMA IF NOT EXISTS polarita_finance;

CREATE TABLE IF NOT EXISTS polarita_finance.fio_pohyb (
    id BIGSERIAL PRIMARY KEY,
    fio_tx_id TEXT NOT NULL UNIQUE,
    account_number TEXT NOT NULL,
    tx_date DATE NOT NULL,
    amount_czk NUMERIC(14,2) NOT NULL,
    currency TEXT NOT NULL DEFAULT 'CZK',
    direction TEXT NOT NULL CHECK (direction IN ('INCOMING', 'OUTGOING', 'ZERO')),
    vs TEXT NOT NULL DEFAULT '',
    ks TEXT NOT NULL DEFAULT '',
    ss TEXT NOT NULL DEFAULT '',
    counterparty_masked TEXT NOT NULL DEFAULT '',
    message_sanitized TEXT NOT NULL DEFAULT '',
    pairing_status TEXT NOT NULL CHECK (
        pairing_status IN (
            'EXACT_VS_AMOUNT',
            'ROUNDING_MATCH',
            'PARTIAL_PAYMENT',
            'OVERPAYMENT',
            'MEDUSA_MOODLE_PAIRED',
            'OUTGOING',
            'ZERO_IGNORED',
            'UNMATCHED',
            'CONFLICT_REVIEW'
        )
    ),
    matched_target_type TEXT NOT NULL DEFAULT 'none',
    matched_target_id TEXT NOT NULL DEFAULT '',
    rounding_diff_czk NUMERIC(14,2) NOT NULL DEFAULT 0.00 CHECK (rounding_diff_czk BETWEEN -1.00 AND 1.00),
    overpayment_czk NUMERIC(14,2) NOT NULL DEFAULT 0.00 CHECK (overpayment_czk >= 0.00),
    moodle_enrolment_status TEXT NOT NULL DEFAULT 'not_applicable',
    manual_review_required BOOLEAN NOT NULL DEFAULT FALSE,
    synced_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_fio_pohyb_tx_date
    ON polarita_finance.fio_pohyb (tx_date DESC);

CREATE INDEX IF NOT EXISTS idx_fio_pohyb_vs
    ON polarita_finance.fio_pohyb (vs)
    WHERE vs <> '';

CREATE INDEX IF NOT EXISTS idx_fio_pohyb_pairing_status
    ON polarita_finance.fio_pohyb (pairing_status);

CREATE TABLE IF NOT EXISTS polarita_finance.fio_sync_beh (
    run_id UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    started_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    finished_at TIMESTAMPTZ,
    mode TEXT NOT NULL,
    http_status INTEGER,
    closing_balance_czk NUMERIC(14,2),
    tx_fetched INTEGER NOT NULL DEFAULT 0,
    tx_new INTEGER NOT NULL DEFAULT 0,
    tx_paired INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL,
    error_sanitized TEXT NOT NULL DEFAULT ''
);

CREATE INDEX IF NOT EXISTS idx_fio_sync_beh_started
    ON polarita_finance.fio_sync_beh (started_at DESC);

COMMIT;
