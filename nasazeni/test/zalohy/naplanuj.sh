#!/bin/bash
set -euo pipefail
[[ $(hostname -s) == polarita-hq ]]
src=$(cd "$(dirname "$0")" && pwd)
[[ $src =~ ^/srv/polarita/infra/(stavba|releases)/[0-9a-f]{40}/nasazeni/test/zalohy$ ]]
tmp=$(mktemp -d)
trap 'rm -r -- "$tmp"' EXIT
for phase in sber obnova hovory; do
    cmd=sber.py
    timeout_line="TimeoutStartSec=50min"
    nice_line="Nice=5"
    io_prio_line="IOSchedulingPriority=2"
    if [[ $phase == obnova ]]; then
        cmd=obnov.py
        timeout_line="TimeoutStartSec=120min"
        nice_line="Nice=0"
        io_prio_line="IOSchedulingPriority=4"
    fi
    if [[ $phase == hovory ]]; then
        cmd=hovory_sber.py
        nice_line="Nice=10"
        io_prio_line="IOSchedulingPriority=5"
    fi
    unit=polarita-restic-$phase
    cat >"$tmp/$unit.service" <<UNIT
[Unit]
Description=Restic TEST – $phase uvnitř polarita-hq
After=incus.service
RequiresMountsFor=/srv/polarita/backups/restic-test /srv/polarita/infra/restic-test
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
systemctl daemon-reload
systemctl enable --now polarita-restic-sber.timer polarita-restic-obnova.timer polarita-restic-hovory.timer
systemctl is-active --quiet polarita-restic-sber.timer
systemctl is-active --quiet polarita-restic-obnova.timer
