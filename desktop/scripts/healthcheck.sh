#!/bin/sh
set -eu

# Ready means that the desktop is on the screen, not only that the API answers.
curl --fail --silent http://127.0.0.1:8080/api/v1/health | jq --exit-status .display.ready >/dev/null
curl --fail --silent http://127.0.0.1:8090/healthz >/dev/null
