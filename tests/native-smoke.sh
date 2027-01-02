#!/bin/sh
# Live checks for the Docker-less native runtime (Xvfb :99).
# Skips AT-SPI, Chromium, and the install broker.
set -eu

virdes_base=${VIRDES_BASE_URL:-http://127.0.0.1:8080}
virdes_token=${VIRDES_TOKEN:-test-control-token}
virdes_human=${VIRDES_HUMAN_TOKEN:-testtest}
virdes_display=${VIRDES_DISPLAY:-:99}
virdes_auth="Authorization: Bearer $virdes_token"
virdes_human_auth="X-Human-Control-Token: $virdes_human"

curl -fsS "$virdes_base/api/v1/health" \
  | python3 -c 'import json,sys; data=json.load(sys.stdin); assert data["status"]=="ok"; assert data["display"]["width"]==1280 and data["display"]["height"]==720; assert "recording" in data'
curl -fsS "$virdes_base/metrics" | rg -q 'virdes_info'

curl -fsS -X POST \
  -H "$virdes_auth" -H 'Content-Type: application/json' \
  -d '{"agentId":"native-smoke"}' \
  "$virdes_base/api/v1/control/agent/claim" >/dev/null

curl -fsS -X POST \
  -H "$virdes_auth" -H 'Content-Type: application/json' \
  -d '{"agentId":"native-smoke","actions":[{"type":"move","x":400,"y":300}]}' \
  "$virdes_base/api/v1/input" >/dev/null

virdes_cursor=$(DISPLAY=$virdes_display xdotool getmouselocation --shell)
echo "$virdes_cursor" | rg -q '^X=400$'
echo "$virdes_cursor" | rg -q '^Y=300$'

curl -fsS -X POST \
  -H "$virdes_human_auth" -H 'Content-Type: application/json' \
  -d '{"sessionId":"native-smoke-browser"}' \
  "$virdes_base/api/v1/control/human/claim" >/dev/null

virdes_status=$(curl -sS -o /tmp/virdes-native-conflict.json -w '%{http_code}' \
  -X POST -H "$virdes_auth" -H 'Content-Type: application/json' \
  -d '{"agentId":"native-smoke","actions":[{"type":"click"}]}' \
  "$virdes_base/api/v1/input")
[ "$virdes_status" = 409 ]

curl -fsS -X POST \
  -H "$virdes_human_auth" -H 'Content-Type: application/json' \
  -d '{"sessionId":"native-smoke-browser"}' \
  "$virdes_base/api/v1/control/human/release" >/dev/null

curl -fsS -H "$virdes_auth" "$virdes_base/api/v1/screenshot" -o /tmp/virdes-native-smoke.png
python3 -c '
from pathlib import Path
data = Path("/tmp/virdes-native-smoke.png").read_bytes()
assert data.startswith(b"\x89PNG"), data[:16]
assert b"IHDR" in data[:24]
width = int.from_bytes(data[16:20], "big")
height = int.from_bytes(data[20:24], "big")
assert (width, height) == (1280, 720), (width, height)
'

curl -fsS -X POST \
  -H "$virdes_auth" -H 'Content-Type: application/json' \
  -d '{"agentId":"native-smoke"}' \
  "$virdes_base/api/v1/control/agent/claim" >/dev/null

curl -fsS -X POST \
  -H "$virdes_auth" -H 'Content-Type: application/json' \
  -d '{}' \
  "$virdes_base/api/v1/recording/start" >/dev/null
sleep 1
curl -fsS -X POST \
  -H "$virdes_auth" -H 'Content-Type: application/json' \
  -d '{"agentId":"native-smoke","actions":[{"type":"move","x":1100,"y":700}]}' \
  "$virdes_base/api/v1/input" >/dev/null
sleep 1
virdes_recording_result=$(curl -fsS -X POST \
  -H "$virdes_auth" -H 'Content-Type: application/json' \
  -d '{}' \
  "$virdes_base/api/v1/recording/stop")
virdes_recording_path=$(printf '%s' "$virdes_recording_result" \
  | python3 -c 'import json,sys; data=json.load(sys.stdin); assert data["status"]=="saved"; assert data["sizeBytes"]>0; print(data["path"])')
ffprobe -v error \
  -show_entries stream=width,height \
  -of csv=p=0:s=x \
  "$virdes_recording_path" | rg -q '^1280x720$'
virdes_recording_directory=$(dirname "$virdes_recording_path")
virdes_recording_stem=$(basename "$virdes_recording_path" .mp4)
virdes_raw_path="$virdes_recording_directory/.$virdes_recording_stem.source.mp4"
if [ -e "$virdes_raw_path" ]; then
  echo "raw framebuffer capture was published after showcase rendering" >&2
  exit 1
fi

curl -fsS -X POST \
  -H "$virdes_auth" -H 'Content-Type: application/json' \
  -d '{}' \
  "$virdes_base/api/v1/terminals/native-smoke/destroy" >/dev/null || true
curl -fsS -X POST \
  -H "$virdes_auth" -H 'Content-Type: application/json' \
  -d '{"name":"native-smoke"}' \
  "$virdes_base/api/v1/terminals" >/dev/null
curl -fsS -H "$virdes_auth" "$virdes_base/api/v1/terminals" \
  | python3 -c 'import json,sys; data=json.load(sys.stdin); assert any(item["name"]=="native-smoke" for item in data["sessions"])'
curl -fsS -X POST \
  -H "$virdes_auth" -H 'Content-Type: application/json' \
  -d '{}' \
  "$virdes_base/api/v1/terminals/native-smoke/destroy" >/dev/null

curl -fsS http://127.0.0.1:8090/healthz | rg -q '"status":"ok"'
curl -fsSI "$virdes_base/" | rg -qi '^Content-Security-Policy:'

echo "Native smoke checks passed"
