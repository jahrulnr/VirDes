#!/bin/sh
set -eu

. /opt/virdes/scripts/desktop-storage-env.sh

# X is up; switch it to the configured size, then centre the pointer there.
# `apply` retries until the mode holder has attached the orientation modes.
/opt/virdes/scripts/wait-for-x.sh /usr/bin/true
virdes_attempt=0
until /usr/bin/python3 /opt/virdes/control/display.py apply >/dev/null 2>&1; do
  virdes_attempt=$((virdes_attempt + 1))
  if [ "$virdes_attempt" -ge 100 ]; then
    echo "display mode was not applied" >&2
    exit 1
  fi
  sleep 0.2
done
virdes_geometry=$(xdotool getdisplaygeometry)
virdes_width=${virdes_geometry%% *}
virdes_height=${virdes_geometry##* }
xdotool mousemove $((virdes_width / 2)) $((virdes_height / 2))
xset s off -dpms

(
  virdes_wallpaper=/home/desktop/.local/share/backgrounds/virdes-fields.png
  virdes_attempt=0
  while [ "$virdes_attempt" -lt 20 ]; do
    virdes_properties=$(xfconf-query -c xfce4-desktop -l 2>/dev/null \
      | sed -n '/last-image$/p')
    if [ -n "$virdes_properties" ]; then
      printf '%s\n' "$virdes_properties" | while IFS= read -r virdes_property; do
        xfconf-query -c xfce4-desktop -p "$virdes_property" -s "$virdes_wallpaper"
        virdes_style=${virdes_property%/last-image}/image-style
        xfconf-query -c xfce4-desktop -p "$virdes_style" -s 5 2>/dev/null || true
      done
      break
    fi
    virdes_attempt=$((virdes_attempt + 1))
    sleep 1
  done
) &

exec /usr/bin/xfce4-session
