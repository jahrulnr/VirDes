#!/bin/sh
set -eu

# Starts a published image the way a host does: from compose.yaml alone, without
# the source tree. Uses free ports and its own project, and removes the container.
#
# Usage: tests/pull-check.sh IMAGE

VIRDES_IMAGE=${1:?usage: $0 IMAGE}
export VIRDES_IMAGE
work=$(mktemp -d)
sed -e 's/127\.0\.0\.1:3000:/127.0.0.1::/' -e 's/127\.0\.0\.1:8091:/127.0.0.1::/' \
  "$(dirname "$0")/../compose.yaml" > "$work/compose.yaml"
cd "$work"
COMPOSE_PROJECT_NAME=virdes-pull-check-$$
export COMPOSE_PROJECT_NAME
trap 'docker compose down >/dev/null 2>&1; rm -rf "$work"' EXIT

ls -A
docker compose up -d --no-build --pull always --wait --wait-timeout "${VIRDES_WAIT_SECONDS:-180}"
address=$(docker compose port desktop 8080)
docker compose exec -T desktop uname -m
docker image inspect "$VIRDES_IMAGE" --format '{{.Architecture}} {{json .RepoDigests}}'
curl -fsS "http://$address/api/v1/health"
echo
