#!/bin/sh
set -eu

if [ -n "${VNC_PASSWORD:-}" ] && [ "${#VNC_PASSWORD}" -lt 8 ]; then
  echo "configuration error: VNC_PASSWORD must have at least 8 characters" >&2
  exit 64
fi

if [ -n "${CONTROL_TOKEN:-}" ] && [ "${#CONTROL_TOKEN}" -lt 12 ]; then
  echo "configuration error: CONTROL_TOKEN must have at least 12 characters" >&2
  exit 64
fi

if [ -n "${VIRDES_MCP_EXTERNAL_LISTEN:-}" ] && { [ -z "${VIRDES_MCP_TOKEN:-}" ] || [ "${#VIRDES_MCP_TOKEN}" -lt 16 ]; }; then
  echo "configuration error: VIRDES_MCP_EXTERNAL_LISTEN requires VIRDES_MCP_TOKEN of at least 16 characters" >&2
  exit 64
fi

case "${VIRDES_PROFILE:-dev}" in
  dev|demo) ;;
  *)
    echo "configuration error: VIRDES_PROFILE must be dev or demo" >&2
    exit 64
    ;;
esac

case "${VIRDES_TAKEOVER:-button}" in
  button|click|locked) ;;
  *)
    echo "configuration error: VIRDES_TAKEOVER must be button, click, or locked" >&2
    exit 64
    ;;
esac

case "${VIRDES_CONTAINERS:-false}" in
  true|false) ;;
  *)
    echo "configuration error: VIRDES_CONTAINERS must be true or false" >&2
    exit 64
    ;;
esac

python3 -I "$(dirname "$0")/../control/embed.py"
python3 -I "$(dirname "$0")/../control/idle.py"
