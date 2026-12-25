#!/bin/sh
set -eu

# Live check of Docker inside the desktop (compose.containers.yaml): a project with
# two services, a build, a health check, and a published port, as the desktop user.
# Needs the network and about 1 GB of disk for a minute. Everything it creates is
# removed at the end.
#
# Usage: tests/containers-check.sh IMAGE

export VIRDES_IMAGE=${1:?usage: $0 IMAGE}
name="virdes-containers-check-$$"
files="$(cd "$(dirname "$0")/.." && pwd)"
override=$(mktemp)
cat > "$override" <<'YAML'
services:
  desktop:
    ports: !override []
YAML
compose() {
  docker compose -p "$name" -f "$files/compose.yaml" -f "$files/compose.containers.yaml" -f "$override" "$@"
}
trap 'compose down -v >/dev/null 2>&1; rm -f "$override"' EXIT
in_desktop() { compose exec -T -u desktop desktop bash -lc "$1"; }
wait_for_docker() {
  for _ in $(seq 90); do
    if in_desktop 'docker info >/dev/null 2>&1'; then return; fi
    sleep 1
  done
  compose logs --tail 40 desktop >&2
  echo "FAIL - Docker did not start in the desktop" >&2
  exit 1
}

compose up -d --no-build --wait >/dev/null 2>&1
wait_for_docker
echo "ok   - Docker installed itself and runs"
in_desktop 'docker info --format "{{.Driver}} {{.SecurityOptions}}"' | tee /dev/stderr | grep -q rootless
in_desktop 'test "$(id -u)" != 0 && ! test -w /proc/sys/kernel/core_pattern'
echo "ok   - the agent has no root and cannot change kernel settings"
# It only opens the kernel setting and never writes to it: the setting is the host's.
in_desktop 'docker run --rm --quiet -v /:/host alpine:3 sh -c "! (: >> /proc/sys/kernel/core_pattern) 2>/dev/null && ! touch /host/opt/virdes/x 2>/dev/null"'
echo "ok   - root in an inner container has no root in the desktop"

in_desktop 'mkdir -p ~/scratch/two && cd ~/scratch/two
printf "FROM alpine:3\nRUN apk add --no-cache redis >/dev/null\nCMD while true; do { printf \"HTTP/1.0 200 OK\\\\r\\\\n\\\\r\\\\n\"; redis-cli -h cache incr n; } | nc -l -p 8000 >/dev/null; done\n" > Dockerfile
cat > compose.yaml <<YAML
services:
  web:
    build: .
    ports: ["18000:8000"]
    depends_on: { cache: { condition: service_healthy } }
  cache:
    image: redis:7-alpine
    volumes: ["data:/data"]
    healthcheck: { test: ["CMD", "redis-cli", "ping"], interval: 1s, retries: 20 }
volumes: { data: {} }
YAML
docker compose up -d --wait --quiet-pull >/dev/null 2>&1; docker compose ps --format "{{.Name}} {{.Status}}"
docker compose exec -T cache redis-cli set kept yes >/dev/null; docker compose exec -T cache redis-cli save >/dev/null
curl -fsS --retry 5 --retry-all-errors -m 5 http://127.0.0.1:18000/ | grep -qx 1'
echo "ok   - build, service names, health check, and published port work"

if in_desktop 'touch ~/x.deb && virdes-install ~/x.deb' 2>&1 | grep -q VIRDES_CONTAINERS; then
  echo "ok   - a local .deb file is refused"
else
  echo "FAIL - a local .deb file was not refused" >&2
  exit 1
fi

compose restart desktop >/dev/null 2>&1
wait_for_docker
in_desktop 'cd ~/scratch/two && docker compose up -d --wait >/dev/null 2>&1 && docker compose exec -T cache redis-cli get kept' | grep -qx yes
echo "ok   - images and data are still there after a restart"
echo "Containers check passed"
