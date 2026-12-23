#!/bin/sh
set -eu

# Optional host-project mount (#4): remap the desktop identity and verify the
# mount before any desktop process starts. Account records are rewritten in
# place so no file under the mount is ever chowned; usermod is deliberately
# not used because it can traverse the home directory.
if [ "${RELAY_PROJECT_MOUNT:-false}" != "true" ]; then
  exit 0
fi

relay_project_uid=${RELAY_DESKTOP_UID:-1000}
relay_project_gid=${RELAY_DESKTOP_GID:-1000}

# Strict decimal ID: digits only, no leading zeroes except single digits,
# range 1..4294967294. awk compares numerically as doubles, so oversized
# inputs cannot wrap into a valid-looking value the way shell arithmetic can.
relay_id_valid() {
  RELAY_CHECK_ID="$1" awk '
    BEGIN {
      id = ENVIRON["RELAY_CHECK_ID"]
      if (id !~ /^[0-9]+$/) exit 1
      if (length(id) > 1 && substr(id, 1, 1) == "0") exit 1
      n = id + 0
      if (n < 1 || n > 4294967294) exit 1
      exit 0
    }'
}
if ! relay_id_valid "$relay_project_uid" || ! relay_id_valid "$relay_project_gid"; then
  echo "Relay: invalid desktop UID or GID" >&2
  exit 1
fi

relay_desktop_uid=$(awk -F: '$1 == "desktop" { print $3; exit }' /etc/passwd)
relay_desktop_gid=$(awk -F: '$1 == "desktop" { print $3; exit }' /etc/group)

# UID conflicts are checked only against other passwd UIDs and GID conflicts
# only against other group GIDs; the desktop identity's own current IDs stay
# allowed, and an ID used solely in the other namespace does not conflict.
relay_uid_conflict() {
  awk -F: -v id="$1" '$3 == id && $1 != "desktop" { found = 1 } END { exit(found ? 0 : 1) }' /etc/passwd
}
relay_gid_conflict() {
  awk -F: -v id="$1" '$3 == id && $1 != "desktop" { found = 1 } END { exit(found ? 0 : 1) }' /etc/group
}
if relay_uid_conflict "$relay_project_uid" || relay_gid_conflict "$relay_project_gid"; then
  echo "Relay: desktop UID or GID conflicts with an existing account or group" >&2
  exit 1
fi

if [ "$relay_project_uid" != "$relay_desktop_uid" ] || [ "$relay_project_gid" != "$relay_desktop_gid" ]; then
  awk -F: -v u="$relay_project_uid" -v g="$relay_project_gid" 'BEGIN { OFS = ":" } $1 == "desktop" { $3 = u; $4 = g } { print }' /etc/passwd > /etc/passwd.relay \
    && cat /etc/passwd.relay > /etc/passwd && rm -f /etc/passwd.relay
  awk -F: -v g="$relay_project_gid" 'BEGIN { OFS = ":" } $1 == "desktop" { $3 = g } { print }' /etc/group > /etc/group.relay \
    && cat /etc/group.relay > /etc/group && rm -f /etc/group.relay
fi

relay_project_root=/home/desktop/workspace/host-project
if ! mountpoint -q "$relay_project_root" || \
   ! runuser -u desktop -- sh -c 'test -w "$1"' relay-probe "$relay_project_root"; then
  echo "Relay: project mount is missing or not writable by the desktop user" >&2
  exit 1
fi

unset relay_project_uid relay_project_gid relay_id_valid relay_desktop_uid relay_desktop_gid \
  relay_uid_conflict relay_gid_conflict relay_project_root
