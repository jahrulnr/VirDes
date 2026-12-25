#!/bin/sh
set -eu

# Behavioral checks for the #4 project mount/identity startup path. Runs the
# real desktop/scripts/project-setup.sh and home-ownership.sh inside disposable
# containers against scratch data. The only host path touched is a mktemp
# scratch project created and removed by this script; no owner data or real
# project is read or modified.
#
# Usage: tests/project-mount-check.sh IMAGE

IMAGE=${1:?usage: $0 IMAGE}
WORK=$(mktemp -d /tmp/virdes-project-check.XXXXXX)
trap 'rm -rf "$WORK"' EXIT
mkdir -p "$WORK/project/sub"
chmod 777 "$WORK/project" "$WORK/project/sub"
echo sentinel > "$WORK/project/sentinel.txt"
echo nested > "$WORK/project/sub/nested.txt"
chmod 644 "$WORK/project/sentinel.txt" "$WORK/project/sub/nested.txt"
HOST_IDS=$(stat -c '%u:%g:%a' "$WORK/project/sentinel.txt")

fails=0
expect() { # desc want got
  if [ "$2" = "$3" ]; then
    echo "ok   - $1"
  else
    echo "FAIL - $1 (want [$2] got [$3])"
    fails=$((fails + 1))
  fi
}
expect_rc() { # desc want_rc got_rc
  if [ "$2" = "$3" ]; then
    echo "ok   - $1"
  else
    echo "FAIL - $1 (want rc=$2 got rc=$3)"
    fails=$((fails + 1))
  fi
}
run() { # prints "rc|output"
  rc=0
  out=$("$@" 2>&1) || rc=$?
  printf '%s|%s' "$rc" "$out"
}

echo "== mount prune: bind-mounted project stays untouched =="
res=$(run docker run --rm --entrypoint sh \
  -v "$WORK/project:/home/desktop/workspace/host-project" \
  -e VIRDES_PROJECT_MOUNT=true -e VIRDES_DESKTOP_UID=12345 -e VIRDES_DESKTOP_GID=12346 \
  "$IMAGE" -c '
    /opt/virdes/scripts/project-setup.sh &&
    /opt/virdes/scripts/home-ownership.sh &&
    grep "^desktop" /etc/passwd &&
    runuser -u desktop -- sh -c "echo made > /home/desktop/workspace/host-project/created.txt" &&
    stat -c "sentinel=%u:%g:%a" /home/desktop/workspace/host-project/sentinel.txt
  ')
rc=${res%%|*}; out=${res#*|}
expect_rc "project+ownership setup exits 0" 0 "$rc"
echo "$out" | grep -q 'desktop:x:12345:12346' \
  && echo "ok   - desktop remapped to 12345:12346" \
  || { echo "FAIL - remap missing: $out"; fails=$((fails + 1)); }
expect "mounted sentinel keeps host ids inside container" "$HOST_IDS" "$(echo "$out" | sed -n 's/^sentinel=//p')"
after=$(stat -c '%u:%g:%a' "$WORK/project/sentinel.txt")
expect "host sentinel file unchanged" "$HOST_IDS" "$after"
created=$(stat -c '%u:%g' "$WORK/project/created.txt" 2>/dev/null || echo missing)
expect "desktop-created file lands as 12345:12346 on host" "12345:12346" "$created"

echo "== read-only mount for the launcher =="
res=$(run docker run --rm --entrypoint sh \
  -v "$WORK/project:/home/desktop/workspace/host-project:ro" \
  -e VIRDES_PROJECT_MOUNT=read -e VIRDES_DESKTOP_UID=12345 -e VIRDES_DESKTOP_GID=12346 \
  "$IMAGE" -c '
    /opt/virdes/scripts/project-setup.sh &&
    /opt/virdes/scripts/home-ownership.sh &&
    runuser -u desktop -- cat /home/desktop/workspace/host-project/sentinel.txt &&
    ! runuser -u desktop -- touch /home/desktop/workspace/host-project/sentinel.txt
  ')
expect_rc "read-only project is readable and not writable" 0 "${res%%|*}"

echo "== ordinary host-project directory is repaired, not skipped =="
res=$(run docker run --rm --entrypoint sh "$IMAGE" -c '
  install -d -m 0755 /home/desktop/workspace/host-project &&
  echo data > /home/desktop/workspace/host-project/ordinary.txt &&
  /opt/virdes/scripts/home-ownership.sh &&
  stat -c "%U:%G" /home/desktop/workspace/host-project/ordinary.txt
')
rc=${res%%|*}; out=${res#*|}
expect_rc "ordinary-dir ownership run exits 0" 0 "$rc"
expect "ordinary host-project content chowned to desktop" "desktop:desktop" "$out"

echo "== symlinks are never dereferenced =="
res=$(run docker run --rm --entrypoint sh "$IMAGE" -c '
  ln -s /etc/hostname /home/desktop/escape-link &&
  mkdir -p /home/desktop/workspace/host-project &&
  ln -s /etc/hostname /home/desktop/workspace/host-project/inner-escape &&
  /opt/virdes/scripts/home-ownership.sh &&
  stat -c "target=%u:%g" /etc/hostname &&
  stat -c "link=%U" /home/desktop/escape-link &&
  stat -c "innerlink=%U" /home/desktop/workspace/host-project/inner-escape
')
rc=${res%%|*}; out=${res#*|}
expect_rc "symlink run exits 0" 0 "$rc"
echo "$out" | grep -q 'target=0:0' \
  && echo "ok   - symlink target untouched" \
  || { echo "FAIL - symlink target changed: $out"; fails=$((fails + 1)); }
echo "$out" | grep -q 'link=desktop' \
  && echo "ok   - home symlink itself chowned" \
  || { echo "FAIL - symlink not chowned: $out"; fails=$((fails + 1)); }
echo "$out" | grep -q 'innerlink=desktop' \
  && echo "ok   - in-project symlink itself chowned, target safe" \
  || { echo "FAIL - inner symlink: $out"; fails=$((fails + 1)); }

echo "== UID/GID validation =="
for id in 0 00 01 007 abc 12a 1.5 -1 " 12" 4294967295 4294967296 4294967297 99999999999999999999 18446744073709551616; do
  res=$(run docker run --rm --entrypoint sh \
    -e VIRDES_PROJECT_MOUNT=true -e VIRDES_DESKTOP_UID="$id" -e VIRDES_DESKTOP_GID=12346 \
    "$IMAGE" -c '/opt/virdes/scripts/project-setup.sh')
  rc=${res%%|*}; out=${res#*|}
  if [ "$rc" -ne 0 ] && echo "$out" | grep -q 'VirDes: invalid desktop UID or GID'; then
    echo "ok   - uid '$id' rejected"
  else
    echo "FAIL - uid '$id' rc=$rc out=$out"
    fails=$((fails + 1))
  fi
done
for id in 0 00 abc 4294967295 99999999999999999999; do
  res=$(run docker run --rm --entrypoint sh \
    -e VIRDES_PROJECT_MOUNT=true -e VIRDES_DESKTOP_UID=12345 -e VIRDES_DESKTOP_GID="$id" \
    "$IMAGE" -c '/opt/virdes/scripts/project-setup.sh')
  rc=${res%%|*}; out=${res#*|}
  if [ "$rc" -ne 0 ] && echo "$out" | grep -q 'VirDes: invalid desktop UID or GID'; then
    echo "ok   - gid '$id' rejected"
  else
    echo "FAIL - gid '$id' rc=$rc out=$out"
    fails=$((fails + 1))
  fi
done
for pair in "40001 40002" "4294967294 4294967294" "1001 1001" "1002 1002" "1000 1000" "12345 12346"; do
  set -- $pair
  res=$(run docker run --rm --entrypoint sh \
    -v "$WORK/project:/home/desktop/workspace/host-project" \
    -e VIRDES_PROJECT_MOUNT=true -e VIRDES_DESKTOP_UID="$1" -e VIRDES_DESKTOP_GID="$2" \
    "$IMAGE" -c '/opt/virdes/scripts/project-setup.sh')
  rc=${res%%|*}; out=${res#*|}
  expect_rc "uid=$1 gid=$2 accepted" 0 "$rc"
done

echo "== conflicts are namespace-scoped =="
for pair in "911 12346" "12345 911" "12345 912"; do
  set -- $pair
  res=$(run docker run --rm --entrypoint sh \
    -e VIRDES_PROJECT_MOUNT=true -e VIRDES_DESKTOP_UID="$1" -e VIRDES_DESKTOP_GID="$2" \
    "$IMAGE" -c '/opt/virdes/scripts/project-setup.sh')
  rc=${res%%|*}; out=${res#*|}
  if [ "$rc" -ne 0 ] && echo "$out" | grep -q 'VirDes: desktop UID or GID conflicts with an existing account or group'; then
    echo "ok   - uid=$1 gid=$2 conflict rejected"
  else
    echo "FAIL - uid=$1 gid=$2 rc=$rc out=$out"
    fails=$((fails + 1))
  fi
done

echo "== mount presence and writability =="
res=$(run docker run --rm --entrypoint sh \
  -e VIRDES_PROJECT_MOUNT=true -e VIRDES_DESKTOP_UID=12345 -e VIRDES_DESKTOP_GID=12346 \
  "$IMAGE" -c '/opt/virdes/scripts/project-setup.sh')
rc=${res%%|*}; out=${res#*|}
if [ "$rc" -ne 0 ] && echo "$out" | grep -q 'VirDes: project mount is missing or not writable by the desktop user'; then
  echo "ok   - missing mount rejected"
else
  echo "FAIL - missing mount rc=$rc out=$out"
  fails=$((fails + 1))
fi
res=$(run docker run --rm --entrypoint sh \
  -v "$WORK/project:/home/desktop/workspace/host-project:ro" \
  -e VIRDES_PROJECT_MOUNT=true -e VIRDES_DESKTOP_UID=12345 -e VIRDES_DESKTOP_GID=12346 \
  "$IMAGE" -c '/opt/virdes/scripts/project-setup.sh')
rc=${res%%|*}; out=${res#*|}
if [ "$rc" -ne 0 ] && echo "$out" | grep -q 'VirDes: project mount is missing or not writable by the desktop user'; then
  echo "ok   - read-only mount rejected"
else
  echo "FAIL - read-only mount rc=$rc out=$out"
  fails=$((fails + 1))
fi

echo
if [ "$fails" -eq 0 ]; then
  echo "project-mount checks passed"
else
  echo "$fails project-mount check(s) failed"
  exit 1
fi
