#!/bin/sh
# Accessibility adapter launcher: shares the desktop storage environment
# with the XFCE session, then runs the adapter as the desktop user.
set -eu

. /opt/virdes/scripts/desktop-storage-env.sh
exec /usr/bin/python3 /opt/virdes/control/a11y_service.py
