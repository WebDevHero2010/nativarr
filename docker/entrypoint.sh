#!/bin/sh
# Run as PUID/PGID (like linuxserver.io images) and give that user access to the Intel GPU.
set -e

PUID="${PUID:-0}"
PGID="${PGID:-0}"

mkdir -p /config /cache

if [ "$(id -u)" = "0" ] && [ "$PUID" != "0" ]; then
  GROUPS_LIST="$PGID"
  for dev in /dev/dri/renderD* /dev/dri/card*; do
    [ -e "$dev" ] || continue
    gid="$(stat -c %g "$dev")"
    case ",$GROUPS_LIST," in *",$gid,"*) ;; *) GROUPS_LIST="$GROUPS_LIST,$gid" ;; esac
  done
  chown -R "$PUID:$PGID" /config /cache 2>/dev/null || true
  echo "Starting Directarr as $PUID:$PGID (groups $GROUPS_LIST)"
  exec setpriv --reuid="$PUID" --regid="$PGID" --groups="$GROUPS_LIST" --inh-caps=-all "$@"
fi

echo "Starting Directarr as $(id -u):$(id -g)"
exec "$@"
