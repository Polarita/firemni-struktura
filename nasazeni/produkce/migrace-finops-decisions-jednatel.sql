-- Migrace schvalovacích pohledů FinOps a Decisions z testovacího účtu na aktivního instance_admin (jednatele 1001)
-- Zjištěno 1. 12. 2026 při předstartovní izolované obnově (obnov.py / polarita-restic-obnova.service):
-- Po převzetí role instance_admin na osobní účet jednatele (27. 11. 2026) a odebrání oprávnění účtu
-- spravce@polarita.test přestal pohled polarita_finops.hlasovani (s natvrdo zapsaným u.email='spravce@polarita.test')
-- vracet schválení a blokoval jak nedělní ověření obnovy, tak budoucí produkční hlasy jednatele.
--
-- Spouští výhradně jednatel STAT-1001 po schválení přepnutí (Blok 12) proti databázi db_paperclip:
--   psql -v ON_ERROR_STOP=1 -U postgres -d db_paperclip -f migrace-finops-decisions-jednatel.sql

BEGIN;

DO $$
BEGIN
    IF current_database() <> 'db_paperclip' THEN
        RAISE EXCEPTION 'Migrace patří výhradně do databáze db_paperclip';
    END IF;
    IF NOT EXISTS (
        SELECT 1
        FROM public.instance_user_roles r
        JOIN public."user" u ON u.id = r.user_id
        WHERE r.role = 'instance_admin'
          AND lower(u.email) <> 'spravce@polarita.test'
    ) THEN
        RAISE EXCEPTION 'V Paperclipu musí existovat aktivní osobní účet jednatele s rolí instance_admin';
    END IF;
END $$;

-- 1) FinOps: hlasování smí potvrdit aktivní instance_admin (osobní účet jednatele), nikoli jen testovací spravce.
CREATE OR REPLACE VIEW polarita_finops.hlasovani AS
    SELECT h.id,
           h.company_id AS firma,
           h.payload -> 'polaritaFinOps' AS rozsah,
           h.decided_at
    FROM public.approvals h
    JOIN polarita_finops.kvoty q
      ON q.firma = h.company_id
     AND q.pozice = '11001'
    JOIN public."user" u
      ON u.id = h.decided_by_user_id
    WHERE ((h.requested_by_user_id IS NULL AND h.requested_by_agent_id = q.agent)
        OR (h.requested_by_user_id = u.id AND h.requested_by_agent_id IS NULL))
      AND h.type = 'request_board_approval'
      AND h.status = 'approved'
      AND h.decided_at IS NOT NULL
      AND (
          (
              lower(u.email) <> 'spravce@polarita.test'
              AND EXISTS (
                  SELECT 1
                  FROM public.instance_user_roles r
                  WHERE r.user_id = u.id
                    AND r.role = 'instance_admin'
              )
          )
          OR (
              -- Zachování výhradně historického, již zapsaného TEST důkazu z období před předáním instance_admin (27. 11. 2026).
              -- Jakékoli nové schválení z účtu spravce@polarita.test je vyloučeno časovou hranicí i odebráním role.
              u.email = 'spravce@polarita.test'
              AND h.decided_at < '2026-11-27T18:00:00Z'::timestamptz
              AND EXISTS (
                  SELECT 1
                  FROM polarita_finops.uvolneni u0
                  WHERE u0.hlas = h.id
              )
          )
      );

-- 2) Decisions most: ověření budoucích dosud nevyřízených hlasů proti aktivnímu instance_admin.
CREATE OR REPLACE VIEW polarita.test_overene_hlasovani AS
    SELECT v.navrh,
           a.status,
           a.decided_at,
           COALESCE(
               a.type = 'request_board_approval'
               AND a.company_id = v.company
               AND a.payload = v.obsah
               AND a.decided_by_user_id = v.spravce
               AND a.decided_at IS NOT NULL
               AND a.requested_by_agent_id IS NULL
               AND a.requested_by_user_id = v.spravce
               AND lower(u.email) <> 'spravce@polarita.test'
               AND EXISTS (
                   SELECT 1
                   FROM public.instance_user_roles r
                   WHERE r.user_id = v.spravce
                     AND r.role = 'instance_admin'
               ),
               false
           ) AS sedi
    FROM polarita.test_vazba v
    JOIN public.approvals a ON a.id = v.approval
    LEFT JOIN public."user" u ON u.id = v.spravce
    WHERE v.vysledek IS NULL;

-- Poznámka pro produkční funkci polarita_finops.uvolni():
-- Před ostrým čerpáním rezervy P1 změnit v polarita_finops.uvolni() parametr 'rezim' z 'TEST' na 'PROD'
-- a sladit s finálním produkčním záznamem v /srv/polarita/data/paperclip/finops.json (pro čistý průchod obnov.py).

COMMIT;
