"""Zřídí důvěrného klienta portálu pomocí již vyhrazeného správce klientů."""
import os
import secrets
import sys
from pathlib import Path

sys.path.insert(0, "/srv/polarita/infra/releases/current/nasazeni/test/identita")
from sprava_klientu import MANAGER, REALM, api, find_client, manager_token, secret

os.umask(0o077)
directory = Path("/srv/polarita/data/reditelstvi-oidc")
name = "reditelstvi-jednatel"
origin = "https://reditelstvi.polarita.cz"
token = manager_token(secret(MANAGER))
settings = {
    "clientId": name, "protocol": "openid-connect", "publicClient": False,
    "clientAuthenticatorType": "client-secret", "enabled": True,
    "standardFlowEnabled": True, "directAccessGrantsEnabled": False,
    "serviceAccountsEnabled": False, "implicitFlowEnabled": False,
    "redirectUris": [origin + "/oauth2/callback"], "webOrigins": [origin],
    "attributes": {"pkce.code.challenge.method": "S256",
                   "post.logout.redirect.uris": origin + "/odhlaseno"},
}
if not find_client(name, token):
    api("POST", REALM + "/clients", token, settings)
client = find_client(name, token)
for key, value in settings.items():
    if key == "attributes":
        assert all(client[key].get(k) == v for k, v in value.items())
    elif client.get(key) != value:
        raise RuntimeError("Odlišná konfigurace klienta: " + key)
value = api("GET", REALM + "/clients/" + client["id"] + "/client-secret", token)["value"]
if not value or "\n" in value:
    raise RuntimeError("Chybí tajemství klienta")
stage = directory / "client.next"
stage.write_text(value)
stage.replace(directory / "client")
if not (directory / "cookie").exists():
    with (directory / "cookie").open("xb") as f:
        f.write(secrets.token_bytes(32))
