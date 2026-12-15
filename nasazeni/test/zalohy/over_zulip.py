"""Porovná logicky obnovený chat s přílohami z téhož snímku Restic."""
import configparser
import json
import os
from pathlib import Path
import re
import socket
import subprocess


def query(sql):
    result = subprocess.run(
        ["runuser", "-u", "postgres", "--", "psql", "-XqAt", "-v", "ON_ERROR_STOP=1",
         "-U", "obnova_test", "-d", "zulip"],
        # Oficiální migrace používají vlastní schéma role zulip. Starší snímky mohly mít tabulky v public.
        input="SET search_path TO pg_catalog, zulip, public;\n" + sql, text=True, capture_output=True, check=True,
    )
    return result.stdout.splitlines()


def verify(root):
    data = root / "zulip"
    if not data.exists() and query("SELECT to_regclass('zerver_realm') IS NULL") == ["t"]:
        return  # Vydání před instalací chatu.
    secrets = configparser.RawConfigParser()
    with (data / "zulip-secrets.conf").open() as stream:
        secrets.read_file(stream)
    if not all(secrets.get("secrets", key) for key in ("secret_key", "avatar_salt")):
        raise RuntimeError("Chybí nativní konfigurace obnoveného Zulipu")
    channels = dict(zip(("11","12","13","14","15","16","17","18"), (
        "11-vedeni","12-marketing","13-eshop-a-nakup","14-elektro-a-zakazky",
        "15-pravo-a-normy","16-finance-a-kancelar","17-it-secops","18-hr-a-teren",
    )))
    expected = json.loads((data / "pozice.json").read_bytes())
    if (
        len(expected) != 20
        or any(not re.fullmatch(r"1[1-8]\d{3}", code) for code in expected)
        or {code[:2] for code in expected} != set(channels)
    ):
        raise RuntimeError("Neplatné karty pozic v obnově Zulipu")
    active_owners = query("""
        SELECT count(*)
        FROM zerver_userprofile adm
        JOIN zerver_realm r ON r.id=adm.realm_id
        WHERE r.string_id='' AND r.name='Ředitelství Polarity' AND r.invite_required
          AND NOT r.enable_spectator_access
          AND NOT adm.is_bot AND adm.is_active AND adm.role=100
    """)
    if not active_owners or int(active_owners[0]) < 1:
        raise RuntimeError("Obnovený Zulip postrádá aktivního lidského správce (role=100)")
    subscriptions = query("""
        SELECT DISTINCT json_build_array(u.delivery_email, u.full_name, s.name, u.bot_type)::text
        FROM zerver_userprofile u
        JOIN zerver_realm r ON r.id=u.realm_id
        JOIN zerver_userprofile owner ON owner.id=u.bot_owner_id AND owner.realm_id=r.id
        JOIN zerver_subscription sub ON sub.user_profile_id=u.id AND sub.active
        JOIN zerver_stream s ON s.recipient_id=sub.recipient_id AND s.realm_id=r.id
        WHERE r.string_id='' AND r.name='Ředitelství Polarity' AND r.invite_required
          AND NOT r.enable_spectator_access
          AND NOT owner.is_bot AND owner.role=100
          AND (owner.is_active OR owner.delivery_email='spravce@polarita.test')
          AND u.is_bot AND u.is_active
          AND s.invite_only AND NOT s.is_web_public AND NOT s.deactivated
    """)
    actual = {tuple(json.loads(row)) for row in subscriptions}
    for code, display in expected.items():
        if (f"ai-{code}-bot@polarita.test", display, channels[code[:2]], 1) not in actual:
            raise RuntimeError("Obnovený Zulip postrádá odběr účtu " + code)
    if (data / "verze-obnovy").exists():
        if (data / "verze-obnovy").read_text().strip() != "2":
            raise RuntimeError("Neznámá verze obnovy chatu")
        if ("checkmk-bot@polarita.test", "Checkmk TEST", "17-it-secops", 2) not in actual:
            raise RuntimeError("Chybí obnovený příjmový bot monitoringu")
        checkmk_all_streams = set(query("""
            SELECT s.name
            FROM zerver_userprofile u
            JOIN zerver_realm r ON r.id=u.realm_id
            JOIN zerver_subscription sub ON sub.user_profile_id=u.id AND sub.active
            JOIN zerver_stream s ON s.recipient_id=sub.recipient_id AND s.realm_id=r.id
            WHERE r.string_id='' AND r.name='Ředitelství Polarity'
              AND u.delivery_email='checkmk-bot@polarita.test' AND u.is_bot AND u.is_active
        """))
        if checkmk_all_streams != {"17-it-secops"}:
            raise RuntimeError("Nesouhlasí výlučný soukromý odběr monitoringu Checkmk (očekáváno pouze 17-it-secops)")
        alerts = query("""
            SELECT DISTINCT broken.subject FROM zerver_message broken
            JOIN zerver_message recovered ON recovered.sender_id=broken.sender_id
                 AND recovered.recipient_id=broken.recipient_id AND recovered.subject=broken.subject AND recovered.id>broken.id
            JOIN zerver_stream s ON s.recipient_id=broken.recipient_id
            JOIN zerver_userprofile u ON u.id=broken.sender_id AND u.realm_id=s.realm_id
            WHERE u.delivery_email='checkmk-bot@polarita.test' AND u.bot_type=2
              AND s.name='17-it-secops' AND s.invite_only
              AND broken.content='Checkmk TEST · polarita-hq · Polarita Zkusebni sluzba · CRITICAL (PROBLEM)'
              AND recovered.content='Checkmk TEST · polarita-hq · Polarita Zkusebni sluzba · OK (RECOVERY)'
        """)
        if not any(re.fullmatch(r"POL-[0-9]{4}-00000", topic) for topic in alerts):
            raise RuntimeError("Po obnově chybí dvojice oznámení o výpadku a návratu služby")
        print("Obnovený Zulip obsahuje dvojici skutečných upozornění Checkmk v soukromém kanálu 17-it-secops.")
    uploads = (data / "uploads/files").resolve(strict=True)
    rows = query("SELECT json_build_array(path_id, size) FROM zerver_attachment")
    for row in rows:
        name, size = json.loads(row)
        path = (uploads / name).resolve(strict=True)
        if not path.is_relative_to(uploads) or not path.is_file() or path.stat().st_size != size:
            raise RuntimeError("Příloha nesouhlasí s obnovenou databází Zulipu")
    sample = query("""
        SELECT a.path_id FROM zerver_attachment a
        JOIN zerver_attachment_messages am ON am.attachment_id=a.id
        JOIN zerver_message m ON m.id=am.message_id
        JOIN zerver_stream s ON s.recipient_id=m.recipient_id AND s.realm_id=a.realm_id
        JOIN zerver_userprofile u ON u.id=a.owner_id AND u.id=m.sender_id
        WHERE a.file_name='polarita-obnova-zulip-test-v1.txt' AND m.subject='POL-2026-00000'
          AND s.name='17-it-secops' AND u.delivery_email='spravce@polarita.test'
    """)
    if len(sample) != 1 or (uploads / sample[0]).read_bytes() != b"Polarita TEST Zulip 1\n":
        raise RuntimeError("Zpráva a obsah kontrolní přílohy se po obnově Zulipu liší")
    print(f"Obnova Zulipu ověřila správce, osm oddělení a dvacet odběrů botů. Počet ověřených příloh včetně souboru z testovací zprávy: {len(rows)}.")


if __name__ == "__main__":
    if not re.fullmatch("restic-obnova-[a-f0-9]{12}", socket.gethostname().split(".")[0]) or os.listdir("/sys/class/net") != ["lo"]:
        raise SystemExit("Kontrola vyžaduje izolovanou obnovu")
    verify(Path("/var/tmp/obnova-polarita"))
