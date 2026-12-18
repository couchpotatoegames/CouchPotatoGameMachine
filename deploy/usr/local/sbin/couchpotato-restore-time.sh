#!/bin/sh
set -eu
FILE="/var/lib/couchpotato/last-time"
[ -r "$FILE" ] || exit 0
EPOCH=$(tr -cd '0-9' < "$FILE" | head -c 20)
case "$EPOCH" in
  ''|*[!0-9]*) exit 0 ;;
esac
[ "$EPOCH" -ge 1704067200 ] || exit 0
NOW=$(date +%s 2>/dev/null || echo 0)
if [ "$NOW" -lt "$EPOCH" ]; then
  date -u -s "@$EPOCH" >/dev/null 2>&1 || true
fi
