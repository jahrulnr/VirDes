#!/bin/sh
set -eu

# x11vnc walks every possible file descriptor for each new viewer. Some Docker
# hosts allow about a billion, and the live view then never connects.
virdes_nofile=$(ulimit -Sn)
if [ "$virdes_nofile" = unlimited ] || [ "$virdes_nofile" -gt 65536 ]; then
  ulimit -Sn 65536
fi

# A token turns the MCP listener on. The port is reachable only when it is published.
if [ -n "${VIRDES_MCP_TOKEN:-}" ]; then
  export VIRDES_MCP_EXTERNAL_LISTEN="${VIRDES_MCP_EXTERNAL_LISTEN:-0.0.0.0:8091}"
fi

/opt/virdes/scripts/validate-config.sh
/opt/virdes/scripts/project-setup.sh

install -d -m 0710 -o desktop -g virdesapi /run/user/1000
install -d -m 0710 -o desktop -g virdesapi /run/user/1000/at-spi
install -d -m 0750 -o virdesapi -g virdesapi /run/user/1000/virdes-tmux
install -d -m 0750 -o root -g virdesapi /run/ai-desktop
install -d -m 0750 -o root -g virdesaccess /run/virdes-install
install -d -m 0755 -o root -g root /var/log/virdes-install
install -d -m 0755 -o desktop -g desktop /var/log/virdes-install/mise
install -d -m 0770 -o root -g virdesaccess /run/virdes-access
install -d -m 0700 -o desktop -g desktop /run/virdes-vnc
install -d -m 1777 -o root -g root /tmp/.X11-unix
install -d -m 0700 -o root -g root /var/lib/virdes
install -d -m 0750 -o desktop -g desktop /var/log/virdes-storage
install -d -m 0755 -o desktop -g desktop /home/desktop/Downloads /home/desktop/Desktop /home/desktop/workspace
install -d -m 0755 -o desktop -g desktop \
  /home/desktop/.cache /home/desktop/scratch /home/desktop/artifacts
install -d -m 0700 -o desktop -g desktop /home/desktop/.cache/tmp
install -d -m 0755 -o desktop -g virdesaccess /run/virdes-display

# Xvfb starts as a square big enough for both orientations; the display mode
# holder and `display.py apply` then switch it to the configured size.
virdes_screen_width=${WIDTH:-1280}
virdes_screen_height=${HEIGHT:-720}
if [ "$virdes_screen_width" -gt "$virdes_screen_height" ]; then
  VIRDES_SCREEN_SIDE=$virdes_screen_width
else
  VIRDES_SCREEN_SIDE=$virdes_screen_height
fi
export VIRDES_SCREEN_SIDE
/usr/bin/python3 /opt/virdes/control/display.py write-configured
chown desktop:virdesaccess /run/virdes-display/size
chmod 0660 /run/virdes-display/size

if [ ! -e /home/desktop/.virdes-xfce-v1 ]; then
  cp -a /opt/virdes/home-template/.config /home/desktop/
  cp -a /opt/virdes/home-template/.local /home/desktop/
  touch /home/desktop/.virdes-xfce-v1
fi
# Keep the launcher panel behavior in sync for already-initialized named
# volumes without resetting unrelated user-owned XFCE preferences.
if [ ! -e /home/desktop/.virdes-xfce-v2 ]; then
  install -D -m 0644 \
    /opt/virdes/home-template/.config/xfce4/xfconf/xfce-perchannel-xml/xfce4-panel.xml \
    /home/desktop/.config/xfce4/xfconf/xfce-perchannel-xml/xfce4-panel.xml
  touch /home/desktop/.virdes-xfce-v2
fi
install -d -m 0755 /home/desktop/.agents/skills
rm -rf /home/desktop/.agents/skills/os-operator \
  /home/desktop/.agents/skills/app-demo \
  /home/desktop/.agents/skills/virtual-desktop
cp -a /opt/virdes/home-template/.agents/skills/app-demo \
  /opt/virdes/home-template/.agents/skills/virtual-desktop \
  /home/desktop/.agents/skills/

if [ ! -e /home/desktop/.virdes-initialized ]; then
  touch /home/desktop/.virdes-initialized
fi
# Home ownership uses an explicit traversal that prunes the project path
# only while it is an actual mount, so host files are never chowned even when
# a bind mount shares the container's device.
/opt/virdes/scripts/home-ownership.sh
chmod 2775 /home/desktop/workspace

# control-api runs as virdesapi (virdesaccess) and writes screen recordings
# and screenshots here. Must run after the recursive home chown above, which would
# otherwise reset the group ownership on every container start.
install -d /home/desktop/Downloads/recordings /home/desktop/Downloads/screenshots
chown desktop:virdesaccess /home/desktop/Downloads/recordings /home/desktop/Downloads/screenshots
chmod 2770 /home/desktop/Downloads/recordings /home/desktop/Downloads/screenshots
chgrp virdesaccess /home/desktop/Downloads
chmod 0751 /home/desktop/Downloads
if [ ! -L /workspace ]; then
  rm -rf /workspace
  ln -sfn /home/desktop/workspace /workspace
fi

# Chromium's singleton links include the previous container hostname and are not
# valid after a named home volume is attached to a recreated container. No desktop
# processes are running yet, so these exact profile locks are necessarily stale.
for virdes_lock in \
  /home/desktop/.config/chromium/SingletonLock \
  /home/desktop/.config/chromium/SingletonCookie \
  /home/desktop/.config/chromium/SingletonSocket; do
  if [ -e "$virdes_lock" ] || [ -L "$virdes_lock" ]; then
    unlink "$virdes_lock"
  fi
done

python3 /opt/virdes/scripts/configure-chromium-profile.py
python3 -I /opt/virdes/control/embed.py nginx-maps > /run/virdes-embed.conf

if [ "${RESTORE_INSTALLS:-true}" = true ] && [ -s /var/lib/virdes/install-manifest.json ]; then
  if ! python3 /opt/virdes/broker/restore_installs.py; then
    echo "Warning: one or more install plans could not be restored" >&2
  fi
fi

if [ -n "${VNC_PASSWORD:-}" ]; then
  virdes_vnc_password=$VNC_PASSWORD
  virdes_session_token=
else
  # x11vnc still needs a password. The page gets this one from nginx, which
  # gives it only to a person at this computer; it is never printed.
  virdes_vnc_password=$(python3 -c 'import secrets; print(secrets.token_hex(32))')
  virdes_session_token=$virdes_vnc_password
fi

if [ -n "${CONTROL_TOKEN:-}" ]; then
  virdes_operator_token=$CONTROL_TOKEN
  virdes_token_source=provided
else
  virdes_operator_token=$(python3 -c 'import secrets; print(secrets.token_urlsafe(32))')
  virdes_token_source=generated
fi

x11vnc -storepasswd "$virdes_vnc_password" /run/virdes-vnc/vnc.pass >/dev/null
printf '%s\n' "$virdes_operator_token" > /run/ai-desktop/operator-token
printf '%s\n' "$virdes_vnc_password" > /run/ai-desktop/human-token
chown desktop:desktop /run/virdes-vnc/vnc.pass
chown virdesapi:virdesapi /run/ai-desktop/operator-token /run/ai-desktop/human-token
chmod 0600 /run/virdes-vnc/vnc.pass /run/ai-desktop/operator-token /run/ai-desktop/human-token
(umask 077; printf '%s\n' "$virdes_session_token" | python3 -I /opt/virdes/control/screen_access.py nginx-maps > /run/virdes-session.conf)

if [ -n "${VNC_PASSWORD:-}" ]; then
  printf 'VirDes VNC password: supplied through environment (not logged)\n'
else
  printf 'VirDes: no VNC password is set; the page opens without one from this computer\n'
fi
if [ "$virdes_token_source" = generated ]; then
  printf 'VirDes operator bearer token: %s\n' "$virdes_operator_token"
else
  printf 'VirDes operator bearer token: supplied through environment (not logged)\n'
fi

export VIRDES_OPERATOR_TOKEN="${VIRDES_OPERATOR_TOKEN:-$virdes_operator_token}"
unset VNC_PASSWORD CONTROL_TOKEN virdes_vnc_password virdes_operator_token virdes_session_token
exec /usr/bin/supervisord -c /etc/supervisor/supervisord.conf
