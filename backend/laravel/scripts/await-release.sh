#!/bin/sh
# Supervisor runs this as application. Only the release runner can write
# the marker in the root-owned, container-local directory.
set -eu
if [ "${HYDRO_RELEASE_REQUIRED:-0}" = 1 ]; then
    : "${HYDRO_RELEASE_ID:?Missing production release id}"
    while [ "$(cat /etc/hydro/approved 2>/dev/null || true)" != "$HYDRO_RELEASE_ID" ]; do
        sleep 1
    done
    php artisan release:check
fi
exec "$@"
