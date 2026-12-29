#!/bin/sh
# Production DB entrypoint, including restarts with existing PGDATA.
set -eu
if [ "$1" = postgres ]; then
    # Change only the dedicated volume root. Never rewrite existing segments.
    chown postgres:postgres /wal_archive
    chmod 0700 /wal_archive
    # The source bind mount may be readable only by root (checkout umask 077).
    install -m 0555 /wal_archive.sh /usr/local/bin/wal_archive.sh
    install -m 0555 /wal_status.sh /usr/local/bin/wal_status.sh
fi
exec docker-entrypoint.sh "$@"
