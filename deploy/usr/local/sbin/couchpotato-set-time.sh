#!/bin/sh
set -eu
EPOCH="${1:-}"
case "$EPOCH" in
  ''|*[!0-9]*) echo "invalid epoch" >&2; exit 2 ;;
esac
if [ "$EPOCH" -lt 1704067200 ] || [ "$EPOCH" -gt 4102444800 ]; then
  echo "epoch out of range" >&2
  exit 2
fi
date -u -s "@$EPOCH" >/dev/null
mkdir -p /var/lib/couchpotato
echo "$EPOCH" > /var/lib/couchpotato/last-time.tmp
mv /var/lib/couchpotato/last-time.tmp /var/lib/couchpotato/last-time
