#!/bin/sh
set -eu

. /opt/virdes/scripts/desktop-storage-env.sh

/opt/virdes/scripts/wait-for-x.sh /usr/bin/xdotool mousemove 720 450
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
