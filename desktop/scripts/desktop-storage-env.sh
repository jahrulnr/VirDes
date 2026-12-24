#!/bin/sh
# Shared desktop-user storage and cache locations. Sourced by the XFCE
# session launcher, the accessibility adapter wrapper, and the login-shell
# profile drop-in so GUI apps, terminal shells, and package/tool caches all
# land under the desktop home. Also puts the mise shims on PATH so language
# tools installed by relay-install resolve in every shell. Never source this
# for relayapi, root, or coddy services.

XDG_CACHE_HOME=/home/desktop/.cache
TMPDIR=/home/desktop/.cache/tmp
npm_config_cache=/home/desktop/.cache/npm
PIP_CACHE_DIR=/home/desktop/.cache/pip
GOCACHE=/home/desktop/.cache/go-build
GOMODCACHE=/home/desktop/.cache/go-mod
PLAYWRIGHT_BROWSERS_PATH=/home/desktop/.cache/ms-playwright
MISE_SHIMS=/home/desktop/.local/share/mise/shims

case ":$PATH:" in
  *":$MISE_SHIMS:"*) ;;
  *) PATH="$MISE_SHIMS:$PATH" ;;
esac

export XDG_CACHE_HOME TMPDIR npm_config_cache PIP_CACHE_DIR \
  GOCACHE GOMODCACHE PLAYWRIGHT_BROWSERS_PATH PATH
