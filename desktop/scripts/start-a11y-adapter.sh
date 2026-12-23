#!/bin/sh
# Accessibility adapter launcher: shares the desktop storage environment
# with the XFCE session, then runs the adapter as the desktop user.
set -eu

. /opt/relay/scripts/desktop-storage-env.sh
exec /usr/bin/python3 /opt/relay/control/a11y_service.py
