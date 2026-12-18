#!/bin/bash
set -euo pipefail
[[ $(hostname -s) == polarita-hq ]]
src=$(cd "$(dirname "$0")" && pwd)
[[ $src =~ ^/srv/polarita/infra/(stavba|releases)/[0-9a-f]{40}/nasazeni/test/zalohy$ ]]
tmp=$(mktemp -d)
trap 'rm -r -- "$tmp"' EXIT
for phase in sber obnova hovory; do
    cmd=sber.py
    timeout_line="TimeoutStartSec=300min"
    unit_extra="OnSuccess=polarita-restic-offsite.service"
    nice_line="Nice=5"
    io_prio_line="IOSchedulingPriority=2"
    if [[ $phase == obnova ]]; then
        cmd=obnov.py
        timeout_line="TimeoutStartSec=120min"
        unit_extra=""
        nice_line="Nice=0"
        io_prio_line="IOSchedulingPriority=4"
    fi
    if [[ $phase == hovory ]]; then
        cmd=hovory_sber.py
        timeout_line="TimeoutStartSec=90min"
        unit_extra=""
        nice_line="Nice=10"
        io_prio_line="IOSchedulingPriority=5"
    fi
    unit=polarita-restic-$phase
    cat >"$tmp/$unit.service" <<UNIT
[Unit]
Description=Restic TEST – $phase uvnitř polarita-hq
After=incus.service
RequiresMountsFor=/srv/polarita/backups/restic-test /srv/polarita/infra/restic-test
${unit_extra:+$unit_extra}
[Service]
Type=oneshot
ExecStart=/usr/bin/python3 $src/$cmd
$timeout_line
$nice_line
IOSchedulingClass=best-effort
$io_prio_line
UMask=0077
UNIT
    install -m 0644 "$tmp/$unit.service" "$src/$unit.timer" /etc/systemd/system/
done
cat >"$tmp/polarita-wal-offsite.service" <<UNIT
[Unit]
Description=Průběžná 10minutová off-site replikace PostgreSQL WAL (RPO <= 15 min)
After=network-online.target tailscaled.service incus.service
Wants=network-online.target
RequiresMountsFor=/srv/polarita/backups/restic-test /srv/polarita/infra/restic-test
[Service]
Type=oneshot
ExecStart=/usr/bin/python3 $src/wal_offsite_sync.py
TimeoutStartSec=8min
Nice=5
IOSchedulingClass=best-effort
IOSchedulingPriority=4
UMask=0077
UNIT
install -m 0644 "$tmp/polarita-wal-offsite.service" "$src/polarita-wal-offsite.timer" /etc/systemd/system/
systemctl daemon-reload
systemctl enable --now polarita-restic-sber.timer polarita-restic-obnova.timer polarita-restic-hovory.timer polarita-wal-offsite.timer
systemctl is-active --quiet polarita-restic-sber.timer
systemctl is-active --quiet polarita-restic-obnova.timer
systemctl is-active --quiet polarita-wal-offsite.timer
