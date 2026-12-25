# Login shells (tmux terminals, ssh) reset PATH via /etc/profile, which would
# drop the mise shims and cache locations. Re-apply the desktop-user
# environment, but only for the desktop user. Sourced by /etc/profile.d, so it
# must never call exit.
if [ "$(id -un)" = "desktop" ]; then
  . /opt/virdes/scripts/desktop-storage-env.sh
fi
