#!/bin/sh
# Записывает bearer token для webhook → Laravel до старта Alertmanager.
set -eu

TOKEN_FILE=/alertmanager/webhook_token
if [ "${ALERTMANAGER_EXTERNAL_REQUIRED:-0}" = 1 ]; then
    : "${ALERTMANAGER_WEBHOOK_SECRET:?Laravel webhook secret required}"
    : "${ALERTMANAGER_EXTERNAL_TOKEN:?External bearer token required}"
    case "${ALERTMANAGER_EXTERNAL_URL:-}" in
        https://?*) ;;
        *) echo "External HTTPS receiver required" >&2; exit 1 ;;
    esac
    if [ "$ALERTMANAGER_EXTERNAL_TOKEN" = "$ALERTMANAGER_WEBHOOK_SECRET" ]; then
        echo "Use a separate external bearer token" >&2
        exit 1
    fi
    umask 077
    TOKEN_FILE=/tmp/hydro-laravel-token
    printf '%s' "$ALERTMANAGER_EXTERNAL_TOKEN" > /tmp/hydro-external-token
    printf '%s' "$ALERTMANAGER_EXTERNAL_URL" > /tmp/hydro-external-url
    unset ALERTMANAGER_EXTERNAL_TOKEN ALERTMANAGER_EXTERNAL_URL
fi

if [ -n "${ALERTMANAGER_WEBHOOK_SECRET:-}" ]; then
    umask 077
    printf '%s' "${ALERTMANAGER_WEBHOOK_SECRET}" > "${TOKEN_FILE}"
else
    echo "warning: ALERTMANAGER_WEBHOOK_SECRET is empty; webhook bearer file not written" >&2
fi

unset ALERTMANAGER_WEBHOOK_SECRET
exec /bin/alertmanager "$@"
