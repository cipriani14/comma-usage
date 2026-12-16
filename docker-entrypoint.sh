#!/bin/sh
set -e

# When started as root, make the data volume writable by PUID:PGID and drop
# privileges, so the application itself never runs as root. Unraid's
# defaults are 99 (nobody) and 100 (users).
if [ "$(id -u)" = "0" ]; then
    PUID="${PUID:-99}"
    PGID="${PGID:-100}"
    if [ "$PUID" = "0" ]; then
        echo "Refusing to run as root (PUID=0). Set PUID to a non-root user ID." >&2
        exit 1
    fi
    mkdir -p /data
    chown -R "$PUID:$PGID" /data
    exec setpriv --reuid="$PUID" --regid="$PGID" --clear-groups "$@"
fi

exec "$@"
