#!/bin/sh
# Run Bookdozer as PUID:PGID (default 1000:1000). Volumes that Docker created as root are handed over
# to that user once; existing audiobook trees are not chowned recursively.
set -e
PUID="${PUID:-1000}"
PGID="${PGID:-1000}"
if [ "$(id -u)" = "0" ]; then
    for dir in /data /audiobooks; do
        mkdir -p "$dir"
        if [ "$(stat -c %u "$dir")" != "$PUID" ]; then
            chown "$PUID:$PGID" "$dir" 2>/dev/null || echo "Note: cannot chown $dir; make it writable for uid $PUID." >&2
        fi
    done
    exec setpriv --reuid="$PUID" --regid="$PGID" --clear-groups "$@"
fi
exec "$@"
