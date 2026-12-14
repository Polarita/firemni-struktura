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
cat >/usr/local/bin/polarita-offsite-retence.sh <<EOF
#!/bin/sh
set -eu
START_TS=\$(date -u +%s)
DATA_ROOT="${DATA_ROOT}/data/polarita-hq"
STATE_DIR="/var/lib/polarita-offsite-retence"
mkdir -p "\${TMPDIR:-/var/cache/polarita-offsite-retence/tmp}" "\${XDG_CACHE_HOME:-/var/cache/polarita-offsite-retence}" "\$STATE_DIR"
chmod 0700 "\${TMPDIR:-/var/cache/polarita-offsite-retence/tmp}" "\${XDG_CACHE_HOME:-/var/cache/polarita-offsite-retence}" "\$STATE_DIR"
RESTIC_BIN=/usr/local/bin/restic
[ -x "\$RESTIC_BIN" ] || RESTIC_BIN=/usr/bin/restic

if [ -f "\$DATA_ROOT/firma/config" ]; then
    "\$RESTIC_BIN" -r "\$DATA_ROOT/firma" forget --group-by host --keep-daily 14 --keep-weekly 8 --keep-monthly 12 --prune
    "\$RESTIC_BIN" -r "\$DATA_ROOT/firma" check --read-data-subset=5%
elif [ -f "\$DATA_ROOT/config" ]; then
    "\$RESTIC_BIN" -r "\$DATA_ROOT" forget --group-by host --keep-daily 14 --keep-weekly 8 --keep-monthly 12 --prune
    "\$RESTIC_BIN" -r "\$DATA_ROOT" check --read-data-subset=5%
fi

if [ -f "\$DATA_ROOT/wal-archiv/config" ]; then
    "\$RESTIC_BIN" -r "\$DATA_ROOT/wal-archiv" forget --group-by host --keep-within 14d --prune
    "\$RESTIC_BIN" -r "\$DATA_ROOT/wal-archiv" check --read-data-subset=5%
fi

if [ -f "\$DATA_ROOT/hovory-archiv/config" ]; then
    "\$RESTIC_BIN" -r "\$DATA_ROOT/hovory-archiv" check --read-data-subset=5%
fi

END_TS=\$(date -u +%s)
DUR=\$((END_TS - START_TS))
NOW_UTC=\$(date -u +"%Y-%m-%dT%H:%M:%SZ")
TMP_PROOF="\$STATE_DIR/.posledni-tydenni-udrzba.json.next"
printf '{"ok":true,"schema":"polarita.offsite-weekly-maintenance.v1","cas_utc":"%s","trvani_s":%d,"read_data_subset":"5%%"}\n' "\$NOW_UTC" "\$DUR" > "\$TMP_PROOF"
chmod 0600 "\$TMP_PROOF"
mv -f "\$TMP_PROOF" "\$STATE_DIR/posledni-tydenni-udrzba.json"
EOF
chmod 0755 /usr/local/bin/polarita-offsite-retence.sh

cat >/etc/systemd/system/polarita-offsite-retence.service <<EOF
[Unit]
Description=Lokální retence off-site Restic repozitáře Polarity (3-2-1-1-0)

[Service]
Type=oneshot
EnvironmentFile=${ETC}/sprava/repozitar.env
StateDirectory=polarita-offsite-retence
StateDirectoryMode=0700
CacheDirectory=polarita-offsite-retence
CacheDirectoryMode=0700
RuntimeDirectory=polarita-offsite-retence
RuntimeDirectoryMode=0700
Environment=TMPDIR=/var/cache/polarita-offsite-retence/tmp
Environment=XDG_CACHE_HOME=/var/cache/polarita-offsite-retence
Environment=GOMAXPROCS=2
Environment=GOMEMLIMIT=256MiB
ExecStart=/usr/local/bin/polarita-offsite-retence.sh
ExecStopPost=/bin/chown -R ${USER_NAME}:${USER_NAME} ${DATA_ROOT}/data
NoNewPrivileges=true
ProtectSystem=strict
ProtectHome=true
PrivateTmp=true
UMask=0077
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
