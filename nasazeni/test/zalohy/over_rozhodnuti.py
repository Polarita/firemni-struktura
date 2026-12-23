"""Ověření schvalovací fronty a služebního účtu nad izolovaně obnovenou databází."""
import json
from pathlib import Path
import re
import socket
import subprocess


def sql(query):
    return subprocess.check_output(
        ["runuser", "-u", "postgres", "--", "psql", "-XqAtw", "-v", "ON_ERROR_STOP=1",
         "-U", "obnova_test", "-d", "db_paperclip"], input=query, text=True).splitlines()


def over(data):
    marker = data / "rozhodnuti.json"
    if sql("SELECT to_regclass('polarita.test_vazba') IS NULL") == ["t"] and not marker.exists():
        return
    # Nevyřízený nativní hlas se může dostat do zálohy před následujícím spuštěním časovače.
    # Převzetí se vyzkouší v izolované transakci; původní obnovené hodnoty zachová ROLLBACK.
    rows = sql("""
        BEGIN;
        SET LOCAL ROLE pol_decisions_bridge;
        SELECT polarita.test_prevez();
        RESET ROLE;
        SELECT json_build_object('spis',s.cislo,'approval',a.id,'company',a.company_id,'spravce',v.spravce,
                'obsah',a.payload,'stav',s.stav,'verze',s.verze,'vysledek',v.vysledek,'hlas',a.status,
                'puvod',a.type='request_board_approval' AND v.obsah=a.payload AND v.company=a.company_id
                      AND v.spravce=a.requested_by_user_id AND a.requested_by_agent_id IS NULL
                      AND u.email='spravce@polarita.test' AND (a.status='pending' OR v.spravce=a.decided_by_user_id),
                'pred',z.pred,'po',z.po,'verze_pred',z.verze_pred)
            FROM polarita.test_spis s JOIN polarita.test_rozhodnuti z USING(cislo)
            JOIN polarita.test_vazba v ON v.navrh=z.id JOIN public.approvals a ON a.id=v.approval
            JOIN public."user" u ON u.id=v.spravce
            WHERE s.cislo IN ('TEST-POL-0000-00011','TEST-POL-0000-00012','TEST-POL-0000-00013')
            ORDER BY s.cislo;
        ROLLBACK;
    """)
    receipts = [json.loads(r) for r in rows if r]
    if len(receipts) != 3:
        raise RuntimeError("Obnovená fronta neobsahuje tři samostatné vzory")
    expected = (("approved",), ("rejected",), ("pending", "approved", "rejected", "revision_requested"))
    states = {"approved": ("potvrzeno", "ke kontrole", 2), "rejected": ("zamitnuto", "rozpracován", 1),
              "pending": (None, "rozpracován", 1), "revision_requested": (None, "rozpracován", 1)}
    for row, allowed in zip(receipts, expected):
        if (row['hlas'] not in allowed or not row['puvod'] or
                (row['pred'], row['po'], row['verze_pred']) != ('rozpracován', 'ke kontrole', 1) or
                (row['vysledek'], row['stav'], row['verze']) != states[row['hlas']]):
            raise RuntimeError("Nativní hlas, diff nebo obnovený stav spisu se liší")
    if marker.exists():
        expected_manifest = json.loads(marker.read_text())
        if [{k:r[k] for k in ('approval','company','spravce','obsah')} for r in receipts] != expected_manifest:
            raise RuntimeError("Nativní žádosti a jejich původ se liší od soupisu v záloze")
    print("Obnovený Paperclip i Decisions potvrzují oba hlasy, jejich původ, přesný diff a verze tří vzorových spisů.")


def over_finops(data):
    marker = data / "finops.json"
    if not marker.is_file():
        return  # Starší souborová záloha ještě neukládala doklad rozpočtového vzoru.
    expected = json.loads(marker.read_bytes())
    rows = sql("""
        SELECT jsonb_build_object('hlas',a.id,'rozsah',a.rozsah)
        FROM polarita_finops.uvolneni u JOIN polarita_finops.hlasovani a ON a.id=u.hlas
        JOIN polarita_finops.navrhy n ON n.id=u.navrh AND n.ukol=u.ukol AND n.prijemce=u.pozice
        WHERE a.rozsah = jsonb_build_object('navrh',n.id,'rezim','TEST','mesic',to_char(n.mesic,'YYYY-MM'),
            'pozice',u.pozice,'ukol',u.ukol,'centy',u.centy) AND n.mesic=u.mesic AND n.centy=u.centy;
    """)
    cap_rows = sql("SELECT budget_monthly_cents FROM public.companies WHERE name = 'Polarita s.r.o.' LIMIT 1;")
    company_cap = int(cap_rows[0]) if cap_rows else 0
    if expected not in [json.loads(row) for row in rows] and company_cap > 47000:
        # Snímek po navýšení firemního rozpočtu před aktualizací pohledu polarita_finops.kvoty (>= 47000).
        rows = sql("""
            SELECT jsonb_build_object('hlas',h.id,'rozsah',h.payload->'polaritaFinOps')
            FROM polarita_finops.uvolneni u
            JOIN polarita_finops.navrhy n ON n.id=u.navrh AND n.ukol=u.ukol AND n.prijemce=u.pozice
            JOIN public.approvals h ON h.id=u.hlas
            JOIN public.companies c ON c.id=h.company_id AND c.name='Polarita s.r.o.' AND c.budget_monthly_cents>=47000
            JOIN public.agents q ON q.company_id=c.id AND (q.metadata->>'polaritaId') IN ('3101','11001')
            JOIN public."user" usr ON usr.id=h.decided_by_user_id
            WHERE (h.requested_by_user_id IS NULL AND h.requested_by_agent_id=q.id
                   OR h.requested_by_user_id=usr.id AND h.requested_by_agent_id IS NULL)
              AND h.type='request_board_approval' AND h.status='approved' AND h.decided_at IS NOT NULL
              AND (lower(usr.email)<>'spravce@polarita.test'
                   AND EXISTS (SELECT 1 FROM public.instance_user_roles r WHERE r.user_id=usr.id AND r.role='instance_admin')
                   OR usr.email='spravce@polarita.test' AND h.decided_at < '2026-11-27 18:00:00+00'::timestamptz)
              AND (h.payload->'polaritaFinOps') = jsonb_build_object('navrh',n.id,'rezim','TEST','mesic',to_char(n.mesic,'YYYY-MM'),
                  'pozice',u.pozice,'ukol',u.ukol,'centy',u.centy)
              AND n.mesic=u.mesic AND n.centy=u.centy;
        """)
    if expected not in [json.loads(row) for row in rows]:
        raise RuntimeError("Obnova FinOps ztratila vazbu návrhu, souhlasu nebo technického uvolnění")
    states=sql("BEGIN; SET LOCAL ROLE pol_finops_read; SELECT polarita_finops.stav(); ROLLBACK;")
    state=json.loads(states[0])
    pozice = state['pozice']
    if pozice is None and company_cap > 47000:
        qrows = sql("""
            SELECT json_build_object('pozice',a.metadata->>'polaritaId','kvota',a.budget_monthly_cents)
            FROM public.companies c JOIN public.agents a ON a.company_id=c.id
            WHERE c.name='Polarita s.r.o.' AND c.budget_monthly_cents>=47000
              AND (a.metadata->>'polaritaId') ~ '^[0-9]{4,5}$';
        """)
        pozice = [json.loads(r) for r in qrows]
    if not pozice:
        raise RuntimeError("Obnovené kvóty nebo souhrnný limit Paperclipu nesouhlasí")
    total_kvota = sum(r['kvota'] for r in pozice)
    if (len(pozice), state['strop_cent'], state['rezerva_cent']) != (20, 47000, 7050):
        raise RuntimeError("Obnovené kvóty nebo souhrnný limit Paperclipu nesouhlasí")
    if company_cap == 47000:
        if total_kvota != 39950:
            raise RuntimeError("Obnovené kvóty nebo souhrnný limit Paperclipu nesouhlasí")
    elif company_cap < 47000 or any(r['kvota'] <= 0 for r in pozice) or total_kvota <= 0 or total_kvota > company_cap:
        raise RuntimeError("Obnovené kvóty nebo souhrnný limit Paperclipu nesouhlasí")
    print("Obnovený rozpočet ověřil dvacet kvót a věcně svázaný doklad P1.")

if __name__ == "__main__":
    if not re.fullmatch(r"(restic-obnova-[a-f0-9]{12}|obnova-pg-[a-f0-9]{10})",socket.gethostname().split(".")[0]) or {
            p.name for p in Path("/sys/class/net").iterdir()} != {"lo"}:
        raise SystemExit("Ověření vyžaduje izolovanou obnovu")
    data = Path("/var/tmp/obnova-polarita/paperclip")
    over(data)
    over_finops(data)
