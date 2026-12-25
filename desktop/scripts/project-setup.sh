#!/bin/sh
set -eu

# Optional host-project mount (#4): remap the desktop identity and verify the
# mount before any desktop process starts. Account records are rewritten in
# place so no file under the mount is ever chowned; usermod is deliberately
# not used because it can traverse the home directory.
case "${VIRDES_PROJECT_MOUNT:-false}" in
  true|write) virdes_project_access=w ;;
  read) virdes_project_access=r ;;
  *) exit 0 ;;
esac

virdes_project_uid=${VIRDES_DESKTOP_UID:-1000}
virdes_project_gid=${VIRDES_DESKTOP_GID:-1000}

# Strict decimal ID: digits only, no leading zeroes except single digits,
# range 1..4294967294. awk compares numerically as doubles, so oversized
# inputs cannot wrap into a valid-looking value the way shell arithmetic can.
virdes_id_valid() {
  VIRDES_CHECK_ID="$1" awk '
    BEGIN {
      id = ENVIRON["VIRDES_CHECK_ID"]
      if (id !~ /^[0-9]+$/) exit 1
      if (length(id) > 1 && substr(id, 1, 1) == "0") exit 1
      n = id + 0
      if (n < 1 || n > 4294967294) exit 1
      exit 0
    }'
}
if ! virdes_id_valid "$virdes_project_uid" || ! virdes_id_valid "$virdes_project_gid"; then
  echo "VirDes: invalid desktop UID or GID" >&2
  exit 1
fi

virdes_desktop_uid=$(awk -F: '$1 == "desktop" { print $3; exit }' /etc/passwd)
virdes_desktop_gid=$(awk -F: '$1 == "desktop" { print $3; exit }' /etc/group)

# UID conflicts are checked only against other passwd UIDs and GID conflicts
# only against other group GIDs; the desktop identity's own current IDs stay
# allowed, and an ID used solely in the other namespace does not conflict.
virdes_uid_conflict() {
  awk -F: -v id="$1" '$3 == id && $1 != "desktop" { found = 1 } END { exit(found ? 0 : 1) }' /etc/passwd
}
virdes_gid_conflict() {
  awk -F: -v id="$1" '$3 == id && $1 != "desktop" { found = 1 } END { exit(found ? 0 : 1) }' /etc/group
}
if virdes_uid_conflict "$virdes_project_uid" || virdes_gid_conflict "$virdes_project_gid"; then
  echo "VirDes: desktop UID or GID conflicts with an existing account or group" >&2
  exit 1
fi

if [ "$virdes_project_uid" != "$virdes_desktop_uid" ] || [ "$virdes_project_gid" != "$virdes_desktop_gid" ]; then
  awk -F: -v u="$virdes_project_uid" -v g="$virdes_project_gid" 'BEGIN { OFS = ":" } $1 == "desktop" { $3 = u; $4 = g } { print }' /etc/passwd > /etc/passwd.virdes \
    && cat /etc/passwd.virdes > /etc/passwd && rm -f /etc/passwd.virdes
  awk -F: -v g="$virdes_project_gid" 'BEGIN { OFS = ":" } $1 == "desktop" { $3 = g } { print }' /etc/group > /etc/group.virdes \
    && cat /etc/group.virdes > /etc/group && rm -f /etc/group.virdes
fi

virdes_project_root=/home/desktop/workspace/host-project
if ! mountpoint -q "$virdes_project_root" || \
   ! runuser -u desktop -- sh -c 'test "-$1" "$2"' virdes-probe "$virdes_project_access" "$virdes_project_root"; then
  if [ "$virdes_project_access" = r ]; then
    echo "VirDes: project mount is missing or not readable by the desktop user" >&2
  else
    echo "VirDes: project mount is missing or not writable by the desktop user" >&2
  fi
  exit 1
fi

unset virdes_project_uid virdes_project_gid virdes_id_valid virdes_desktop_uid virdes_desktop_gid \
  virdes_uid_conflict virdes_gid_conflict virdes_project_root virdes_project_access
