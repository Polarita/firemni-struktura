#!/bin/bash
# Spuštění v polarita-hq: nasad.sh <sestavený-portál> <přihlašovací-e-mail-jednatele>
set -euo pipefail
[[ $(hostname -s) == polarita-hq && $EUID == 0 ]]
src=$(cd "$(dirname "$0")" && pwd)
binary=$(realpath "${1:?Chybí sestavený portál}")
email=${2:?Chybí schválený účet jednatele}
[[ -x $binary && $email =~ ^[a-z0-9.-]+@polarita[.]cz$ ]]
exec 9>/run/polarita-portal-jednatel.lock
flock 9
dir=/srv/polarita/data/reditelstvi-oidc
socket=/var/lib/polarita-portal-oidc/portal.sock
cfg=/etc/polarita/reditelstvi-tls.cfg
c=reditelstvi-test
unit=polarita-portal-oidc
install -d -m0700 "$dir"
install -d -m0755 /usr/local/lib/polarita-portal "${socket%/*}"
id "$unit" >/dev/null 2>&1 || useradd -r -M -s /usr/sbin/nologin "$unit"
stage=$(mktemp -d)
trap 'rm -rf -- "$stage"' EXIT
incus exec -T postgres-test -- runuser -u postgres -- psql -XAtqw -v ON_ERROR_STOP=1 -v email="$email" -d keycloak >"$stage/subject" <<'SQL'
SELECT u.id FROM user_entity u JOIN realm r ON r.id=u.realm_id
WHERE r.name='polarita' AND u.enabled AND u.username=u.email AND u.username=:'email'
  AND EXISTS (SELECT 1 FROM credential c WHERE c.user_id=u.id AND c.type='webauthn');
SQL
[[ $(cat "$stage/subject") =~ ^[a-f0-9]{8}(-[a-f0-9]{4}){3}-[a-f0-9]{12}$ ]]
if [[ -e $dir/subject ]] && ! cmp -s "$dir/subject" "$stage/subject"; then
    echo "Nasazení používá jiný subjekt jednatele." >&2
    exit 1
fi
install -m0600 "$stage/subject" "$dir/subject"
pid=$(incus query /1.0/instances/keycloak-test/state |python3 -c 'import json,sys;print(json.load(sys.stdin)["pid"])')
nsenter --target "$pid" --net -- python3 "$src/klient.py"
incus file push --mode=0444 "$dir/subject" "$c/etc/polarita-jednatel.sub"
incus file push --mode=0755 "$binary" "$c/usr/local/bin/polarita-portal-jednatel.next"
incus exec -T "$c" -- mv -f /usr/local/bin/polarita-portal-jednatel.next /usr/local/bin/polarita-portal-jednatel
incus file push --mode=0755 "$src/portal.init" "$c/etc/init.d/polarita-portal-jednatel"
incus exec -T "$c" -- rc-update add polarita-portal-jednatel default
incus exec -T "$c" -- rc-service polarita-portal-jednatel restart
if ! incus config device list "$c" | grep -Fxq jednatel-sso; then
    incus config device add "$c" jednatel-sso proxy bind=host listen="unix:$socket" connect=unix:/run/polarita-jednatel/portal.sock uid="$(id -u "$unit")" gid="$(id -g "$unit")" mode=0600
fi
[[ $(incus config device get "$c" jednatel-sso listen) == "unix:$socket" && -S $socket ]]
install -m0755 /srv/polarita/infra/silverbullet-test/bin/oauth2-proxy /usr/local/lib/polarita-portal/oauth2-proxy
install -m0644 "$src/$unit.service" /etc/systemd/system/
install -m0644 "$src/odhlaseno.html" /etc/polarita/portal-odhlaseno.html
systemctl daemon-reload
systemctl enable "$unit"
systemctl restart "$unit"
for ((i=0;i<30;i++)); do
    if curl -fsS --max-time 3 -H 'Host: reditelstvi.polarita.cz' http://127.0.0.1:18201/vstup |grep -q 'Přihlásit přes Keycloak'; then break; fi
    sleep 1
done
curl -fsS --max-time 5 -H 'Host: reditelstvi.polarita.cz' http://127.0.0.1:18201/vstup |grep -q 'Přihlásit přes Keycloak'
python3 - "$cfg" "$src/vstup.cfg" "$stage/new.cfg" <<'PY'
from pathlib import Path
import sys
cfg, fragment, out = map(Path,sys.argv[1:])
current = cfg.read_text()
acl = fragment.read_text()
anchor = "    default_backend caddy"
backend = "\nbackend osobni_portal\n    server osobni 127.0.0.1:18201\n"
if acl in current and backend in current:
    out.write_text(current)
else:
    if current.count(anchor) != 1 or "backend osobni_portal" in current:
        raise SystemExit("Existující konfigurace vstupu potřebuje ruční sloučení.")
    out.write_text(current.replace(anchor, acl + anchor) + backend)
PY
export CREDENTIALS_DIRECTORY=/run/credentials/polarita-reditelstvi-tls.service LD_LIBRARY_PATH=/opt/polarita-clamav-proxy/usr/lib/x86_64-linux-gnu
/opt/polarita-clamav-proxy/usr/sbin/haproxy -c -f "$stage/new.cfg"
if ! cmp -s "$stage/new.cfg" "$cfg"; then
    cp -p "$cfg" "$stage/puvodni.cfg"
    install -m0644 "$stage/new.cfg" "$cfg.next"
    mv -T "$cfg.next" "$cfg"
    if ! systemctl restart polarita-reditelstvi-tls; then
        install -m0644 "$stage/puvodni.cfg" "$cfg"
        systemctl start polarita-reditelstvi-tls
        exit 1
    fi
fi
