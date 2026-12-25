#!/bin/sh
set -eu

# Home ownership repair: chown the home tree to desktop without dereferencing
# symlinks (chown -h) and without crossing into a bind mount. The project path
# is pruned only when it is actually a mountpoint, independent of
# VIRDES_PROJECT_MOUNT: an ordinary directory there is repaired like the rest
# of the home tree, while -xdev remains as a second guard for cross-device
# mounts that share no path prefix.
if mountpoint -q /home/desktop/workspace/host-project; then
  find /home/desktop -xdev \
    \( -path /home/desktop/workspace/host-project -prune \) -o \
    -exec chown -h desktop:desktop {} +
else
  find /home/desktop -xdev -exec chown -h desktop:desktop {} +
fi
