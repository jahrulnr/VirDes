#!/bin/sh
# Shared desktop-user storage and cache locations. Sourced by the XFCE
# session launcher and the accessibility adapter wrapper so GUI apps,
# terminal shells, and package/tool caches all land under the desktop home.
# Never source this for relayapi, root, or coddy services.

XDG_CACHE_HOME=/home/desktop/.cache
TMPDIR=/home/desktop/.cache/tmp
npm_config_cache=/home/desktop/.cache/npm
PIP_CACHE_DIR=/home/desktop/.cache/pip
GOCACHE=/home/desktop/.cache/go-build
GOMODCACHE=/home/desktop/.cache/go-mod
PLAYWRIGHT_BROWSERS_PATH=/home/desktop/.cache/ms-playwright

export XDG_CACHE_HOME TMPDIR npm_config_cache PIP_CACHE_DIR \
  GOCACHE GOMODCACHE PLAYWRIGHT_BROWSERS_PATH
