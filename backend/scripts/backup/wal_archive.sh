#!/bin/sh
# PostgreSQL supplies %p relative to PGDATA. Keep retention outside the archiver.
set -eu
umask 077
source_path=${1:?missing WAL path}
dir=${WAL_ARCHIVE_DIR:-/wal_archive}
name=${source_path##*/}
target=$dir/$name
[ -f "$source_path" ] && [ -s "$source_path" ] || exit 1

if [ ! -e "$target" ]; then
    tmp=$(mktemp "$dir/.$name.XXXXXX")
    trap 'rm -f "$tmp"' EXIT
    cp "$source_path" "$tmp"
    sync "$tmp"
    # Publish atomically without replacing a concurrent writer.
    ln -T "$tmp" "$target" || [ -f "$target" ]
fi
if [ -L "$target" ] || [ ! -f "$target" ] || ! cmp -s "$source_path" "$target"; then
    echo "WAL archive conflict or unreadable segment: $name" >&2
    exit 1
fi
# Also sync on retry after an interrupted publication.
sync "$target"
sync "$dir"
