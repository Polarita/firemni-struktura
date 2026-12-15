#!/bin/bash
# Druhý PostgreSQL uvnitř dočasné instance ověří skutečné zastavení před pozdějším WAL záznamem.
set -euo pipefail
[[ $(hostname -s) =~ ^restic-obnova-[a-f0-9]{12}$ && $(ls /sys/class/net) == lo && $EUID == 0 ]]
source_dir=/var/tmp/obnova-polarita
remote_wal_dir="$source_dir/remote-wal"
work=/var/lib/postgresql/obnova-pitr
pg=(runuser -u postgres --)
install -d -m 0700 -o postgres -g postgres "$work" "$work/db" "$work/repo" "$work/socket" "$work/spool" "$work/lock" "$work/log"
pitr_source="snapshot-pgbackrest"
if [[ -f "$remote_wal_dir/pitr-cil.txt" && -d "$remote_wal_dir/backup" && -d "$remote_wal_dir/archive" ]]; then
    read -r target before after <"$remote_wal_dir/pitr-cil.txt"
    cp -a "$remote_wal_dir/backup" "$work/repo/"
    cp -a "$remote_wal_dir/archive" "$work/repo/"
    chown -R postgres:postgres "$work/repo"
    rm -rf "$remote_wal_dir" "$source_dir/pgbackrest.tar"
    pitr_source="remote-offsite-wal-archiv"
else
    read -r target before after <"$source_dir/pitr-cil.txt"
    "${pg[@]}" tar --no-same-owner -xf - -C "$work/repo" <"$source_dir/pgbackrest.tar"
    rm -f "$source_dir/pgbackrest.tar"
fi
[[ $target =~ ^polarita_[a-f0-9]{32}$ && $before =~ ^[0-9A-F]+/[0-9A-F]+$ && $after =~ ^[0-9A-F]+/[0-9A-F]+$ ]]
cat >"$work/pgbackrest.conf" <<CONF
[global]
repo1-path=$work/repo
process-max=2
archive-async=y
spool-path=$work/spool
lock-path=$work/lock
log-path=$work/log
log-level-console=warn
log-level-file=off
[polarita]
pg1-path=$work/db
CONF
chmod 0644 "$work/pgbackrest.conf"
restore_set=()
if [[ -L "$work/repo/backup/polarita/latest" ]]; then
    latest_label=$(readlink "$work/repo/backup/polarita/latest")
    if [[ -n "$latest_label" && "$latest_label" != */* ]]; then
        restore_set=(--set="$latest_label")
    fi
fi
"${pg[@]}" pgbackrest --config="$work/pgbackrest.conf" --stanza=polarita "${restore_set[@]}" --type=name --target="$target" --target-action=pause restore
cat >"$work/postgresql.conf" <<CONF
listen_addresses = ''
port = 55432
unix_socket_directories = '$work/socket'
hba_file = '$work/pg_hba.conf'
ident_file = '$work/pg_ident.conf'
ssl = off
shared_buffers = '128MB'
max_connections = 128
fsync = off
full_page_writes = off
synchronous_commit = off
checkpoint_timeout = '30min'
max_wal_size = '2GB'
archive_mode = off
hot_standby = on
CONF
echo 'local all postgres peer' >"$work/pg_hba.conf"
touch "$work/pg_ident.conf"
chmod 0644 "$work"/{postgresql,pg_hba,pg_ident}.conf
ctl=("${pg[@]}" /usr/lib/postgresql/18/bin/pg_ctl -D "$work/db")
"${ctl[@]}" -w start -t 180 -l "$work/restore.log" -o "-c config_file=$work/postgresql.conf" || { tail -n 20 "$work/restore.log" >&2; exit 1; }
trap '"${ctl[@]}" -m fast -w stop >/dev/null' EXIT
sql=("${pg[@]}" psql -XqAt -v ON_ERROR_STOP=1 -h "$work/socket" -p 55432)
pitr_diag_fail() {
    local reason="$1"
    local diag=""
    diag=$(timeout 15 "${sql[@]}" -d postgres -c "SELECT pg_is_in_recovery(), CASE WHEN pg_is_in_recovery() THEN pg_get_wal_replay_pause_state() ELSE 'not_in_recovery' END, pg_last_wal_replay_lsn()" 2>&1 || true)
    echo "PITR kontrola selhala ($reason): stav=$diag ocekavano=[$before, $after)" >&2
    tail -n 20 "$work/restore.log" >&2 || true
    exit 1
}
pitr_wait_limit="${POLARITA_PITR_WAIT_SECONDS:-600}"
deadline=$((SECONDS + pitr_wait_limit))
paused_in_time=0
while (( SECONDS < deadline )); do
    rem=$((deadline - SECONDS))
    if (( rem <= 0 )); then
        break
    fi
    rc_poll=0
    pstate=$(timeout "$rem" "${sql[@]}" -d postgres -c "SELECT pg_is_in_recovery()::text || '|' || CASE WHEN pg_is_in_recovery() THEN pg_get_wal_replay_pause_state() ELSE 'not_in_recovery' END") || rc_poll=$?
    if (( rc_poll == 124 )); then
        pitr_diag_fail "wait_deadline_exceeded"
    elif (( rc_poll != 0 )); then
        pitr_diag_fail "psql_poll_error"
    fi
    if [[ "$pstate" == "true|paused" || "$pstate" == "t|paused" ]]; then
        if (( SECONDS <= deadline )); then
            paused_in_time=1
        fi
        break
    fi
    if [[ "$pstate" == false\|* || "$pstate" == f\|* ]]; then
        pitr_diag_fail "not_in_recovery"
    fi
    if (( SECONDS + 1 >= deadline )); then
        break
    fi
    sleep 1
done
if (( paused_in_time != 1 )); then
    pitr_diag_fail "wait_deadline_exceeded"
fi
ok_pitr=$(timeout 15 "${sql[@]}" -d postgres -c "SELECT CASE WHEN pg_is_in_recovery() THEN pg_get_wal_replay_pause_state()='paused' AND pg_last_wal_replay_lsn()>='$before'::pg_lsn AND pg_last_wal_replay_lsn()<'$after'::pg_lsn ELSE false END") || pitr_diag_fail "psql_verify_error"
if [[ "$ok_pitr" != t ]]; then
    pitr_diag_fail "lsn_or_pause_mismatch"
fi
[[ $("${sql[@]}" -d keycloak -c "SELECT count(*) FROM user_entity WHERE username='spravce'") == 1 ]]
"${sql[@]}" -d postgres -v target="$target" -v before="$before" -v after="$after" -v pitr_source="$pitr_source" >"$source_dir/pitr-meta.json" <<'SQL'
SELECT json_build_object(
    'pitr_source', :'pitr_source',
    'pitr_target', :'target',
    'pitr_before_lsn', :'before',
    'pitr_after_lsn', :'after',
    'replay_lsn', pg_last_wal_replay_lsn()::text,
    'last_xact_replay_utc', to_char(pg_last_xact_replay_timestamp() AT TIME ZONE 'UTC', 'YYYY-MM-DD"T"HH24:MI:SS.US"+00:00"'),
    'checkpoint_utc', to_char((SELECT checkpoint_time FROM pg_control_checkpoint()) AT TIME ZONE 'UTC', 'YYYY-MM-DD"T"HH24:MI:SS.US"+00:00"')
)::text;
SQL
chmod 0644 "$source_dir/pitr-meta.json"
echo 'pgBackRest obnovil z Restic kopie databázi Keycloak v zadaném bodě WAL. Pozdější WAL záznam se do obnovené databáze nepromítl.'
