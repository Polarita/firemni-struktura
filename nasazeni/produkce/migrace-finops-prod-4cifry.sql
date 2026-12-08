-- Idempotentní migrace db_paperclip a polarita_finops do ostrého 4místného produkčního provozu (Verze 3.35)
-- 1. Odstraňuje štítek "Testovací" z popisu firmy v Paperclipu.
-- 2. Převádí polarita_finops.kvoty, hlasovani, rezervuj() a uvolni() na 4místná ID (3101..3801, eval 3705) a rezim='PROD'.

BEGIN;

UPDATE companies
   SET description = 'Ředitelství Polarita s.r.o. · CZ-101'
 WHERE name = 'Polarita s.r.o.'
   AND description ILIKE '%Testovací%';

CREATE OR REPLACE VIEW polarita_finops.kvoty AS
 SELECT c.id AS firma,
    a.metadata ->> 'polaritaId'::text AS pozice,
    a.id AS agent,
    a.budget_monthly_cents AS kvota,
    c.budget_monthly_cents AS strop
   FROM companies c
     JOIN agents a ON a.company_id = c.id
  WHERE c.name = 'Polarita s.r.o.'::text
    AND c.budget_monthly_cents = 47000
    AND (a.metadata ->> 'polaritaId'::text) ~ '^[0-9]{4,5}$'::text;

CREATE OR REPLACE VIEW polarita_finops.hlasovani AS
 SELECT h.id,
    h.company_id AS firma,
    h.payload -> 'polaritaFinOps'::text AS rozsah,
    h.decided_at
   FROM approvals h
     JOIN polarita_finops.kvoty q ON q.firma = h.company_id AND q.pozice IN ('3101'::text, '11001'::text)
     JOIN "user" u ON u.id = h.decided_by_user_id
  WHERE (h.requested_by_user_id IS NULL AND h.requested_by_agent_id = q.agent
         OR h.requested_by_user_id = u.id AND h.requested_by_agent_id IS NULL)
    AND h.type = 'request_board_approval'::text
    AND h.status = 'approved'::text
    AND h.decided_at IS NOT NULL
    AND (lower(u.email) <> 'spravce@polarita.test'::text
         AND EXISTS (SELECT 1 FROM instance_user_roles r WHERE r.user_id = u.id AND r.role = 'instance_admin'::text)
         OR u.email = 'spravce@polarita.test'::text
            AND h.decided_at < '2026-11-27 18:00:00+00'::timestamp with time zone
            AND EXISTS (SELECT 1 FROM polarita_finops.uvolneni u0 WHERE u0.hlas = h.id));

SET LOCAL ROLE pol_finops_owner;

CREATE OR REPLACE FUNCTION polarita_finops.rezervuj(
    klic uuid,
    kdo text,
    ukol_id uuid,
    typ text,
    odhad integer,
    schvaleni uuid DEFAULT NULL::uuid
) RETURNS text
 LANGUAGE plpgsql
 SECURITY DEFINER
 SET search_path TO 'pg_catalog', 'pg_temp'
AS $function$
DECLARE obdobi date := polarita_finops.mesic(); q record; stara polarita_finops.volani;
    celkem numeric; provoz numeric; rezerva numeric; cerpano numeric; povoleno integer; h uuid;
BEGIN
    IF klic IS NULL OR kdo IS NULL OR ukol_id IS NULL OR typ IS NULL OR typ NOT IN ('provoz','P1','eval')
        OR odhad IS NULL OR odhad NOT BETWEEN 1 AND 47000 OR (typ='eval' AND kdo<>'3705')
        OR (typ<>'P1' AND schvaleni IS NOT NULL) THEN RAISE EXCEPTION 'Neúplný nebo neplatný požadavek'; END IF;
    IF current_setting('transaction_isolation')<>'read committed' THEN RAISE EXCEPTION 'FinOps vyžaduje READ COMMITTED'; END IF;
    PERFORM pg_advisory_xact_lock(hashtextextended('polarita.finops.vydaj',0));
    SELECT * INTO stara FROM polarita_finops.volani WHERE id=klic;
    IF FOUND THEN
        IF (stara.pozice,stara.ukol,stara.druh,stara.maximum) IS DISTINCT FROM (kdo,ukol_id,typ,odhad)
            OR stara.zadany_hlas IS DISTINCT FROM schvaleni THEN RAISE EXCEPTION 'Kolize ID volání'; END IF;
        RETURN 'OPAKOVANI';
    END IF;
    IF (SELECT count(*)<>20 OR count(DISTINCT firma)<>1 OR count(DISTINCT pozice)<>20 OR sum(kvota)<>39950
        FROM polarita_finops.kvoty) THEN RAISE EXCEPTION 'Neúplné živé kvóty z Paperclipu'; END IF;
    SELECT * INTO STRICT q FROM polarita_finops.kvoty WHERE pozice=kdo;
    SELECT coalesce(sum(coalesce(vysledek,maximum)),0),
        coalesce(sum(coalesce(vysledek,maximum)) FILTER (WHERE pozice=kdo AND hlas IS NULL),0),
        coalesce(sum(coalesce(vysledek,maximum)) FILTER (WHERE hlas IS NOT NULL),0),
        coalesce(sum(coalesce(vysledek,maximum)) FILTER (WHERE hlas=schvaleni),0)
        INTO celkem,provoz,rezerva,cerpano FROM polarita_finops.volani WHERE mesic=obdobi;
    SELECT celkem+coalesce(sum(centy),0),provoz+coalesce(sum(centy) FILTER(WHERE agent=q.agent),0)
      INTO celkem,provoz FROM polarita_finops.nativni_naklady WHERE firma=q.firma AND mesic=obdobi;
    IF celkem+odhad>q.strop THEN RETURN 'FINOPS_HARD_STOP'; END IF;
    IF provoz+odhad>q.kvota THEN
        IF typ<>'P1' THEN RETURN 'AGENT_QUOTA_EXHAUSTED'; END IF;
        SELECT u.centy INTO povoleno FROM polarita_finops.uvolneni u JOIN polarita_finops.hlasovani a ON a.id=u.hlas
            WHERE u.hlas=schvaleni AND u.mesic=obdobi AND u.pozice=kdo AND u.ukol=ukol_id AND a.firma=q.firma
                AND a.rozsah=jsonb_build_object('navrh',u.navrh,'rezim','PROD','mesic',to_char(obdobi,'YYYY-MM'),
                        'pozice',kdo,'ukol',ukol_id,'centy',u.centy);
        IF povoleno IS NULL THEN RETURN 'P1_RESERVE_NOT_APPROVED'; END IF;
        IF cerpano+odhad>povoleno OR rezerva+odhad>7050 THEN RETURN 'P1_RESERVE_AMOUNT_EXCEEDED'; END IF;
        h := schvaleni;
    END IF;
    INSERT INTO polarita_finops.volani(id,mesic,pozice,ukol,druh,maximum,zadany_hlas,hlas) VALUES(klic,obdobi,kdo,ukol_id,typ,odhad,schvaleni,h);
    RETURN CASE WHEN h IS NULL THEN 'BUDGET_OK' ELSE 'P1_RESERVE_USED' END;
END $function$;

CREATE OR REPLACE FUNCTION polarita_finops.uvolni(
    schvaleni uuid,
    navrh_id uuid,
    prijemce text,
    ukol_id uuid,
    castka integer
) RETURNS void
 LANGUAGE plpgsql
 SECURITY DEFINER
 SET search_path TO 'pg_catalog', 'pg_temp'
AS $function$
DECLARE obdobi date := polarita_finops.mesic(); vzor jsonb;
BEGIN
    IF schvaleni IS NULL OR prijemce IS NULL OR ukol_id IS NULL OR castka IS NULL OR
        castka NOT BETWEEN 1 AND 7050 OR prijemce='3705' THEN RAISE EXCEPTION 'Neplatné uvolnění P1'; END IF;
    IF NOT EXISTS (SELECT FROM polarita_finops.navrhy n WHERE n.id=navrh_id AND
        (n.mesic,n.prijemce,n.ukol,n.centy)=(obdobi,uvolni.prijemce,ukol_id,castka))
    THEN RAISE EXCEPTION 'Chybí návrh 3101'; END IF;
    vzor := jsonb_build_object('navrh',navrh_id,'rezim','PROD','mesic',to_char(obdobi,'YYYY-MM'),'pozice',prijemce,'ukol',ukol_id,'centy',castka);
    IF NOT EXISTS (SELECT FROM polarita_finops.hlasovani h JOIN polarita_finops.kvoty q ON q.firma=h.firma
        WHERE h.id=schvaleni AND h.rozsah=vzor AND q.pozice=prijemce
          AND date_trunc('month',h.decided_at AT TIME ZONE 'UTC')::date=obdobi)
    THEN RAISE EXCEPTION 'P1 chybí jmenovité rozhodnutí jednatele na návrh 3101'; END IF;
    INSERT INTO polarita_finops.uvolneni VALUES (schvaleni,navrh_id,obdobi,prijemce,ukol_id,castka) ON CONFLICT (hlas) DO NOTHING;
END $function$;

RESET ROLE;

COMMIT;
