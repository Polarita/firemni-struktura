-- Polarita s.r.o. (Polarita-5.7) — Vlna 3 + Vlna 4 produkční PostgreSQL schéma (db_erp_lhutnik)
-- Idempotentní DDL + seedovací data pro živý webový portál (`polarita_vlna34_portal.py`).

CREATE SCHEMA IF NOT EXISTS polarita_vlna34;

-- 1. M-13: Terénní offline PWA — synchronizované revizní a servisní protokoly
CREATE TABLE IF NOT EXISTS polarita_vlna34.pwa_protokol (
    idempotency_key       TEXT PRIMARY KEY,
    spis_id               TEXT NOT NULL,
    protocol_id           TEXT NOT NULL,
    dispatch_type         TEXT NOT NULL,
    technician_id         TEXT NOT NULL,
    meter_evidencni_cislo TEXT NOT NULL,
    photos_count          INTEGER NOT NULL DEFAULT 0,
    protocol_sha256       TEXT NOT NULL,
    pdf_path              TEXT NOT NULL DEFAULT '',
    status                TEXT NOT NULL DEFAULT 'SYNCED',
    is_practice           BOOLEAN NOT NULL DEFAULT FALSE,
    payload               JSONB NOT NULL DEFAULT '{}'::jsonb,
    created_at            TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
ALTER TABLE polarita_vlna34.pwa_protokol
    ADD COLUMN IF NOT EXISTS pdf_path TEXT NOT NULL DEFAULT '',
    ADD COLUMN IF NOT EXISTS is_practice BOOLEAN NOT NULL DEFAULT FALSE;
CREATE INDEX IF NOT EXISTS idx_pwa_protokol_spis ON polarita_vlna34.pwa_protokol (spis_id);

CREATE TABLE IF NOT EXISTS polarita_vlna34.terenni_vyjezd (
    dispatch_id    TEXT PRIMARY KEY,
    spis_id        TEXT NOT NULL,
    dispatch_type  TEXT NOT NULL,
    technician_id  TEXT NOT NULL,
    scheduled_date DATE NOT NULL,
    object_name    TEXT NOT NULL,
    meter_code     TEXT NOT NULL DEFAULT '',
    status         TEXT NOT NULL DEFAULT 'PLANNED',
    notes          TEXT NOT NULL DEFAULT '',
    created_at     TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS idx_terenni_vyjezd_tech
    ON polarita_vlna34.terenni_vyjezd (technician_id, scheduled_date ASC);

-- 2. M-14: Sklad ve vozidle (VAN-01) a pohyby na zakázku
CREATE TABLE IF NOT EXISTS polarita_vlna34.van_sklad (
    van_code       TEXT NOT NULL,
    sku            TEXT NOT NULL,
    gtin           TEXT NOT NULL DEFAULT '',
    lot            TEXT NOT NULL DEFAULT '',
    name           TEXT NOT NULL,
    unit           TEXT NOT NULL DEFAULT 'ks',
    qty            NUMERIC(12,3) NOT NULL DEFAULT 0,
    unit_cost_czk  NUMERIC(12,2) NOT NULL DEFAULT 0,
    is_cable_drum  BOOLEAN NOT NULL DEFAULT FALSE,
    remaining_mm   INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (van_code, sku)
);

CREATE TABLE IF NOT EXISTS polarita_vlna34.van_pohyb (
    id             BIGSERIAL PRIMARY KEY,
    van_code       TEXT NOT NULL,
    spis_id        TEXT NOT NULL,
    sku            TEXT NOT NULL,
    qty            NUMERIC(12,3) NOT NULL DEFAULT 0,
    length_mm      INTEGER NOT NULL DEFAULT 0,
    batch_cost_czk NUMERIC(12,2) NOT NULL DEFAULT 0,
    issued_by      TEXT NOT NULL DEFAULT '',
    created_at     TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS idx_van_pohyb_spis ON polarita_vlna34.van_pohyb (spis_id, created_at DESC);

-- 3. M-14: Dílenský terminál S4 + půjčovna měřidel
CREATE SEQUENCE IF NOT EXISTS polarita_vlna34.dilna_overeni_seq START WITH 1001;

CREATE TABLE IF NOT EXISTS polarita_vlna34.dilna_zpusobilost (
    person_no       INTEGER PRIMARY KEY,
    certificate_no  TEXT NOT NULL,
    scope           TEXT NOT NULL DEFAULT 'dilna_s4',
    valid_until     DATE NOT NULL,
    active          BOOLEAN NOT NULL DEFAULT TRUE,
    granted_by      TEXT NOT NULL DEFAULT '1001',
    created_at      TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS polarita_vlna34.dilna_overeni (
    verification_id    TEXT PRIMARY KEY,
    spis_id            TEXT NOT NULL,
    switchboard_sn     TEXT NOT NULL,
    points_checked     INTEGER NOT NULL DEFAULT 0,
    verdict            TEXT NOT NULL DEFAULT 'PASSED',
    protocol_sha256    TEXT NOT NULL,
    declaration_status TEXT NOT NULL DEFAULT 'DRAFT',
    verifier_id        TEXT NOT NULL DEFAULT '',
    instrument_code    TEXT NOT NULL DEFAULT '',
    payload_json       JSONB NOT NULL DEFAULT '{}'::jsonb,
    created_at         TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
ALTER TABLE polarita_vlna34.dilna_overeni
    ADD COLUMN IF NOT EXISTS verifier_id TEXT NOT NULL DEFAULT '',
    ADD COLUMN IF NOT EXISTS instrument_code TEXT NOT NULL DEFAULT '',
    ADD COLUMN IF NOT EXISTS payload_json JSONB NOT NULL DEFAULT '{}'::jsonb;

CREATE EXTENSION IF NOT EXISTS btree_gist;

CREATE TABLE IF NOT EXISTS polarita_vlna34.pujcovna_rezervace (
    reservation_id  TEXT PRIMARY KEY,
    asset_code      TEXT NOT NULL,
    tenant_name     TEXT NOT NULL,
    date_from       DATE NOT NULL,
    date_to         DATE NOT NULL,
    status          TEXT NOT NULL DEFAULT 'ACTIVE',
    handover_sha256 TEXT NOT NULL DEFAULT '',
    created_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    CHECK (date_to > date_from)
);
DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint WHERE conname = 'excl_pujcovna_rezervace_no_overlap'
    ) THEN
        ALTER TABLE polarita_vlna34.pujcovna_rezervace
            ADD CONSTRAINT excl_pujcovna_rezervace_no_overlap
            EXCLUDE USING gist (
                asset_code WITH =,
                daterange(date_from, date_to, '[)') WITH &&
            ) WHERE (status IN ('ACTIVE', 'CONFIRMED', 'HELD'));
    END IF;
END $$;

-- 4. M-15: SVJ klientský portál — digitální kniha objektu, ACL oprávnění a požadavky
CREATE TABLE IF NOT EXISTS polarita_vlna34.svj_opravneni (
    user_email   TEXT NOT NULL,
    org_id       TEXT NOT NULL,
    building_id  TEXT NOT NULL,
    role         TEXT NOT NULL DEFAULT 'svj-vybor',
    created_at   TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (user_email, org_id, building_id)
);

CREATE TABLE IF NOT EXISTS polarita_vlna34.svj_pozadavek (
    request_id   TEXT PRIMARY KEY,
    building_id  TEXT NOT NULL,
    org_id       TEXT NOT NULL,
    spis_id      TEXT NOT NULL DEFAULT '',
    title        TEXT NOT NULL,
    description  TEXT NOT NULL,
    priority     TEXT NOT NULL DEFAULT 'NORMAL',
    status       TEXT NOT NULL DEFAULT 'NEW',
    created_by   TEXT NOT NULL DEFAULT '',
    created_at   TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS idx_svj_pozadavek_bld ON polarita_vlna34.svj_pozadavek (building_id, created_at DESC);

-- 5. M-16: Jednoklikové potvrzení termínu + S3 výběr nabídky
CREATE TABLE IF NOT EXISTS polarita_vlna34.jednoklik_token (
    token_id        TEXT PRIMARY KEY,
    spis_id         TEXT NOT NULL,
    building_id     TEXT NOT NULL,
    scheduled_term  TEXT NOT NULL,
    token_value     TEXT NOT NULL UNIQUE,
    status          TEXT NOT NULL DEFAULT 'ACTIVE',
    confirmed_ip    TEXT NOT NULL DEFAULT '',
    evidence_sha256 TEXT NOT NULL DEFAULT '',
    expires_at      TIMESTAMPTZ NOT NULL,
    used_at         TIMESTAMPTZ
);

CREATE TABLE IF NOT EXISTS polarita_vlna34.nabidka_vyber (
    selection_id     TEXT PRIMARY KEY,
    idempotency_key  TEXT NOT NULL DEFAULT '',
    spis_id          TEXT NOT NULL,
    client_name      TEXT NOT NULL,
    variant_code     TEXT NOT NULL,
    monthly_czk      NUMERIC(12,2) NOT NULL DEFAULT 0,
    contact_name     TEXT NOT NULL,
    contact_email    TEXT NOT NULL,
    decisions_ref    TEXT NOT NULL DEFAULT '',
    handover_status  TEXT NOT NULL DEFAULT 'PENDING',
    esign_state      TEXT NOT NULL DEFAULT 'WAITING_CLIENT',
    created_at       TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
ALTER TABLE polarita_vlna34.nabidka_vyber
    ADD COLUMN IF NOT EXISTS idempotency_key TEXT NOT NULL DEFAULT '',
    ADD COLUMN IF NOT EXISTS handover_status TEXT NOT NULL DEFAULT 'DELIVERED';

CREATE TABLE IF NOT EXISTS polarita_vlna34.decisions_navrh (
    decision_id     TEXT PRIMARY KEY,
    idempotency_key TEXT NOT NULL UNIQUE,
    proposal_type   TEXT NOT NULL,
    spis_id         TEXT NOT NULL,
    status          TEXT NOT NULL DEFAULT 'pending',
    payload_json    JSONB NOT NULL DEFAULT '{}'::jsonb,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS idx_decisions_navrh_spis
    ON polarita_vlna34.decisions_navrh (spis_id, created_at DESC);

-- 6. M-19: Přijaté faktury OCR, ADIS/4-eyes schvalování a ISDOC XML předávka
CREATE TABLE IF NOT EXISTS polarita_vlna34.prijata_faktura_ocr (
    invoice_id                TEXT PRIMARY KEY,
    dodavatel_ico             TEXT NOT NULL,
    dodavatel_nazev           TEXT NOT NULL,
    cislo_faktury             TEXT NOT NULL,
    odberatel_ico             TEXT NOT NULL,
    odberatel_dic             TEXT NOT NULL,
    odberatel_psc             TEXT NOT NULL,
    celkem_bez_dph            NUMERIC(12,2) NOT NULL,
    celkem_s_dph              NUMERIC(12,2) NOT NULL,
    adis_status               TEXT NOT NULL DEFAULT 'OK',
    substantive_status        TEXT NOT NULL DEFAULT 'ceka_na_schvaleni',
    liquidity_status          TEXT NOT NULL DEFAULT 'ceka_na_schvaleni',
    uol_xml_sha256            TEXT NOT NULL DEFAULT '',
    decisions_ref             TEXT NOT NULL DEFAULT '',
    payload_json              JSONB NOT NULL DEFAULT '{}'::jsonb,
    substantive_actor         TEXT NOT NULL DEFAULT '',
    substantive_at            TIMESTAMPTZ,
    substantive_decisions_ref TEXT NOT NULL DEFAULT '',
    liquidity_actor           TEXT NOT NULL DEFAULT '',
    liquidity_at              TIMESTAMPTZ,
    liquidity_decisions_ref   TEXT NOT NULL DEFAULT '',
    created_at                TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
ALTER TABLE polarita_vlna34.prijata_faktura_ocr
    ADD COLUMN IF NOT EXISTS payload_json JSONB NOT NULL DEFAULT '{}'::jsonb,
    ADD COLUMN IF NOT EXISTS substantive_actor TEXT NOT NULL DEFAULT '',
    ADD COLUMN IF NOT EXISTS substantive_at TIMESTAMPTZ,
    ADD COLUMN IF NOT EXISTS substantive_decisions_ref TEXT NOT NULL DEFAULT '',
    ADD COLUMN IF NOT EXISTS liquidity_actor TEXT NOT NULL DEFAULT '',
    ADD COLUMN IF NOT EXISTS liquidity_at TIMESTAMPTZ,
    ADD COLUMN IF NOT EXISTS liquidity_decisions_ref TEXT NOT NULL DEFAULT '',
    ADD COLUMN IF NOT EXISTS currency TEXT NOT NULL DEFAULT 'CZK',
    ADD COLUMN IF NOT EXISTS fx_rate_czk NUMERIC(12,6),
    ADD COLUMN IF NOT EXISTS uhrazeno BOOLEAN NOT NULL DEFAULT FALSE,
    ADD COLUMN IF NOT EXISTS paid_at TIMESTAMPTZ,
    ADD COLUMN IF NOT EXISTS payment_status TEXT NOT NULL DEFAULT 'UNPAID',
    ADD COLUMN IF NOT EXISTS adis_checked_at_utc TIMESTAMPTZ,
    ADD COLUMN IF NOT EXISTS adis_source TEXT NOT NULL DEFAULT '';

CREATE TABLE IF NOT EXISTS polarita_vlna34.ocr_rozhodnuti (
    decision_id   TEXT PRIMARY KEY,
    invoice_id    TEXT NOT NULL,
    step          TEXT NOT NULL,
    decision      TEXT NOT NULL,
    actor_id      TEXT NOT NULL,
    note          TEXT NOT NULL DEFAULT '',
    created_at    TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS idx_ocr_rozhodnuti_inv
    ON polarita_vlna34.ocr_rozhodnuti (invoice_id, created_at DESC);

-- 7. M-20: 4-osé sledování spisů (obchodní, technická, fakturační, revizní/záruční) a účetní zdroje cash-flow
CREATE TABLE IF NOT EXISTS polarita_vlna34.ucetni_zustatek (
    id               BIGSERIAL PRIMARY KEY,
    balance_czk      NUMERIC(12,2) NOT NULL,
    min_reserve_czk  NUMERIC(12,2) NOT NULL DEFAULT 250000.00,
    source_name      TEXT NOT NULL,
    as_of            TIMESTAMPTZ NOT NULL,
    verified         BOOLEAN NOT NULL DEFAULT TRUE,
    created_at       TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS idx_ucetni_zustatek_as_of
    ON polarita_vlna34.ucetni_zustatek (as_of DESC, id DESC);

CREATE TABLE IF NOT EXISTS polarita_vlna34.vydana_faktura (
    invoice_id   TEXT PRIMARY KEY,
    spis_id      TEXT NOT NULL,
    client_name  TEXT NOT NULL,
    due_date     DATE NOT NULL,
    amount_czk   NUMERIC(12,2) NOT NULL,
    paid_czk     NUMERIC(12,2) NOT NULL DEFAULT 0,
    status       TEXT NOT NULL DEFAULT 'vystavena',
    updated_at   TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS idx_vydana_faktura_due
    ON polarita_vlna34.vydana_faktura (due_date ASC);

CREATE TABLE IF NOT EXISTS polarita_vlna34.spis_ctyri_osy (
    spis_id            TEXT PRIMARY KEY,
    klient_nazev       TEXT NOT NULL,
    obchodni           TEXT NOT NULL,
    technicka          TEXT NOT NULL,
    fakturacni         TEXT NOT NULL,
    revizni_zarucni    TEXT NOT NULL,
    contract_value_czk NUMERIC(12,2) NOT NULL DEFAULT 0,
    billed_amount_czk  NUMERIC(12,2) NOT NULL DEFAULT 0,
    updated_at         TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- 8. M-21: Verzovaný BOM rozváděčů + CE pas
CREATE TABLE IF NOT EXISTS polarita_vlna34.bom_verze (
    bom_id             TEXT NOT NULL,
    version_no         INTEGER NOT NULL,
    spis_id            TEXT NOT NULL,
    switchboard_sn     TEXT NOT NULL,
    change_reason      TEXT NOT NULL,
    total_cost_czk     NUMERIC(12,2) NOT NULL DEFAULT 0,
    snapshot_sha256    TEXT NOT NULL,
    components         JSONB NOT NULL DEFAULT '[]'::jsonb,
    ce_passport_sha256 TEXT NOT NULL DEFAULT '',
    created_at         TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (bom_id, version_no)
);

-- 9. M-22: Školení Akademie — autoritativní termíny, kapacita a FIFO čekací listina
CREATE TABLE IF NOT EXISTS polarita_vlna34.skoleni_terminy (
    term_id          TEXT PRIMARY KEY,
    external_uid     TEXT NOT NULL UNIQUE,
    term_code        TEXT NOT NULL UNIQUE,
    course_code      TEXT NOT NULL,
    course_name      TEXT NOT NULL,
    exam_date        TEXT NOT NULL,
    start_time       TEXT NOT NULL,
    timezone_name    TEXT NOT NULL DEFAULT 'Europe/Prague',
    start_iso        TEXT NOT NULL,
    duration_minutes INTEGER NOT NULL DEFAULT 180,
    capacity         INTEGER NOT NULL DEFAULT 12,
    room             TEXT NOT NULL,
    status           TEXT NOT NULL DEFAULT 'ACTIVE',
    term_version     TEXT NOT NULL DEFAULT '',
    cancel_reason    TEXT NOT NULL DEFAULT '',
    cancelled_at     TIMESTAMPTZ,
    updated_at       TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
ALTER TABLE polarita_vlna34.skoleni_terminy
    ADD COLUMN IF NOT EXISTS cancelled_at TIMESTAMPTZ,
    ADD COLUMN IF NOT EXISTS term_version TEXT NOT NULL DEFAULT '';
CREATE UNIQUE INDEX IF NOT EXISTS skoleni_terminy_active_course_slot_uidx
    ON polarita_vlna34.skoleni_terminy (course_code, exam_date, start_time)
    WHERE status = 'ACTIVE';

CREATE TABLE IF NOT EXISTS polarita_vlna34.skoleni_waitlist (
    id                BIGSERIAL PRIMARY KEY,
    term_id           TEXT NOT NULL DEFAULT '',
    term_version      TEXT NOT NULL DEFAULT '',
    term_code         TEXT NOT NULL,
    course_code       TEXT NOT NULL DEFAULT '',
    course_name       TEXT NOT NULL,
    capacity          INTEGER NOT NULL,
    participant_email TEXT NOT NULL,
    participant_name  TEXT NOT NULL,
    status            TEXT NOT NULL DEFAULT 'CONFIRMED',
    cancelled_at      TIMESTAMPTZ,
    cancel_reason     TEXT NOT NULL DEFAULT '',
    created_at        TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE (term_code, participant_email)
);
ALTER TABLE polarita_vlna34.skoleni_waitlist
    ADD COLUMN IF NOT EXISTS term_id TEXT NOT NULL DEFAULT '',
    ADD COLUMN IF NOT EXISTS term_version TEXT NOT NULL DEFAULT '',
    ADD COLUMN IF NOT EXISTS course_code TEXT NOT NULL DEFAULT '',
    ADD COLUMN IF NOT EXISTS cancelled_at TIMESTAMPTZ,
    ADD COLUMN IF NOT EXISTS cancel_reason TEXT NOT NULL DEFAULT '';

CREATE OR REPLACE FUNCTION polarita_vlna34.fn_guard_waitlist_active_term()
RETURNS TRIGGER AS $$
DECLARE
    v_term_status TEXT;
BEGIN
    IF upper(COALESCE(NEW.status, '')) IN ('CONFIRMED', 'OFFERED', 'WAITLISTED', 'POTVRZENO', 'CEKACI_LISTINA', 'REZERVOVANO') THEN
        IF COALESCE(NEW.term_id, '') <> '' THEN
            SELECT t.status INTO v_term_status
            FROM polarita_vlna34.skoleni_terminy t
            WHERE t.term_id = NEW.term_id
            LIMIT 1
            FOR SHARE;
            IF NOT FOUND THEN
                RAISE EXCEPTION 'Termín % (term_id=%) nebyl nalezen v autoritativním rozpisu.',
                    NEW.term_code, NEW.term_id USING ERRCODE = 'check_violation';
            END IF;
            IF upper(COALESCE(v_term_status, '')) NOT IN ('ACTIVE', 'AKTIVNI') THEN
                RAISE EXCEPTION 'Termín % je ve stavu % — nelze rezervovat ani povýšit účastníka na zrušený/uzavřený termín.',
                    NEW.term_code, v_term_status USING ERRCODE = 'check_violation';
            END IF;
        ELSE
            IF COALESCE(NEW.term_code, '') ~* '^(E2A|VED|EXAM|TERM-E2A-EL|TERM-E2A-VED)-'
               OR upper(COALESCE(NEW.course_code, '')) IN ('AKAD-E2A-ELEKTRO', 'AKAD-E2A-VEDOUCI') THEN
                RAISE EXCEPTION 'Rezervace zkouškového termínu % vyžaduje platnou vazbu term_id.',
                    NEW.term_code USING ERRCODE = 'check_violation';
            END IF;
            SELECT t.status INTO v_term_status
            FROM polarita_vlna34.skoleni_terminy t
            WHERE t.term_code = NEW.term_code
            LIMIT 1
            FOR SHARE;
            IF FOUND AND upper(COALESCE(v_term_status, '')) NOT IN ('ACTIVE', 'AKTIVNI') THEN
                RAISE EXCEPTION 'Termín % je ve stavu % — nelze rezervovat ani povýšit účastníka na zrušený/uzavřený termín.',
                    NEW.term_code, v_term_status USING ERRCODE = 'check_violation';
            END IF;
        END IF;
    END IF;
    RETURN NEW;
END;
$$ LANGUAGE plpgsql;

DROP TRIGGER IF EXISTS trg_guard_waitlist_active_term ON polarita_vlna34.skoleni_waitlist;
CREATE TRIGGER trg_guard_waitlist_active_term
    BEFORE INSERT OR UPDATE OF status, term_id, term_code ON polarita_vlna34.skoleni_waitlist
    FOR EACH ROW
    EXECUTE FUNCTION polarita_vlna34.fn_guard_waitlist_active_term();

CREATE OR REPLACE FUNCTION polarita_vlna34.fn_cascade_cancel_term_waitlist()
RETURNS TRIGGER AS $$
BEGIN
    IF upper(COALESCE(NEW.status, '')) NOT IN ('ACTIVE', 'AKTIVNI')
       AND upper(COALESCE(OLD.status, 'ACTIVE')) IN ('ACTIVE', 'AKTIVNI') THEN
        UPDATE polarita_vlna34.skoleni_waitlist w
        SET
            status = 'zruseno_terminem',
            cancelled_at = COALESCE(w.cancelled_at, NOW()),
            cancel_reason = CASE
                WHEN COALESCE(w.cancel_reason, '') = '' THEN COALESCE(NULLIF(NEW.cancel_reason, ''), 'Zrušen termín zkoušky')
                ELSE w.cancel_reason
            END
        WHERE ((COALESCE(w.term_id, '') <> '' AND w.term_id = NEW.term_id) OR w.term_code = NEW.term_code)
          AND upper(COALESCE(w.status, '')) IN ('CONFIRMED', 'OFFERED', 'WAITLISTED', 'POTVRZENO', 'CEKACI_LISTINA', 'REZERVOVANO');
    END IF;
    RETURN NEW;
END;
$$ LANGUAGE plpgsql;

DROP TRIGGER IF EXISTS trg_cascade_cancel_term_waitlist ON polarita_vlna34.skoleni_terminy;
CREATE TRIGGER trg_cascade_cancel_term_waitlist
    AFTER UPDATE OF status ON polarita_vlna34.skoleni_terminy
    FOR EACH ROW
    EXECUTE FUNCTION polarita_vlna34.fn_cascade_cancel_term_waitlist();

-- =============================================================================
-- Idempotentní seedování živých dat Polarita s.r.o.
-- =============================================================================

INSERT INTO polarita_vlna34.pwa_protokol (
    idempotency_key, spis_id, protocol_id, dispatch_type, technician_id,
    meter_evidencni_cislo, photos_count, protocol_sha256, status, payload
) VALUES
    (
        'idem-pol-2026-00101-rev1',
        'POL-2026-00101',
        'PROT-2026-00101',
        'revize_ez',
        '3403',
        'MER-E2A-001',
        5,
        'a1f2c3d4e5f60718293a4b5c6d7e8f90123456789abcdef0123456789abcdef0',
        'SYNCED',
        '{"object_name":"SVJ Sluneční 14 — hlavní rozvodna","verdict":"BEZ_ZAVAD","offline_dictation":true}'::jsonb
    ),
    (
        'idem-pol-2026-00413-rev1',
        'POL-2026-00413',
        'PROT-2026-00413',
        'revize_ez',
        '3403',
        'MER-E2A-001',
        4,
        'b2e3d4c5f6a71829304b5c6d7e8f90123456789abcdef0123456789abcdef12',
        'SYNCED',
        '{"object_name":"SVJ Lipová 8 — podružný rozváděč R2","verdict":"BEZ_ZAVAD","offline_dictation":false}'::jsonb
    )
ON CONFLICT (idempotency_key) DO NOTHING;

INSERT INTO polarita_vlna34.terenni_vyjezd (
    dispatch_id, spis_id, dispatch_type, technician_id, scheduled_date, object_name, meter_code, status, notes
) VALUES
    ('VYJ-2026-001', 'POL-2026-00101', 'revize_ez', '3403', CURRENT_DATE, 'SVJ Sluneční 14 — hlavní rozvodna', 'MER-E2A-001', 'PLANNED', 'Pravidelná revize společné rozvodny'),
    ('VYJ-2026-002', 'POL-2026-00413', 'revize_ez', '3403', CURRENT_DATE, 'SVJ Lipová 8 — podružný rozváděč R2', 'MER-E2A-001', 'PLANNED', 'Kontrola podružného rozváděče'),
    ('VYJ-2026-003', 'POL-2026-00103', 'montaz_rozvadece', '3404', CURRENT_DATE, 'Bytový dům Květnová 4 — hlavní rozváděč', 'MER-E2A-001', 'PLANNED', 'Osazení nového rozváděče')
ON CONFLICT (dispatch_id) DO NOTHING;

INSERT INTO polarita_vlna34.dilna_zpusobilost (
    person_no, certificate_no, scope, valid_until, active, granted_by
) VALUES
    (1001, 'NV194-2026-1001', 'dilna_s4', '2028-12-31', TRUE, '1001'),
    (3403, 'NV194-2026-3403', 'dilna_s4', '2028-12-31', TRUE, '1001')
ON CONFLICT (person_no) DO NOTHING;

INSERT INTO polarita_vlna34.van_sklad (
    van_code, sku, gtin, lot, name, unit, qty, unit_cost_czk, is_cable_drum, remaining_mm
) VALUES
    ('VAN-01', 'CYKY-J-3X25', '08594001112223', 'LOT-2026-K01', 'Kabel CYKY-J 3x2,5 (buben 50 m)', 'm', 50.000, 24.50, TRUE, 50000),
    ('VAN-01', 'CYKY-J-5X6',  '08594001113339', 'LOT-2026-K02', 'Kabel CYKY-J 5x6 (buben 35 m)',   'm', 35.000, 78.00, TRUE, 35000),
    ('VAN-01', 'JISTIC-B16-1P', '08594005551119', 'LOT-2026-J16', 'Jistič OEZ B16/1 10kA',         'ks', 24.000, 165.00, FALSE, 0),
    ('VAN-01', 'CHRANIC-40A-30MA', '08594005552222', 'LOT-2026-RCD', 'Proudový chránič 4P 40A/30mA typ A', 'ks', 6.000, 890.00, FALSE, 0),
    ('VAN-01', 'SVORKA-EKV-10', '08594005553335', 'LOT-2026-SV', 'Ekvipotenciální svorkovnice EPS', 'ks', 12.000, 145.00, FALSE, 0)
ON CONFLICT (van_code, sku) DO NOTHING;

INSERT INTO polarita_vlna34.van_pohyb (
    van_code, spis_id, sku, qty, length_mm, batch_cost_czk, issued_by
)
SELECT 'VAN-01', 'POL-2026-00101', 'JISTIC-B16-1P', 4.000, 0, 660.00, '3403'
WHERE NOT EXISTS (
    SELECT 1 FROM polarita_vlna34.van_pohyb
    WHERE van_code = 'VAN-01' AND spis_id = 'POL-2026-00101' AND sku = 'JISTIC-B16-1P'
);

INSERT INTO polarita_vlna34.dilna_overeni (
    verification_id, spis_id, switchboard_sn, points_checked, verdict, protocol_sha256, declaration_status
) VALUES
    ('VER-2026-001', 'POL-2026-00101', 'RH-2026-021', 9, 'PASSED', 'c3d4e5f6a7b82930415c6d7e8f90123456789abcdef0123456789abcdef3456', 'SIGNED'),
    ('VER-2026-002', 'POL-2026-00102', 'RH-2026-022', 9, 'PASSED', 'd4e5f6a7b8c93041526d7e8f90123456789abcdef0123456789abcdef7890ab', 'SIGNED')
ON CONFLICT (verification_id) DO NOTHING;

INSERT INTO polarita_vlna34.pujcovna_rezervace (
    reservation_id, asset_code, tenant_name, date_from, date_to, status, handover_sha256
) VALUES
    ('RES-2026-001', 'MER-E2A-001', 'Elektro Novák s.r.o.', CURRENT_DATE, CURRENT_DATE + 3, 'ACTIVE', 'e5f6a7b8c9d04152637e8f90123456789abcdef0123456789abcdef11223344'),
    ('RES-2026-002', 'MER-E2A-002', 'SVJ Sluneční 14', CURRENT_DATE - 10, CURRENT_DATE - 7, 'RETURNED', 'f6a7b8c9d0e15263748f90123456789abcdef0123456789abcdef55667788')
ON CONFLICT (reservation_id) DO NOTHING;

INSERT INTO polarita_vlna34.svj_opravneni (
    user_email, org_id, building_id, role
) VALUES
    ('vybor@slunecni14.example', 'ORG-SVJ-SLUNECNI', 'BLD-SLUNECNI-14', 'svj-vybor'),
    ('spravce@lipova8.example',  'ORG-SVJ-LIPOVA',   'BLD-LIPOVA-8',    'spravce-objektu')
ON CONFLICT (user_email, org_id, building_id) DO NOTHING;

INSERT INTO polarita_vlna34.svj_pozadavek (
    request_id, building_id, org_id, spis_id, title, description, priority, status, created_by
) VALUES
    ('REQ-2026-001', 'BLD-SLUNECNI-14', 'ORG-SVJ-SLUNECNI', 'POL-2026-00101', 'Pravidelná revize společné rozvodny', 'Požadavek výboru SVJ na termín revize hlavního rozváděče RH-2026-021.', 'NORMAL', 'NEW', 'vybor@slunecni14.example'),
    ('REQ-2026-002', 'BLD-LIPOVA-8',    'ORG-SVJ-LIPOVA',   'POL-2026-00102', 'Kontrola nouzového osvětlení schodiště', 'Nefunkční svítidlo ve 3. NP u výtahu.', 'HIGH', 'IN_PROGRESS', 'spravce@lipova8.example')
ON CONFLICT (request_id) DO NOTHING;

INSERT INTO polarita_vlna34.jednoklik_token (
    token_id, spis_id, building_id, scheduled_term, token_value, status, confirmed_ip, evidence_sha256, expires_at, used_at
) VALUES
    ('TOK-2026-001', 'POL-2026-00101', 'BLD-SLUNECNI-14', '2026-12-18 09:00', 'tok-slunecni-2026-active-01', 'ACTIVE', '', '', NOW() + INTERVAL '7 days', NULL),
    ('TOK-2026-002', 'POL-2026-00102', 'BLD-LIPOVA-8',    '2026-12-15 10:30', 'tok-lipova-2026-used-02',   'USED', '10.10.20.14', '0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef', NOW() + INTERVAL '5 days', NOW() - INTERVAL '1 day')
ON CONFLICT (token_id) DO NOTHING;

INSERT INTO polarita_vlna34.nabidka_vyber (
    selection_id, spis_id, client_name, variant_code, monthly_czk, contact_name, contact_email, decisions_ref, esign_state
) VALUES
    ('SEL-2026-001', 'POL-2026-00101', 'SVJ Sluneční 14', 'STANDARD', 4850.00, 'Jana Horáková', 'horakova@slunecni14.example', 'DEC-2026-M16-001', 'WAITING_CLIENT')
ON CONFLICT (selection_id) DO NOTHING;

INSERT INTO polarita_vlna34.prijata_faktura_ocr (
    invoice_id, dodavatel_ico, dodavatel_nazev, cislo_faktury,
    odberatel_ico, odberatel_dic, odberatel_psc,
    celkem_bez_dph, celkem_s_dph, adis_status, substantive_status, liquidity_status,
    uol_xml_sha256, decisions_ref, payload_json,
    substantive_actor, substantive_at, substantive_decisions_ref,
    liquidity_actor, liquidity_at, liquidity_decisions_ref
) VALUES
    (
        'FAC-2026-001', '25678914', 'ElektroMateriál Praha a.s.', 'FA-2026-0101',
        '14180324', 'CZ14180324', '12000', 2450.00, 2964.50, 'OK',
        'ceka_na_schvaleni', 'ceka_na_schvaleni', '', '',
        '{"supplier_name":"ElektroMateriál Praha a.s.","supplier_ico":"25678914","supplier_dic":"CZ25678914","supplier_bank_account":"19-12345601/0100","supplier_iban":"","variable_symbol":"20260101","invoice_number":"FA-2026-0101","issue_date":"2026-12-01","due_date":"2026-12-15","tax_date":"2026-12-01","currency":"CZK","total_without_vat":"2450.00","total_vat":"514.50","total_with_vat":"2964.50","lines":[{"description":"Kabel CYKY-J 3x2,5 100m","quantity":"1","unit":"ks","unit_price":"2450.00","vat_rate":"21","total_without_vat":"2450.00","vat_amount":"514.50","total_with_vat":"2964.50"}],"vat_breakdown":[{"vat_rate":"21","taxable_amount":"2450.00","vat_amount":"514.50","total_with_vat":"2964.50"}]}'::jsonb,
        '', NULL, '', '', NULL, ''
    ),
    (
        'FAC-2026-002', '27123456', 'Rozvaděče Bohemia s.r.o.', 'FA-2026-0102',
        '14180324', 'CZ14180324', '12000', 20740.00, 25095.40, 'OK',
        'schvalit_k_uhrade', 'uvolnit_k_uhrade',
        '9a8b7c6d5e4f3a2b1c0d9e8f7a6b5c4d3e2f1a0b9c8d7e6f5a4b3c2d1e0f9a8b', 'DEC-2026-F002-LIQ',
        '{"supplier_name":"Rozvaděče Bohemia s.r.o.","supplier_ico":"27123456","supplier_dic":"CZ27123456","supplier_bank_account":"27-22345602/0300","supplier_iban":"","variable_symbol":"20260102","invoice_number":"FA-2026-0102","issue_date":"2026-12-02","due_date":"2026-12-16","tax_date":"2026-12-02","currency":"CZK","total_without_vat":"20740.00","total_vat":"4355.40","total_with_vat":"25095.40","lines":[{"description":"Rozváděčová skříň RH-36M","quantity":"1","unit":"ks","unit_price":"20740.00","vat_rate":"21","total_without_vat":"20740.00","vat_amount":"4355.40","total_with_vat":"25095.40"}],"vat_breakdown":[{"vat_rate":"21","taxable_amount":"20740.00","vat_amount":"4355.40","total_with_vat":"25095.40"}]}'::jsonb,
        '3701', '2026-12-08T09:10:00+00:00', 'DEC-2026-F002-SUB',
        '1001', '2026-12-08T09:45:00+00:00', 'DEC-2026-F002-LIQ'
    ),
    (
        'FAC-2026-003', '28456122', 'Měřicí Technika Morava s.r.o.', 'FA-2026-0103',
        '14180324', 'CZ14180324', '12000', 4900.00, 5929.00, 'OK',
        'schvalit_k_uhrade', 'odlozit_kvuli_cashflow', '', 'DEC-2026-F003-LIQ',
        '{"supplier_name":"Měřicí Technika Morava s.r.o.","supplier_ico":"28456122","supplier_dic":"CZ28456122","supplier_bank_account":"35-32345603/0800","supplier_iban":"","variable_symbol":"20260103","invoice_number":"FA-2026-0103","issue_date":"2026-12-03","due_date":"2026-12-17","tax_date":"2026-12-03","currency":"CZK","total_without_vat":"4900.00","total_vat":"1029.00","total_with_vat":"5929.00","lines":[{"description":"Kalibrace měřiče impedance","quantity":"1","unit":"ks","unit_price":"4900.00","vat_rate":"21","total_without_vat":"4900.00","vat_amount":"1029.00","total_with_vat":"5929.00"}],"vat_breakdown":[{"vat_rate":"21","taxable_amount":"4900.00","vat_amount":"1029.00","total_with_vat":"5929.00"}]}'::jsonb,
        '3701', '2026-12-08T10:10:00+00:00', 'DEC-2026-F003-SUB',
        '1001', '2026-12-08T10:30:00+00:00', 'DEC-2026-F003-LIQ'
    )
ON CONFLICT (invoice_id) DO NOTHING;

INSERT INTO polarita_vlna34.spis_ctyri_osy (
    spis_id, klient_nazev, obchodni, technicka, fakturacni, revizni_zarucni, contract_value_czk, billed_amount_czk
) VALUES
    ('POL-2026-00101', 'SVJ Sluneční 14 — Rozváděč RH-2026-021', 'smlouva_podepsana', 'dokonceno_technicky', 'nefakturovano', 'revize_bez_zavad', 148500.00, 0.00),
    ('POL-2026-00102', 'SVJ Lipová 8 — Rekonstrukce stoupaček', 'smlouva_podepsana', 'dokonceno_technicky', 'vyfakturovano', 'v_zaruce', 92000.00, 92000.00),
    ('POL-2026-00103', 'Bytový dům Květnová 4 — Hromosvod', 'objednano', 'dokonceno_technicky', 'nefakturovano', 'ceka_na_revizi', 64000.00, 0.00),
    ('POL-2026-00104', 'Areál Logistika Jih — Rozvodna NN', 'smlouva_podepsana', 'v_realizaci', 'zaloha_vystavena', 'ceka_na_revizi', 320000.00, 120000.00)
ON CONFLICT (spis_id) DO NOTHING;

INSERT INTO polarita_vlna34.bom_verze (
    bom_id, version_no, spis_id, switchboard_sn, change_reason, total_cost_czk, snapshot_sha256, components, ce_passport_sha256
) VALUES
    (
        'BOM-2026-021',
        1,
        'POL-2026-00101',
        'RH-2026-021',
        'Výchozí kusovník rozváděče RH-2026-021',
        6000.00,
        '1111222233334444555566667777888899990000aaaabbbbccccddddeeeeffff',
        '[{"sku":"SKRIN-RH-36M","name":"Rozvodnice oceloplechová 36M IP40","qty":1,"unit_cost_czk":2450.00},{"sku":"VYP-HLAVNI-63A","name":"Hlavní vypínač 3P 63A","qty":1,"unit_cost_czk":680.00},{"sku":"CHRANIC-40A-30MA","name":"Proudový chránič 4P 40A/30mA typ A","qty":1,"unit_cost_czk":890.00},{"sku":"JISTIC-B16-1P","name":"Jistič modulární B16/1 10kA","qty":12,"unit_cost_czk":165.00}]'::jsonb,
        'aaaa1111bbbb2222cccc3333dddd4444eeee5555ffff66667777888899990000'
    ),
    (
        'BOM-2026-021',
        2,
        'POL-2026-00101',
        'RH-2026-021',
        'Revize v2: doplněn 2. chránič pro venkovní zásuvky',
        6890.00,
        '2222333344445555666677778888999900001111bbbbccccddddeeeeffffaaaa',
        '[{"sku":"SKRIN-RH-36M","name":"Rozvodnice oceloplechová 36M IP40","qty":1,"unit_cost_czk":2450.00},{"sku":"VYP-HLAVNI-63A","name":"Hlavní vypínač 3P 63A","qty":1,"unit_cost_czk":680.00},{"sku":"CHRANIC-40A-30MA","name":"Proudový chránič 4P 40A/30mA typ A","qty":2,"unit_cost_czk":890.00},{"sku":"JISTIC-B16-1P","name":"Jistič modulární B16/1 10kA","qty":12,"unit_cost_czk":165.00}]'::jsonb,
        'bbbb2222cccc3333dddd4444eeee5555ffff666677778888999900001111aaaa'
    )
ON CONFLICT (bom_id, version_no) DO NOTHING;

INSERT INTO polarita_vlna34.skoleni_waitlist (
    term_code, course_name, capacity, participant_email, participant_name, status
) VALUES
    ('TERM-2026-01', 'Revize elektrických instalací a měření v praxi', 2, 'karel.novak@partner.example', 'Karel Novák', 'CONFIRMED'),
    ('TERM-2026-01', 'Revize elektrických instalací a měření v praxi', 2, 'petr.dvorak@partner.example', 'Petr Dvořák', 'CONFIRMED'),
    ('TERM-2026-01', 'Revize elektrických instalací a měření v praxi', 2, 'jana.svobodova@partner.example', 'Jana Svobodová', 'WAITLISTED'),
    ('TERM-2026-02', 'Kusové ověřování rozváděčů v dílně S4', 6, 'tomas.blaha@partner.example', 'Tomáš Bláha', 'CONFIRMED')
ON CONFLICT (term_code, participant_email) DO NOTHING;

-- =============================================================================
-- 13. Hlasové hovory, přepisy a automaticky přiřazené úkoly (`polarita-voice-hub`)
-- =============================================================================
CREATE TABLE IF NOT EXISTS polarita_vlna34.voice_call_tasks (
    id                  BIGSERIAL PRIMARY KEY,
    call_id             TEXT NOT NULL,
    transfer_hop        INTEGER NOT NULL DEFAULT 0,
    caller_phone        TEXT NOT NULL DEFAULT '',
    caller_name         TEXT NOT NULL DEFAULT '',
    agent_id            TEXT NOT NULL DEFAULT '3602',
    persona_name        TEXT NOT NULL DEFAULT 'Anna Sedláčková',
    transferred_to      TEXT,
    category            TEXT NOT NULL DEFAULT 'obecny_dotaz',
    priority            TEXT NOT NULL DEFAULT 'P3',
    assigned_owner_id   TEXT NOT NULL DEFAULT '3602',
    assigned_owner_name TEXT NOT NULL DEFAULT 'Anna Sedláčková',
    target_stream       TEXT NOT NULL DEFAULT '16-finance-a-kancelar',
    legal_hold          BOOLEAN NOT NULL DEFAULT FALSE,
    duration_s          DOUBLE PRECISION NOT NULL DEFAULT 0.0,
    caller_transcript   TEXT NOT NULL DEFAULT '',
    ai_transcript       TEXT NOT NULL DEFAULT '',
    dialogue_json       JSONB NOT NULL DEFAULT '[]'::jsonb,
    paperclip_issue_id  TEXT,
    status              TEXT NOT NULL DEFAULT 'open',
    created_at          TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE (call_id, transfer_hop)
);
ALTER TABLE polarita_vlna34.voice_call_tasks
    ADD COLUMN IF NOT EXISTS dialogue_json JSONB NOT NULL DEFAULT '[]'::jsonb;

-- =============================================================================
-- 14. Ostrá e-mailová schránka info@polarita.cz (Forpsi IMAP RO + Režim A SMTP)
-- =============================================================================
CREATE TABLE IF NOT EXISTS polarita_vlna34.info_posta (
    id                BIGSERIAL PRIMARY KEY,
    mailbox           TEXT NOT NULL DEFAULT 'info@polarita.cz',
    imap_uid          BIGINT NOT NULL,
    message_id        TEXT NOT NULL DEFAULT '',
    received_at       TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    from_addr         TEXT NOT NULL DEFAULT '',
    from_name         TEXT NOT NULL DEFAULT '',
    to_addr           TEXT NOT NULL DEFAULT '',
    subject           TEXT NOT NULL DEFAULT '',
    body_preview      TEXT NOT NULL DEFAULT '',
    body_text         TEXT NOT NULL DEFAULT '',
    has_attachments   BOOLEAN NOT NULL DEFAULT FALSE,
    attachment_names  JSONB NOT NULL DEFAULT '[]'::jsonb,
    category          TEXT NOT NULL DEFAULT 'komunikace_klient',
    priority          TEXT NOT NULL DEFAULT 'P3',
    target_agent_id   TEXT NOT NULL DEFAULT '3602',
    camel_flagged     BOOLEAN NOT NULL DEFAULT FALSE,
    ocr_invoice_id    TEXT NOT NULL DEFAULT '',
    status            TEXT NOT NULL DEFAULT 'nova',
    created_at        TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE (mailbox, imap_uid)
);
CREATE INDEX IF NOT EXISTS idx_info_posta_received
    ON polarita_vlna34.info_posta (received_at DESC, id DESC);
CREATE INDEX IF NOT EXISTS idx_info_posta_category
    ON polarita_vlna34.info_posta (category, status);

CREATE TABLE IF NOT EXISTS polarita_vlna34.info_posta_koncept (
    id                BIGSERIAL PRIMARY KEY,
    posta_id          BIGINT REFERENCES polarita_vlna34.info_posta (id) ON DELETE SET NULL,
    to_addr           TEXT NOT NULL,
    subject           TEXT NOT NULL,
    body_text         TEXT NOT NULL,
    in_reply_to       TEXT NOT NULL DEFAULT '',
    mode              TEXT NOT NULL DEFAULT 'draft_approval',
    status            TEXT NOT NULL DEFAULT 'ceka_na_schvaleni',
    created_by        TEXT NOT NULL DEFAULT '3602',
    approved_by       TEXT NOT NULL DEFAULT '',
    approved_at       TIMESTAMPTZ,
    sent_at           TIMESTAMPTZ,
    smtp_message_id   TEXT NOT NULL DEFAULT '',
    error_detail      TEXT NOT NULL DEFAULT '',
    created_at        TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS idx_info_posta_koncept_status
    ON polarita_vlna34.info_posta_koncept (status, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_info_posta_koncept_posta
    ON polarita_vlna34.info_posta_koncept (posta_id);

-- =============================================================================
-- 15. Stavový stroj zpětných volání a doručování výsledků (Event-Driven Callback)
-- =============================================================================
CREATE TABLE IF NOT EXISTS polarita_vlna34.voice_callbacks (
    id                  BIGSERIAL PRIMARY KEY,
    callback_hex12      TEXT UNIQUE NOT NULL,
    call_id             TEXT NOT NULL DEFAULT '',
    paperclip_issue_id  TEXT NOT NULL DEFAULT '',
    target_agent_id     TEXT NOT NULL DEFAULT '3101',
    target_agent_name   TEXT NOT NULL DEFAULT 'Marek Kovář',
    caller_trust_tier   TEXT NOT NULL DEFAULT 'TRUST_UNTRUSTED',
    preferred_time      TEXT NOT NULL DEFAULT 'co nejdříve',
    topic               TEXT NOT NULL,
    priority            TEXT NOT NULL DEFAULT 'P2',
    status              TEXT NOT NULL DEFAULT 'PENDING_WORK',
    result_summary      TEXT NOT NULL DEFAULT '',
    attempts            INTEGER NOT NULL DEFAULT 0,
    max_attempts        INTEGER NOT NULL DEFAULT 2,
    next_attempt_at     TIMESTAMPTZ,
    dialed_at           TIMESTAMPTZ,
    delivered_at        TIMESTAMPTZ,
    last_error          TEXT NOT NULL DEFAULT '',
    created_at          TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at          TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS idx_voice_callbacks_status_next
    ON polarita_vlna34.voice_callbacks (status, next_attempt_at, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_voice_callbacks_issue
    ON polarita_vlna34.voice_callbacks (paperclip_issue_id);

