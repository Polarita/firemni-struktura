#!/bin/bash
# Lehký 10minutový sběr čerstvého PostgreSQL WAL segmentu pro průběžnou off-site replikaci (RPO <= 15 min).
set -euo pipefail
[[ $(hostname -s) == postgres-test && $EUID == 0 ]]
exec 8>/run/polarita-wal.lock
flock -w 300 8
pg=(runuser -u postgres --)
sql=("${pg[@]}" psql -XqAt -v ON_ERROR_STOP=1 -d postgres)
backrest=("${pg[@]}" pgbackrest --config=/etc/pgbackrest/polarita.conf --stanza=polarita)
# Pokud ještě neexistuje žádná základní záloha pgBackRest, nejprve založ úplnou zálohu.
if ! "${backrest[@]}" info --output=json | python3 -c 'import json,sys; sys.exit(not json.load(sys.stdin)[0]["backup"])'; then
    "${backrest[@]}" --type=full backup
fi
target="polarita_$(tr -d - </proc/sys/kernel/random/uuid)"
[[ $target =~ ^polarita_[a-f0-9]{32}$ ]]
# Čerstvá prázdná transakce zapíše aktuální UTC čas commitu do WAL a přepne segment do archivu pgBackRest.
"${sql[@]}" -c "BEGIN; SELECT pg_current_xact_id(); COMMIT;" >/dev/null
flush_utc=$(date -u +%Y-%m-%dT%H:%M:%SZ)
before=$("${sql[@]}" -c "SELECT pg_create_restore_point('$target')")
after=$("${sql[@]}" -c "SELECT pg_create_restore_point('${target}_po')")
wal=$("${sql[@]}" -c "SELECT pg_walfile_name('$after')")
"${sql[@]}" -c 'SELECT pg_switch_wal()' >/dev/null
[[ $wal =~ ^[0-9A-F]{24}$ ]]
dir=$("${pg[@]}" mktemp -d /var/tmp/polarita-wal-offsite-XXXXXXXX)
trap 'rm -rf -- "$dir"' EXIT
for i in {1..45}; do
    if "${backrest[@]}" archive-get "$wal" "$dir/segment" >/dev/null 2>&1; then break; fi
    sleep 1
done
[[ -s $dir/segment && $before =~ ^[0-9A-F]+/[0-9A-F]+$ && $after =~ ^[0-9A-F]+/[0-9A-F]+$ ]]
wal_sha=$(sha256sum "$dir/segment" | awk '{print $1}')
echo "$target $before $after $wal $flush_utc $wal_sha"
