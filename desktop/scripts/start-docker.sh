#!/bin/sh
set -eu

# Rootless Docker inside the desktop (VIRDES_CONTAINERS, off by default). It runs
# as the desktop user in its own user namespace. It is not in the image: the first
# start installs it through the install broker, so that it shows up in the
# Installs panel like everything else.
[ "${VIRDES_CONTAINERS:-false}" = true ] || exit 0

# Exit 0 for what a restart cannot fix.
if [ ! -c /dev/net/tun ]; then
  echo "containers: /dev/net/tun is missing; start the desktop with compose.containers.yaml" >&2
  exit 0
fi
if grep -q ' /proc/sys ' /proc/self/mountinfo; then
  echo "containers: needs --security-opt systempaths=unconfined; start the desktop with compose.containers.yaml" >&2
  exit 0
fi

virdes_as_desktop() {
  setpriv --reuid desktop --regid desktop --init-groups env \
    HOME=/home/desktop USER=desktop LOGNAME=desktop XDG_RUNTIME_DIR=/run/user/1000 "$@"
}

virdes_ready=true
for virdes_program in dockerd-rootless.sh docker newuidmap slirp4netns iptables sysctl; do
  command -v "$virdes_program" >/dev/null || virdes_ready=false
done
if [ "$virdes_ready" = false ]; then
  while [ ! -S /run/virdes-install/installer.sock ]; do sleep 1; done
  if ! virdes_as_desktop virdes-install repo:docker-ce \
    apt:docker-ce apt:docker-ce-cli apt:containerd.io apt:docker-ce-rootless-extras \
    apt:docker-buildx-plugin apt:docker-compose-plugin \
    apt:uidmap apt:slirp4netns apt:iptables apt:procps; then
    echo "containers: Docker could not be installed; trying again in a minute" >&2
    sleep 60
    exit 1
  fi
fi

# Debian's setuid versions cannot write the map inside a container.
chmod u-s /usr/bin/newuidmap /usr/bin/newgidmap
setcap cap_setuid=ep /usr/bin/newuidmap
setcap cap_setgid=ep /usr/bin/newgidmap

# A volume outside the home folder: Docker cannot stack its layers on the layers
# of the desktop, and the ownership repair of the home folder must not touch them.
install -d -m 0710 -o desktop -g desktop /var/lib/virdes-docker
# Left over when the desktop was killed.
rm -rf /run/user/1000/docker.pid /run/user/1000/docker.sock /run/user/1000/docker /run/user/1000/dockerd-rootless
# The address where every Docker program looks first.
ln -sfn /run/user/1000/docker.sock /run/docker.sock

exec setpriv --reuid desktop --regid desktop --init-groups env \
  HOME=/home/desktop USER=desktop LOGNAME=desktop XDG_RUNTIME_DIR=/run/user/1000 \
  PATH=/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin \
  dockerd-rootless.sh --data-root /var/lib/virdes-docker --log-level warn
