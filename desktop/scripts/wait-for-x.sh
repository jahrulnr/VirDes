#!/bin/sh
set -eu

virdes_attempt=0
until xdpyinfo -display "${DISPLAY:-:0}" >/dev/null 2>&1; do
  virdes_attempt=$((virdes_attempt + 1))
  if [ "$virdes_attempt" -ge 100 ]; then
    echo "X display did not become ready" >&2
    exit 1
  fi
  sleep 0.1
done
exec "$@"
