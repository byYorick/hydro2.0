#!/bin/sh
# Read-only external probe. Run in db as the postgres OS user.
set -eu
min_kib=${1:?specify minimum free KiB}
case "$min_kib" in *[!0-9]*|0) exit 1 ;; esac
psql -X -v ON_ERROR_STOP=1 -U "$POSTGRES_USER" -d "$POSTGRES_DB" -c \
    'SELECT archived_count, last_archived_wal, last_archived_time,
            failed_count, last_failed_wal, last_failed_time FROM pg_stat_archiver'
status=0
for dir in /wal_archive "$PGDATA/pg_wal"; do
    free=$(df -Pk "$dir" | awk 'END {print $4}')
    echo "$dir free_KiB=$free"
    [ -w "$dir" ] && [ "$free" -ge "$min_kib" ] || status=1
done
set -- "$PGDATA"/pg_wal/archive_status/*.ready
if [ -e "$1" ]; then
    echo "ready=$#"
    status=1
else
    echo "ready=0"
fi
exit "$status"
