"""Uživatelé v jednotlivých odděleních dostanou odezvu svých botů přes nativní Zulip API."""
import base64
import json
import os
import re
import sys
from datetime import datetime, timezone
from http.client import HTTPConnection
from pathlib import Path
from urllib.parse import urlencode

from django.conf import settings
from zerver.actions.message_send import internal_send_stream_message
from zerver.models import Message, Realm, Stream, Subscription, UserProfile


def call(bot, method, path, fields=None, *, expected=200):
    conn = HTTPConnection("127.0.0.1",80,timeout=15)
    try:
        auth = base64.b64encode((bot.delivery_email+":"+bot.api_key).encode()).decode()
        headers = {"Host":settings.EXTERNAL_HOST,"X-Forwarded-Proto":"https","Authorization":"Basic "+auth,
                   "Content-Type":"application/x-www-form-urlencoded"}
        conn.request(method,path,body=urlencode(fields) if fields else None,headers=headers)
        reply = conn.getresponse()
        payload = json.loads(reply.read(65536))
        if reply.status not in ((expected,) if isinstance(expected,int) else expected):
            raise RuntimeError(f"Zulip odmítl zkoušku účtu {bot.delivery_email} (HTTP {reply.status})")
        return payload
    finally:
        conn.close()


realm = Realm.objects.get(string_id=Realm.SUBDOMAIN_FOR_ROOT_DOMAIN,name="Ředitelství Polarity")
# Provozní zkouška používá aktivního lidského správce realmu (nikoli nutně deaktivovaný bootstrap účet spravce@polarita.test).
active_owners = list(
    UserProfile.objects.filter(realm=realm, role=100, is_active=True, is_bot=False).order_by("id")
)
if not active_owners:
    raise RuntimeError("Zulip postrádá aktivního lidského správce (role=100)")
owner = next(
    (u for u in active_owners if u.delivery_email == "spravce@polarita.test"),
    active_owners[0],
)
allowed_bot_owners = list(
    UserProfile.objects.filter(realm=realm, role=100, is_bot=False).filter(
        delivery_email="spravce@polarita.test"
    )
) + active_owners
allowed_bot_owner_ids = {u.id for u in allowed_bot_owners}
canonical_channels = {
    "11": "11-vedeni",
    "12": "12-marketing",
    "13": "13-eshop-a-nakup",
    "14": "14-elektro-a-zakazky",
    "15": "15-pravo-a-normy",
    "16": "16-finance-a-kancelar",
    "17": "17-it-secops",
    "18": "18-hr-a-teren",
}
names = json.loads(Path("/etc/polarita-zulip/pozice.json").read_bytes())
if (
    len(names) != 20
    or any(not re.fullmatch(r"1[1-8]\d{3}", code) for code in names)
    or {code[:2] for code in names} != set(canonical_channels)
):
    raise RuntimeError("Nesouhlasí počet, formát nebo 8 oddělení (11–18) účtů v kanonu")
read_only = (
    "--read-only" in sys.argv
    or "--pouze-cteni" in sys.argv
    or os.environ.get("POLARITA_ZULIP_READ_ONLY") == "1"
)
# 1. Před jakýmkoli zápisem ověříme všech 8 kanálů přesným názvem a identitu i odběr všech 20 botů (fail-closed, 0 zápisů při chybě).
channels_by_dept = {}
for number, channel_name in sorted(canonical_channels.items()):
    channels_by_dept[number] = Stream.objects.get(
        realm=realm,
        name=channel_name,
        invite_only=True,
        is_web_public=False,
        deactivated=False,
    )
bots_by_code = {}
for code in sorted(names):
    channel = channels_by_dept[code[:2]]
    bot = UserProfile.objects.get(
        realm=realm,
        delivery_email=f"ai-{code}-bot@polarita.test",
        bot_owner_id__in=allowed_bot_owner_ids,
        is_active=True,
        is_bot=True,
        bot_type=UserProfile.DEFAULT_BOT,
    )
    if not Subscription.objects.filter(user_profile=bot, recipient_id=channel.recipient_id, active=True).exists():
        raise RuntimeError(f"Bot ai-{code}-bot@polarita.test nemá aktivní odběr kanálu {channel.name}")
    bots_by_code[code] = bot

if read_only:
    print("Pouze čtení: ověřen aktivní lidský správce, 8 soukromých kanálů a 20 identit i odběrů botů bez jediného zápisu.", flush=True)
    raise SystemExit(0)

topic = f"POL-{datetime.now(timezone.utc).year}-00001"
samples = {}
for number, channel in channels_by_dept.items():
    content = "Ověření příjmu a odpovědi pracovních botů oddělení "+number+" v TEST."
    messages = Message.objects.filter(sender_id__in=allowed_bot_owner_ids,recipient_id=channel.recipient_id,subject=topic,content=content)
    if not messages.exists():
        internal_send_stream_message(owner,channel,topic,content,acting_user=owner)
    samples[number] = (channel,messages.order_by("id").first())

for code in sorted(names):
    channel, sample = samples[code[:2]]
    bot = bots_by_code[code]
    received = call(bot,"GET",f"/api/v1/messages/{sample.id}?apply_markdown=false")
    if received.get("result")!="success" or received["message"]["content"]!=sample.content:
        raise RuntimeError("Bot nepřečetl zadání ze svého oddělení")
    other = next(row for number,row in samples.items() if number!=code[:2])[1]
    denied = call(bot,"GET",f"/api/v1/messages/{other.id}",expected=(400,403,404))
    if denied.get("result")!="error" or "message" in denied:
        raise RuntimeError("Bot přečetl cizí soukromý kanál")
    ack = f"{code} · TEST · Přijata kontrolní zpráva {sample.id}."
    arrivals = Message.objects.filter(sender=bot,recipient_id=channel.recipient_id,subject=topic,content=ack)
    if not arrivals.exists():
        written = call(bot,"POST","/api/v1/messages",{"type":"stream","to":channel.id,"topic":topic,"content":ack})
        if written.get("result")!="success" or not arrivals.filter(id=written["id"]).exists():
            raise RuntimeError("Zulip nepotvrdil odpověď odeslanou nativním botem")
    print(f"{code} · {channel.name} · zadání {sample.id}, odpověď {arrivals.get().id}",flush=True)
print("Všech 20 pracovních botů přečetlo kontrolní zprávu a odpovědělo ve vlastním tématu. Přístup do cizího soukromého kanálu Zulip odmítl.")
