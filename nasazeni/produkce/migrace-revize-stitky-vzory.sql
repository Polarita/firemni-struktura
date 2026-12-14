-- Polarita s.r.o. — Idempotentní migrace pro oddělení historických instalačních vzorů
-- z 11. 12. 2026 (2x pwa_protokol bez cest k PDF, 2x dilna_overeni se stavem SIGNED)
-- od ostrých provozních dat a statistik.

BEGIN;

ALTER TABLE polarita_vlna34.pwa_protokol
    ADD COLUMN IF NOT EXISTS is_sample BOOLEAN NOT NULL DEFAULT FALSE,
    ADD COLUMN IF NOT EXISTS rezim TEXT NOT NULL DEFAULT 'OSTRY';

DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint WHERE conname = 'chk_pwa_protokol_rezim'
    ) THEN
        ALTER TABLE polarita_vlna34.pwa_protokol
            ADD CONSTRAINT chk_pwa_protokol_rezim
            CHECK (rezim IN ('OSTRY', 'VZOR', 'CVICNY'));
    END IF;
END $$;

ALTER TABLE polarita_vlna34.dilna_overeni
    ADD COLUMN IF NOT EXISTS is_sample BOOLEAN NOT NULL DEFAULT FALSE,
    ADD COLUMN IF NOT EXISTS rezim TEXT NOT NULL DEFAULT 'OSTRY';

DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint WHERE conname = 'chk_dilna_overeni_rezim'
    ) THEN
        ALTER TABLE polarita_vlna34.dilna_overeni
            ADD CONSTRAINT chk_dilna_overeni_rezim
            CHECK (rezim IN ('OSTRY', 'VZOR', 'CVICNY'));
    END IF;
END $$;

-- 1. Označení obou historických instalačních mobilních protokolů (SYNCED bez cest k PDF)
UPDATE polarita_vlna34.pwa_protokol
SET
    is_sample = TRUE,
    rezim = 'VZOR',
    payload = COALESCE(payload, '{}'::jsonb) || jsonb_build_object(
        'is_sample', TRUE,
        'rezim', 'VZOR',
        'sample_origin', 'install-seed-2026-12-11'
    )
WHERE idempotency_key IN ('idem-pol-2026-00101-rev1', 'idem-pol-2026-00413-rev1')
  AND COALESCE(pdf_path, '') = '';

-- 2. Označení obou historických instalačních dílenských ověření (SIGNED ze seedu)
UPDATE polarita_vlna34.dilna_overeni
SET
    is_sample = TRUE,
    rezim = 'VZOR',
    payload_json = COALESCE(payload_json, '{}'::jsonb) || jsonb_build_object(
        'is_sample', TRUE,
        'rezim', 'VZOR',
        'sample_origin', 'install-seed-2026-12-11'
    )
WHERE verification_id IN ('VER-2026-001', 'VER-2026-002')
  AND protocol_sha256 IN (
      'c3d4e5f6a7b82930415c6d7e8f90123456789abcdef0123456789abcdef3456',
      'd4e5f6a7b8c93041526d7e8f90123456789abcdef0123456789abcdef7890ab'
  );

-- 3. Živé provozní pohledy čistě bez instalačních vzorů a cvičných záznamů
CREATE OR REPLACE VIEW polarita_vlna34.v_pwa_protokol_ostry AS
SELECT *
FROM polarita_vlna34.pwa_protokol
WHERE NOT is_sample
  AND NOT is_practice
  AND rezim = 'OSTRY';

CREATE OR REPLACE VIEW polarita_vlna34.v_dilna_overeni_ostre AS
SELECT *
FROM polarita_vlna34.dilna_overeni
WHERE NOT is_sample
  AND rezim = 'OSTRY';

COMMIT;
