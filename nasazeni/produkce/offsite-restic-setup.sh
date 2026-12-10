#!/bin/bash
# Instalace nezávislého off-site záložního uzlu Restic REST Server (--append-only) pro Polarita s.r.o.
# Spouští výhradně jednatel 1001 na vzdáleném uzlu mimo hlavní lokalitu (např. jiný fyzický uzel nebo OCI eu-frankfurt-1).
# Správcovský SSH klíč tohoto uzlu drží výhradně 1001; polarita-hq na tento uzel NESMÍ mít SSH přístup.
set -euo pipefail
[[ $EUID == 0 ]] || { echo "Spusť jako root na off-site záložním uzlu." >&2; exit 1; }

VPN_LISTEN_IP="${1:?Použití: $0 <VPN-IP-záložního-uzlu> [port=8443] [cesta=/srv/polarita-offsite-restic]}"
PORT="${2:-8443}"
DATA_ROOT="${3:-/srv/polarita-offsite-restic}"
ETC=/etc/polarita-offsite-restic
USER_NAME=pol-restic-offsite

DEBIAN_FRONTEND=noninteractive apt-get update -qq
DEBIAN_FRONTEND=noninteractive apt-get install -y -qq --no-install-recommends restic restic-rest-server apache2-utils openssl

id "$USER_NAME" >/dev/null 2>&1 || useradd --system --no-create-home --shell /usr/sbin/nologin "$USER_NAME"
install -d -o "$USER_NAME" -g "$USER_NAME" -m0700 "$DATA_ROOT/data"
install -d -o root -g "$USER_NAME" -m0750 "$ETC"
install -d -o root -g root -m0700 "$ETC/sprava"

# 1. TLS certifikát pro VPN IP
if [[ ! -f $ETC/server.crt || ! -f $ETC/server.key ]]; then
    openssl req -x509 -newkey rsa:2048 -nodes -days 825 \
        -keyout "$ETC/server.key" -out "$ETC/server.crt" \
        -addext "subjectAltName=IP:${VPN_LISTEN_IP}" \
        -addext "extendedKeyUsage=serverAuth" \
        -subj "/CN=polarita-offsite-restic" >/dev/null 2>&1
    chown root:"$USER_NAME" "$ETC/server.crt" "$ETC/server.key"
    chmod 0644 "$ETC/server.crt"
    chmod 0640 "$ETC/server.key"
fi

# 2. Přihlašovací údaje klienta polarita-hq (pouze append-only!) a šifrovací heslo repozitáře
if [[ ! -f $ETC/htpasswd ]]; then
    HTTP_PASS=$(openssl rand -base64 32 | tr -d '/+=' | head -c 36)
    REPO_PASS=$(openssl rand -base64 36 | tr -d '/+=' | head -c 44)
    htpasswd -Bbn polarita-hq "$HTTP_PASS" > "$ETC/htpasswd"
    chown root:"$USER_NAME" "$ETC/htpasswd"
    chmod 0640 "$ETC/htpasswd"
    printf 'RESTIC_PASSWORD=%s\n' "$REPO_PASS" > "$ETC/sprava/repozitar.env"
    chmod 0400 "$ETC/sprava/repozitar.env"
    echo "=== JEDNORÁZOVÉ PŘEDÁNÍ JEDNATELI 1001 (uložit do OpenBao na polarita-hq a zálohy Break-Glass) ==="
    echo "RESTIC_REPOSITORY=rest:https://polarita-hq@'${VPN_LISTEN_IP}:${PORT}'/polarita-hq/"
    echo "RESTIC_REST_USERNAME=polarita-hq"
    echo "RESTIC_REST_PASSWORD=${HTTP_PASS}"
    echo "RESTIC_PASSWORD=${REPO_PASS}"
fi

# 3. Systemd služba Restic REST Server v tvrdém režimu --append-only --private-repos
cat >/etc/systemd/system/polarita-offsite-restic.service <<EOF
[Unit]
Description=Polarita Off-Site Restic REST Server (append-only, bez SSH z polarita-hq)
After=network-online.target tailscaled.service

[Service]
User=${USER_NAME}
Group=${USER_NAME}
ExecStart=/usr/bin/restic-rest-server --listen ${VPN_LISTEN_IP}:${PORT} --path ${DATA_ROOT}/data --append-only --private-repos --htpasswd-file ${ETC}/htpasswd --tls --tls-cert ${ETC}/server.crt --tls-key ${ETC}/server.key
NoNewPrivileges=true
ProtectSystem=strict
ProtectHome=true
PrivateTmp=true
ReadWritePaths=${DATA_ROOT}/data
UMask=0077
Restart=on-failure
RestartSec=3

[Install]
WantedBy=multi-user.target
EOF

# 4. Retence běží výhradně lokálně na záložním uzlu (klient polarita-hq nesmí mazat snímky)
cat >/etc/systemd/system/polarita-offsite-retence.service <<EOF
[Unit]
Description=Lokální retence off-site Restic repozitáře Polarity (3-2-1-1-0)

[Service]
Type=oneshot
EnvironmentFile=${ETC}/sprava/repozitar.env
ExecStart=/usr/bin/restic -r ${DATA_ROOT}/data/polarita-hq forget --keep-daily 14 --keep-weekly 8 --keep-monthly 12 --prune
ExecStartPost=/usr/bin/restic -r ${DATA_ROOT}/data/polarita-hq check --read-data-subset=5%
ExecStopPost=/bin/chown -R ${USER_NAME}:${USER_NAME} ${DATA_ROOT}/data
NoNewPrivileges=true
ProtectSystem=strict
ReadWritePaths=${DATA_ROOT}/data
EOF

cat >/etc/systemd/system/polarita-offsite-retence.timer <<'EOF'
[Unit]
Description=Týdenní lokální retence a kontrola integrity off-site záloh Polarity

[Timer]
OnCalendar=Sun *-*-* 05:00:00
Persistent=true

[Install]
WantedBy=timers.target
EOF

systemctl daemon-reload
systemctl enable --now polarita-offsite-restic.service polarita-offsite-retence.timer
echo "Off-site Restic REST Server běží na https://${VPN_LISTEN_IP}:${PORT} (--append-only)."
echo "Otisk TLS certifikátu (pro --cacert na polarita-hq):"
openssl x509 -in "$ETC/server.crt" -noout -fingerprint -sha256
