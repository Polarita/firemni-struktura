-- Schéma sdílené kognitivní paměti (CoALA: Epizodická + Bi-temporální sémantická + Audit)
-- Databáze: db_memory (vlastník role memory_svc)

CREATE EXTENSION IF NOT EXISTS pgcrypto;
CREATE EXTENSION IF NOT EXISTS pg_trgm;
CREATE EXTENSION IF NOT EXISTS unaccent;
CREATE EXTENSION IF NOT EXISTS vector;
CREATE EXTENSION IF NOT EXISTS "uuid-ossp";

CREATE TABLE IF NOT EXISTS memory_episodes (
    id                UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    source_type       TEXT NOT NULL,
    source_ref        TEXT NOT NULL,
    actor_id          TEXT NOT NULL,
    caller_trust_tier TEXT NOT NULL,
    office_scope      TEXT NOT NULL,
    title             TEXT NOT NULL,
    summary           TEXT NOT NULL,
    payload_json      JSONB NOT NULL DEFAULT '{}'::jsonb,
    linked_issue_id   TEXT,
    occurred_at       TIMESTAMPTZ NOT NULL DEFAULT now(),
    expires_at        TIMESTAMPTZ,
    created_at        TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at        TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (source_type, source_ref)
);

CREATE INDEX IF NOT EXISTS idx_memory_episodes_scope_time
    ON memory_episodes (office_scope, occurred_at DESC);

CREATE INDEX IF NOT EXISTS idx_memory_episodes_source_time
    ON memory_episodes (source_type, occurred_at DESC);

CREATE INDEX IF NOT EXISTS idx_memory_episodes_title_trgm
    ON memory_episodes USING gin (title gin_trgm_ops);

CREATE INDEX IF NOT EXISTS idx_memory_episodes_summary_trgm
    ON memory_episodes USING gin (summary gin_trgm_ops);

CREATE TABLE IF NOT EXISTS memory_facts (
    id                UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    subject           TEXT NOT NULL,
    predicate         TEXT NOT NULL,
    object_value      TEXT NOT NULL,
    office_scope      TEXT NOT NULL,
    trust_tier        TEXT NOT NULL,
    provenance_source TEXT NOT NULL,
    provenance_actor  TEXT NOT NULL,
    valid_from        TIMESTAMPTZ NOT NULL DEFAULT now(),
    valid_to          TIMESTAMPTZ,
    superseded_by     UUID REFERENCES memory_facts(id),
    embedding         vector(384),
    created_at        TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_memory_facts_active
    ON memory_facts (subject, predicate, office_scope)
    WHERE valid_to IS NULL;

CREATE INDEX IF NOT EXISTS idx_memory_facts_scope_valid
    ON memory_facts (office_scope, valid_from DESC)
    WHERE valid_to IS NULL;

CREATE INDEX IF NOT EXISTS idx_memory_facts_subject_trgm
    ON memory_facts USING gin (subject gin_trgm_ops);

CREATE INDEX IF NOT EXISTS idx_memory_facts_object_trgm
    ON memory_facts USING gin (object_value gin_trgm_ops);

CREATE TABLE IF NOT EXISTS memory_audit_log (
    id           BIGSERIAL PRIMARY KEY,
    ts           TIMESTAMPTZ NOT NULL DEFAULT now(),
    actor_id     TEXT NOT NULL,
    office_scope TEXT NOT NULL,
    action       TEXT NOT NULL,
    allowed      BOOLEAN NOT NULL,
    reason       TEXT
);

CREATE INDEX IF NOT EXISTS idx_memory_audit_ts
    ON memory_audit_log (ts DESC);
