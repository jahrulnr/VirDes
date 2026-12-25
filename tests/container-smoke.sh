#!/bin/sh
set -eu

virdes_base=${VIRDES_BASE_URL:-http://127.0.0.1:3000}
docker compose up -d --no-recreate

# A freshly started container needs a few seconds before the web server
# answers; bound the wait so a dead stack still fails with evidence.
virdes_page_attempt=0
until curl -fsS "$virdes_base/start-page/index.html" -o /tmp/virdes-smoke-start.html 2>/dev/null; do
  virdes_page_attempt=$((virdes_page_attempt + 1))
  if [ "$virdes_page_attempt" -ge 60 ]; then
    echo "start page did not become ready within 60s" >&2
    docker compose logs --no-color --tail=120 desktop >&2
    exit 1
  fi
  sleep 1
done
rg -q 'Ready for the next task\.' /tmp/virdes-smoke-start.html
docker compose exec -T desktop python3 -c '
import json
from pathlib import Path
prefs = json.loads(Path("/etc/chromium/master_preferences").read_text())
assert prefs["bookmark_bar"]["show_on_all_tabs"] is False
assert prefs["session"]["restore_on_startup"] == 4
assert prefs["session"]["startup_urls"] == ["http://127.0.0.1:8080/start-page/index.html"]
'

virdes_attempt=0
until curl -fsS "$virdes_base/api/v1/health" >/dev/null 2>&1; do
  virdes_attempt=$((virdes_attempt + 1))
  if [ "$virdes_attempt" -ge 30 ]; then
    docker compose logs --no-color --tail=120 desktop >&2
    exit 1
  fi
  sleep 1
done

# The live view must answer, not only accept the connection: read the VNC
# greeting through the same websocket path the browser uses.
docker compose exec -T desktop python3 -c '
import base64, os, socket
s = socket.create_connection(("127.0.0.1", 6080), 5)
s.settimeout(5)
key = base64.b64encode(os.urandom(16)).decode()
s.sendall((
    "GET /websockify HTTP/1.1\r\nHost: 127.0.0.1:6080\r\nUpgrade: websocket\r\n"
    "Connection: Upgrade\r\nSec-WebSocket-Version: 13\r\n"
    "Sec-WebSocket-Protocol: binary\r\nSec-WebSocket-Key: " + key + "\r\n\r\n"
).encode())
data = b""
while b"RFB 003." not in data:
    chunk = s.recv(4096)
    assert chunk, "live view closed the connection"
    data += chunk
'

virdes_token=$(docker compose exec -T desktop sh -c 'cat /run/ai-desktop/operator-token')
virdes_human_token=$(docker compose exec -T desktop sh -c 'cat /run/ai-desktop/human-token')
virdes_auth="Authorization: Bearer $virdes_token"
virdes_human_auth="X-Human-Control-Token: $virdes_human_token"

virdes_install_status=$(curl -sS -o /tmp/virdes-smoke-install.json -w '%{http_code}' \
  -X POST -H "$virdes_auth" -H 'Content-Type: application/json' \
  -d '{"plan":{"kind":"apt","packages":["jq;id"]}}' \
  "$virdes_base/api/v1/installs")
[ "$virdes_install_status" = 422 ]

curl -fsS -X POST \
  -H "$virdes_auth" -H 'Content-Type: application/json' \
  -d '{"agentId":"container-smoke"}' \
  "$virdes_base/api/v1/control/agent/claim" >/dev/null

curl -fsS -X POST \
  -H "$virdes_auth" -H 'Content-Type: application/json' \
  -d '{"agentId":"container-smoke","actions":[{"type":"move","x":400,"y":300}]}' \
  "$virdes_base/api/v1/input" >/dev/null

virdes_cursor=$(docker compose exec -T desktop sh -c 'DISPLAY=:0 xdotool getmouselocation --shell')
echo "$virdes_cursor" | rg -q '^X=400$'
echo "$virdes_cursor" | rg -q '^Y=300$'

curl -fsS -X POST \
  -H "$virdes_human_auth" -H 'Content-Type: application/json' \
  -d '{"sessionId":"container-smoke-browser"}' \
  "$virdes_base/api/v1/control/human/claim" >/dev/null

# A takeover in the middle of typing must leave no key pressed: X would
# repeat it into whatever the human uses next.
for virdes_delay in 0.35 0.5 0.62 0.77 0.93; do
  curl -fsS -X POST -H "$virdes_human_auth" -H 'Content-Type: application/json' \
    -d '{"sessionId":"container-smoke-browser"}' \
    "$virdes_base/api/v1/control/human/release" >/dev/null
  curl -fsS -X POST -H "$virdes_auth" -H 'Content-Type: application/json' \
    -d '{"agentId":"container-smoke"}' \
    "$virdes_base/api/v1/control/agent/claim" >/dev/null
  curl -sS -o /dev/null -X POST -H "$virdes_auth" -H 'Content-Type: application/json' \
    -d '{"agentId":"container-smoke","actions":[{"type":"text","text":"Takeover TEST (Release Notes!)"}]}' \
    "$virdes_base/api/v1/input" &
  sleep "$virdes_delay"
  curl -fsS -X POST -H "$virdes_human_auth" -H 'Content-Type: application/json' \
    -d '{"sessionId":"container-smoke-browser"}' \
    "$virdes_base/api/v1/control/human/claim" >/dev/null
  docker compose exec -T desktop env DISPLAY=:0 python3 /opt/virdes/control/release_input.py --check
  wait
done

virdes_status=$(curl -sS -o /tmp/virdes-smoke-conflict.json -w '%{http_code}' \
  -X POST -H "$virdes_auth" -H 'Content-Type: application/json' \
  -d '{"agentId":"container-smoke","actions":[{"type":"click"}]}' \
  "$virdes_base/api/v1/input")
[ "$virdes_status" = 409 ]

# The screen is private while a person has control.
virdes_status=$(curl -sS -o /tmp/virdes-smoke-private.json -w '%{http_code}' \
  -H "$virdes_auth" "$virdes_base/api/v1/screenshot")
[ "$virdes_status" = 409 ]
rg -q 'OBSERVATION_PAUSED' /tmp/virdes-smoke-private.json

# The person's clipboard goes in and out, and what they pasted leaves with them.
virdes_clipboard() {
  curl -fsS -X POST -H "$virdes_human_auth" -H 'Content-Type: application/json' \
    -d "$2" "$virdes_base/api/v1/clipboard/$1"
}
virdes_clipboard write '{"sessionId":"container-smoke-browser","text":"smoke 你好"}' >/dev/null
virdes_clipboard read '{"sessionId":"container-smoke-browser"}' | rg -q 'smoke (你好|\\u4f60\\u597d)'

curl -fsS -X POST \
  -H "$virdes_human_auth" -H 'Content-Type: application/json' \
  -d '{"sessionId":"container-smoke-browser"}' \
  "$virdes_base/api/v1/control/human/release" >/dev/null
sleep 1
if docker compose exec -T -u desktop -e DISPLAY=:0 desktop \
  timeout 2 xclip -selection clipboard -out 2>/dev/null | rg -q smoke; then
  echo "pasted text is still in the clipboard after release" >&2
  exit 1
fi

curl -fsS -H "$virdes_auth" "$virdes_base/api/v1/screenshot" -o /tmp/virdes-smoke.png
file /tmp/virdes-smoke.png | rg -q 'PNG image data, 1440 x 900'

# Playwright MCP admission proxy (ticket #5): the external :8091 route is
# bearer-authenticated and lease-gated; it proxies to the pinned upstream on
# 127.0.0.1:8931 and attaches to the same visible Chromium over CDP :9222.
virdes_mcp_url=${VIRDES_MCP_URL:-http://127.0.0.1:8091/playwright/mcp}
virdes_mcp_token=${MCP_AUTH_TOKEN:-}
if [ -z "$virdes_mcp_token" ]; then
  virdes_mcp_token=$(docker compose exec -T desktop printenv VIRDES_MCP_TOKEN)
fi
virdes_mcp_auth="Authorization: Bearer $virdes_mcp_token"

# The external listener can lag the :8080 health check by a moment; an
# unauthenticated GET already answers 401 once it is up.
virdes_mcp_attempt=0
until [ "$(curl -sS -o /dev/null -w '%{http_code}' "$virdes_mcp_url" 2>/dev/null || true)" = 401 ]; do
  virdes_mcp_attempt=$((virdes_mcp_attempt + 1))
  if [ "$virdes_mcp_attempt" -ge 30 ]; then
    echo "external MCP listener did not become ready" >&2
    exit 1
  fi
  sleep 1
done

# The external route rejects missing and wrong bearer tokens.
virdes_pw_status=$(curl -sS -o /dev/null -w '%{http_code}' -X POST \
  -H 'Content-Type: application/json' \
  -H 'Accept: application/json, text/event-stream' \
  --data '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{}}' \
  "$virdes_mcp_url")
[ "$virdes_pw_status" = 401 ]
virdes_pw_status=$(curl -sS -o /dev/null -w '%{http_code}' -X POST \
  -H 'Content-Type: application/json' \
  -H 'Accept: application/json, text/event-stream' \
  -H 'Authorization: Bearer wrong-token-0000000000' \
  --data '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{}}' \
  "$virdes_mcp_url")
[ "$virdes_pw_status" = 401 ]

# Ticket #5 runs the Playwright checks in one of two orders per invocation.
# The script never kills desktop processes, so each order needs a fresh
# isolated Compose project — a second run against the same container reuses
# the live browser instead of repeating the cold path:
#   default                        apps/open launches Chromium, then MCP tools attach.
#   VIRDES_SMOKE_PLAYWRIGHT_FIRST=1 no apps/open up front; the first browser
#     tool call cold-starts Chromium through the proxy, and apps/open runs
#     after the Playwright assertions.
virdes_pw_first=${VIRDES_SMOKE_PLAYWRIGHT_FIRST:-0}

if [ "$virdes_pw_first" != 1 ]; then
  # Desktop-first: apps/open launches the shared visible browser before
  # Playwright attaches to it.
  curl -fsS -X POST \
    -H "$virdes_auth" -H 'Content-Type: application/json' \
    -d '{"url":"http://127.0.0.1:8080/start-page/index.html"}' \
    "$virdes_base/api/v1/apps/open" \
    | python3 -c 'import json,sys; data=json.load(sys.stdin); assert data["url"] == "http://127.0.0.1:8080/start-page/index.html"; assert isinstance(data["windowId"], int)'
  curl -fsS "$virdes_base/api/v1/health" \
    | python3 -c 'import json,sys; data=json.load(sys.stdin); assert data["browser"]["status"] == "ready"'

  # The chromium.d drop-in gives every container Chromium launch the shared
  # profile and the loopback DevTools endpoint Playwright attaches to.
  virdes_cdp_attempt=0
  until docker compose exec -T desktop curl -fsS --max-time 2 \
    http://127.0.0.1:9222/json/version >/dev/null 2>&1; do
    virdes_cdp_attempt=$((virdes_cdp_attempt + 1))
    if [ "$virdes_cdp_attempt" -ge 30 ]; then
      echo "Chromium DevTools endpoint did not become ready" >&2
      docker compose exec -T desktop tail -n 60 /tmp/virdes-chromium.log >&2 || true
      exit 1
    fi
    sleep 1
  done
fi

# A lease left over from earlier smoke steps must not look like another
# agent to the Playwright gate; the human-lease check below exercises the
# denial path explicitly.
curl -sS -o /dev/null -X POST -H "$virdes_auth" -H 'Content-Type: application/json' \
  -d '{"agentId":"container-smoke"}' \
  "$virdes_base/api/v1/control/agent/release" || true

# $1 = MCP session id, $2 = JSON-RPC payload. The session id is a protocol
# session handle, not a credential; the bearer token is the only auth here.
virdes_pw_rpc() {
  curl -sS --max-time 30 -X POST \
    -H 'Content-Type: application/json' \
    -H 'Accept: application/json, text/event-stream' \
    -H "$virdes_mcp_auth" \
    -H "MCP-Session-ID: $1" \
    --data "$2" \
    "$virdes_mcp_url"
}

virdes_pw_attempt=0
until virdes_pw_init=$(curl -isS --max-time 30 -X POST \
  -H 'Content-Type: application/json' \
  -H 'Accept: application/json, text/event-stream' \
  -H "$virdes_mcp_auth" \
  --data '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-03-26","capabilities":{},"clientInfo":{"name":"virdes-smoke","version":"1"}}}' \
  "$virdes_mcp_url") && echo "$virdes_pw_init" | rg -q 'serverInfo'; do
  virdes_pw_attempt=$((virdes_pw_attempt + 1))
  if [ "$virdes_pw_attempt" -ge 30 ]; then
    echo "Playwright MCP did not become ready" >&2
    exit 1
  fi
  sleep 1
done

virdes_pw_session=$(echo "$virdes_pw_init" | sed -n 's/^mcp-session-id: //Ip' | tr -d '\r')
[ -n "$virdes_pw_session" ]

virdes_pw_tools=$(virdes_pw_rpc "$virdes_pw_session" '{"jsonrpc":"2.0","id":2,"method":"tools/list","params":{}}')
echo "$virdes_pw_tools" | rg -q 'browser_snapshot'
echo "$virdes_pw_tools" | rg -q 'browser_navigate'

# The launcher embeds this tools/list as playwright-tools.json; when the image's
# Playwright version changes, the file must be regenerated or it lies.
echo "$virdes_pw_tools" > /tmp/virdes-smoke-playwright-tools.json
python3 - <<'VIRDES_TOOLS_COMPARE'
import json
import sys

raw = open("/tmp/virdes-smoke-playwright-tools.json").read()
payloads = []
try:
    payloads.append(json.loads(raw, strict=False))
except json.JSONDecodeError:
    pass
for line in raw.splitlines():
    stripped = line.strip()
    if stripped.startswith("data:"):
        try:
            payloads.append(json.loads(stripped[5:].strip(), strict=False))
        except json.JSONDecodeError:
            pass
marker = "data: "
start = raw.find(marker)
if start >= 0:
    try:
        payloads.append(json.loads(raw[start + len(marker):].rstrip(), strict=False))
    except json.JSONDecodeError:
        pass
tools = None
for payload in payloads:
    result = payload.get("result") if isinstance(payload, dict) else None
    if isinstance(result, dict) and isinstance(result.get("tools"), list):
        tools = result["tools"]
        break
assert tools is not None, "no tools/list response found"
want = json.load(open("computer-mcp/internal/launcher/playwright-tools.json"))
if tools != want:
    print("playwright-tools.json is out of date", file=sys.stderr)
    sys.exit(1)
VIRDES_TOOLS_COMPARE

# The first browser operation attaches to the running Chromium — already
# launched by apps/open in the default order, or cold-started through the
# proxy's desktop launcher when VIRDES_SMOKE_PLAYWRIGHT_FIRST=1. Both
# surfaces must show the same visible start page.
virdes_pw_navigation=$(virdes_pw_rpc "$virdes_pw_session" '{"jsonrpc":"2.0","id":3,"method":"tools/call","params":{"name":"browser_navigate","arguments":{"url":"http://127.0.0.1:8080/start-page/index.html"}}}')
echo "$virdes_pw_navigation" | rg -q 'Page URL: http://127.0.0.1:8080/start-page/index.html'
virdes_pw_initial=$(virdes_pw_rpc "$virdes_pw_session" '{"jsonrpc":"2.0","id":4,"method":"tools/call","params":{"name":"browser_snapshot","arguments":{}}}')
echo "$virdes_pw_initial" | rg -q 'Ready for the next task\.'

# Console/evaluate on the local start page; no external sites.
virdes_pw_eval=$(virdes_pw_rpc "$virdes_pw_session" '{"jsonrpc":"2.0","id":5,"method":"tools/call","params":{"name":"browser_evaluate","arguments":{"function":"() => { console.log(\"virdes-smoke-console-marker\"); return document.title; }"}}}')
echo "$virdes_pw_eval" | rg -q 'VirDes'
virdes_pw_console=$(virdes_pw_rpc "$virdes_pw_session" '{"jsonrpc":"2.0","id":6,"method":"tools/call","params":{"name":"browser_console_messages","arguments":{"all":true}}}')
echo "$virdes_pw_console" | rg -q 'virdes-smoke-console-marker'

# A live human lease refuses new browser operations but not protocol
# discovery; the same session is admitted again after the release.
curl -fsS -X POST -H "$virdes_human_auth" -H 'Content-Type: application/json' \
  -d '{"sessionId":"container-smoke-playwright"}' \
  "$virdes_base/api/v1/control/human/claim" >/dev/null

virdes_pw_denied=$(virdes_pw_rpc "$virdes_pw_session" '{"jsonrpc":"2.0","id":20,"method":"tools/call","params":{"name":"browser_navigate","arguments":{"url":"http://127.0.0.1:8080/start-page/index.html"}}}')
echo "$virdes_pw_denied" | rg -q 'A human currently controls the desktop\. The browser is private'
echo "$virdes_pw_denied" | rg -q '"id":20'

virdes_pw_tools_human=$(virdes_pw_rpc "$virdes_pw_session" '{"jsonrpc":"2.0","id":21,"method":"tools/list","params":{}}')
echo "$virdes_pw_tools_human" | rg -q 'browser_snapshot'

curl -fsS -X POST -H "$virdes_human_auth" -H 'Content-Type: application/json' \
  -d '{"sessionId":"container-smoke-playwright"}' \
  "$virdes_base/api/v1/control/human/release" >/dev/null

virdes_pw_navigation=$(virdes_pw_rpc "$virdes_pw_session" '{"jsonrpc":"2.0","id":22,"method":"tools/call","params":{"name":"browser_navigate","arguments":{"url":"http://127.0.0.1:8080/start-page/index.html"}}}')
echo "$virdes_pw_navigation" | rg -q 'Page URL: http://127.0.0.1:8080/start-page/index.html'

# Same visible page on both surfaces: capture the Playwright viewport image
# and the raw framebuffer, plus the visible Chromium window title.
virdes_pw_shot=$(virdes_pw_rpc "$virdes_pw_session" '{"jsonrpc":"2.0","id":30,"method":"tools/call","params":{"name":"browser_take_screenshot","arguments":{"type":"png"}}}')
echo "$virdes_pw_shot" > /tmp/virdes-smoke-playwright-response.json
python3 - <<'VIRDES_SHOT_EXTRACT'
import base64
import json

raw = open("/tmp/virdes-smoke-playwright-response.json").read()
payload = None
try:
    payload = json.loads(raw)
except json.JSONDecodeError:
    # The upstream answers POSTs as SSE. Its data payload is a single
    # JSON-RPC message, but tool result text contains literal newlines, so
    # the payload spans physical lines and needs strict=False to parse.
    marker = "data: "
    start = raw.find(marker)
    if start >= 0:
        data = raw[start + len(marker):].rstrip()
        try:
            candidate = json.loads(data, strict=False)
            if candidate.get("id") == 30:
                payload = candidate
        except json.JSONDecodeError:
            pass
assert payload is not None, "no JSON-RPC response for id 30"
content = payload["result"]["content"]
image = next(block for block in content if block.get("type") == "image")
with open("/tmp/virdes-smoke-playwright-page.png", "wb") as out:
    out.write(base64.b64decode(image["data"]))
VIRDES_SHOT_EXTRACT
file /tmp/virdes-smoke-playwright-page.png | rg -q 'PNG image data'

curl -fsS -H "$virdes_auth" "$virdes_base/api/v1/screenshot" -o /tmp/virdes-smoke-playwright-fb.png
file /tmp/virdes-smoke-playwright-fb.png | rg -q 'PNG image data, 1440 x 900'

virdes_window_name=$(docker compose exec -T desktop sh -c \
  'DISPLAY=:0 xdotool search --onlyvisible --class chromium getwindowname %@ 2>/dev/null | head -n 1')
echo "$virdes_window_name" | rg -q 'VirDes'

if [ "$virdes_pw_first" = 1 ]; then
  # Playwright-first order ends by proving the desktop launcher still opens
  # the same visible browser after the agent has been driving it.
  curl -fsS -X POST \
    -H "$virdes_auth" -H 'Content-Type: application/json' \
    -d '{"url":"http://127.0.0.1:8080/start-page/index.html"}' \
    "$virdes_base/api/v1/apps/open" \
    | python3 -c 'import json,sys; data=json.load(sys.stdin); assert data["url"] == "http://127.0.0.1:8080/start-page/index.html"; assert isinstance(data["windowId"], int)'
  curl -fsS "$virdes_base/api/v1/health" \
    | python3 -c 'import json,sys; data=json.load(sys.stdin); assert data["browser"]["status"] == "ready"'
fi

virdes_process_attempt=0
until docker compose exec -T desktop ps -eo user:16,args \
  | rg -q '^desktop +/usr/local/bin/node /opt/playwright-mcp/node_modules/@playwright/mcp/cli.js'; do
  virdes_process_attempt=$((virdes_process_attempt + 1))
  if [ "$virdes_process_attempt" -ge 20 ]; then
    echo "Playwright browser did not become ready" >&2
    exit 1
  fi
  sleep 1
done
virdes_processes=$(docker compose exec -T desktop ps -eo user:16,args)
echo "$virdes_processes" | rg -q '^desktop +/usr/local/bin/node /opt/playwright-mcp/node_modules/@playwright/mcp/cli.js'
echo "$virdes_processes" | rg -q '^desktop +/usr/lib/chromium/chromium'
echo "$virdes_processes" | rg -q '^desktop +/usr/bin/xfce4-session'
echo "$virdes_processes" | rg -q '^desktop +xfce4-panel'
echo "$virdes_processes" | rg -q '^virdesapi +/usr/bin/python3 -m control.api'
echo "$virdes_processes" | rg -q '^virdesapi +/usr/local/bin/virdes-computer-mcp'
# The removed bundled agent must leave no process and no user behind. The
# name is split so the retired product name stays out of the test source.
virdes_removed_agent='cod'"dy"
if echo "$virdes_processes" | rg -qi "$virdes_removed_agent"; then
  echo "the bundled agent process must not run in the container" >&2
  exit 1
fi
if docker compose exec -T desktop id "$virdes_removed_agent" >/dev/null 2>&1; then
  echo "the bundled agent user must not exist in the container" >&2
  exit 1
fi
# The token-free :8090 listener serves health checks only; MCP surfaces live
# on the bearer-token :8091 listener.
virdes_health_status=$(docker compose exec -T desktop curl -sS -o /dev/null -w '%{http_code}' http://127.0.0.1:8090/mcp)
[ "$virdes_health_status" = 404 ]
virdes_health_status=$(docker compose exec -T desktop curl -sS -o /dev/null -w '%{http_code}' http://127.0.0.1:8090/playwright/mcp)
[ "$virdes_health_status" = 404 ]
docker compose exec -T desktop curl -fsS http://127.0.0.1:8090/healthz | rg -q '"status":"ok"'
if echo "$virdes_processes" | rg -q -- '--no-sandbox'; then
  echo "Chromium is running without its application sandbox" >&2
  exit 1
fi

virdes_runtime_permissions=$(docker compose exec -T desktop stat -c '%U:%G %a %n' \
  /run/ai-desktop/operator-token /run/ai-desktop/human-token /run/virdes-install/installer.sock)
echo "$virdes_runtime_permissions" | rg -q '^virdesapi:virdesapi 600 /run/ai-desktop/operator-token$'
echo "$virdes_runtime_permissions" | rg -q '^virdesapi:virdesapi 600 /run/ai-desktop/human-token$'
echo "$virdes_runtime_permissions" | rg -q '^root:virdesaccess 660 /run/virdes-install/installer.sock$'
docker compose exec -T --user desktop desktop sh -c \
  'test ! -r /run/ai-desktop/operator-token && test ! -r /run/ai-desktop/human-token && test -w /run/virdes-install/installer.sock'
docker compose exec -T --user desktop desktop sh -c \
  'test -r /home/desktop/.agents/skills/virtual-desktop/SKILL.md && \
   test ! -e /home/desktop/.agents/skills/os-operator'
docker compose exec -T --user desktop desktop bash -lc \
  'virdesctl status | rg -q "\"owner\"|lease"'

# Desktop toolchain (#3): the shipped image must give the desktop user a
# working build basics set — compilers, git/ssh, Node 22 with npm/npx
# reused from the Playwright build stage (never Debian's nodejs), Python
# venv+pip, and the small utilities — with no approval step.
docker compose exec -T --user desktop desktop sh -c '
  set -eu
  git --version
  ssh -V
  cc --version | head -n 1
  c++ --version | head -n 1
  test "$(node --version | cut -d. -f1)" = "v22"
  node --version
  npm --version
  npx --version
  python3 --version
  rg --version | head -n 1
  jq --version
  unzip -v | head -n 1
  mousepad --version
  test -f /usr/share/applications/org.xfce.mousepad.desktop
  node /opt/playwright-mcp/node_modules/@playwright/mcp/cli.js --version
  virdes_venv_dir=$(mktemp -d)
  python3 -m venv "$virdes_venv_dir/venv"
  "$virdes_venv_dir/venv/bin/pip" --version
  rm -rf "$virdes_venv_dir"
'

# virdes-install (#29): the desktop user installs apt packages directly through
# the root broker and mise tools without any approval. `tree` is tiny; the
# second run must report "unchanged", a shell-injection name must fail, and
# the completed install must surface on the events feed.
docker compose exec -T --user desktop desktop bash -lc '
  set -eu
  virdes-install tree | tee /tmp/virdes-smoke-install1.txt
  head -n 1 /tmp/virdes-smoke-install1.txt | grep -Eq "^(installed|unchanged)  tree"
  virdes-install tree | tee /tmp/virdes-smoke-install2.txt
  grep -Eq "^unchanged  tree" /tmp/virdes-smoke-install2.txt
  if virdes-install "tree;id"; then
    echo "virdes-install accepted an injected package name" >&2
    exit 1
  fi
  mise --version
'
virdes_event_attempt=0
until curl -fsS -H "$virdes_auth" "$virdes_base/api/v1/events" \
  | rg -q 'install\.completed'; do
  virdes_event_attempt=$((virdes_event_attempt + 1))
  if [ "$virdes_event_attempt" -ge 30 ]; then
    echo "install.completed event did not appear within 30s" >&2
    exit 1
  fi
  sleep 1
done

# Terminal isolation (bug #2): sessions must run as the desktop user, so
# they cannot read operator tokens (the installer socket stays reachable),
# while workspace file ownership stays desktop. The session name carries
# this script's PID and the cleanup trap is only installed after a
# successful create, so a failed create can never destroy a pre-existing
# session; the workspace probe uses mktemp so it can never delete a
# pre-existing file.
# Sentinels are written with an embedded "" so the echoed command line can
# never match them.
virdes_terminal_name="virdes-smoke-$$"
virdes_terminal_cleanup() {
  curl -fsS -X POST -H "$virdes_auth" -H 'Content-Type: application/json' \
    -d '{}' \
    "$virdes_base/api/v1/terminals/$virdes_terminal_name/destroy" >/dev/null 2>&1 || true
}
curl -fsS -X POST -H "$virdes_auth" -H 'Content-Type: application/json' \
  -d "{\"name\":\"$virdes_terminal_name\"}" \
  "$virdes_base/api/v1/terminals" >/dev/null
trap virdes_terminal_cleanup EXIT
virdes_terminal_cmd_file=$(mktemp /tmp/virdes-terminal-cmd.XXXXXX)
cat > "$virdes_terminal_cmd_file" <<'VIRDES_TERMINAL_CMD'
ok=1; f=$(mktemp "$HOME/workspace/virdes-smoke.XXXXXX") || { echo VIRDES_SMOKE_CHECK""_FAIL_CREATE; ok=0; f=; }; [ "$(id -un)" = desktop ] || { echo VIRDES_SMOKE_CHECK""_FAIL_USER; ok=0; }; if [ -n "$f" ]; then printf 'virdes-smoke\n' > "$f" && grep -q '^virdes-smoke$' "$f" || { echo VIRDES_SMOKE_CHECK""_FAIL_WRITE; ok=0; }; [ -f "$f" ] && [ "$(stat -c %U "$f")" = desktop ] || { echo VIRDES_SMOKE_CHECK""_FAIL_OWNER; ok=0; }; printf 'virdes-smoke-2\n' >> "$f" && grep -q '^virdes-smoke-2$' "$f" || { echo VIRDES_SMOKE_CHECK""_FAIL_APPEND; ok=0; }; rm -f "$f" && [ ! -e "$f" ] || { echo VIRDES_SMOKE_CHECK""_FAIL_DELETE; ok=0; }; fi; for t in /run/ai-desktop/operator-token /run/ai-desktop/human-token; do [ ! -r "$t" ] || { echo VIRDES_SMOKE_CHECK""_FAIL_TOKEN; ok=0; }; done; grep -q '/run/virdes-install/installer.sock' /proc/net/unix || { echo VIRDES_SMOKE_CHECK""_FAIL_SOCKET; ok=0; }; python3 -c 'import socket; raise SystemExit(0 if socket.socket(socket.AF_UNIX).connect_ex("/run/virdes-install/installer.sock") == 0 else 1)' 2>/dev/null || { echo VIRDES_SMOKE_CHECK""_FAIL_SOCKET; ok=0; }; [ "$ok" = 1 ] && echo VIRDES_SMOKE_CHECK""_DONE_OK || echo VIRDES_SMOKE_CHECK""_DONE_FAIL
VIRDES_TERMINAL_CMD
virdes_terminal_input=$(python3 -c 'import json,sys; print(json.dumps({"text": open(sys.argv[1]).read().rstrip("\n"), "enter": True}))' "$virdes_terminal_cmd_file")
rm -f "$virdes_terminal_cmd_file"
curl -fsS -X POST -H "$virdes_auth" -H 'Content-Type: application/json' \
  -d "$virdes_terminal_input" \
  "$virdes_base/api/v1/terminals/$virdes_terminal_name/input" >/dev/null
virdes_terminal_attempt=0
virdes_terminal_output=
until virdes_terminal_output=$(curl -fsS -H "$virdes_auth" \
  "$virdes_base/api/v1/terminals/$virdes_terminal_name/capture" \
  | python3 -c 'import json,sys; print(json.load(sys.stdin).get("output", ""))') \
  && printf '%s' "$virdes_terminal_output" | rg -q 'VIRDES_SMOKE_CHECK_DONE'; do
  virdes_terminal_attempt=$((virdes_terminal_attempt + 1))
  if [ "$virdes_terminal_attempt" -ge 30 ]; then
    echo "terminal isolation command did not finish within 30s" >&2
    printf '%s\n' "$virdes_terminal_output" >&2
    exit 1
  fi
  sleep 1
done
if printf '%s' "$virdes_terminal_output" | rg -q 'VIRDES_SMOKE_CHECK_FAIL'; then
  echo "terminal isolation check failed:" >&2
  printf '%s\n' "$virdes_terminal_output" >&2
  exit 1
fi
printf '%s' "$virdes_terminal_output" | rg -q 'VIRDES_SMOKE_CHECK_DONE_OK'
curl -fsS -X POST -H "$virdes_auth" -H 'Content-Type: application/json' \
  -d '{}' \
  "$virdes_base/api/v1/terminals/$virdes_terminal_name/destroy" >/dev/null
trap - EXIT

# Desktop storage layout (bug #22): the shared directories must exist with
# desktop ownership and .cache/tmp must be private (0700). The seven storage
# variables must carry their exact values both in an agent terminal (through
# the authenticated terminal API) and in an xfce4-terminal that is a real
# child of the XFCE session — launched through the panel launcher, whose
# parent is xfce4-panel, not the agent terminal. Both contexts run the same
# probe script, which also writes a probe file under every pointed directory
# and binds a Unix socket below TMPDIR. Probe files are mktemp-created inside
# the container so cleanup can only ever remove names this run generated, and
# the env session is destroyed only when this run created it.
virdes_env_terminal="virdes-smoke-env-$$"
virdes_env_created=0
virdes_gui_pid=
virdes_gui_launch_file=$(mktemp /tmp/virdes-gui-launch.XXXXXX)
virdes_probe_script=
virdes_probe_out=
virdes_storage_cleanup() {
  if [ "$virdes_env_created" = 1 ]; then
    if curl -fsS -X POST -H "$virdes_auth" -H 'Content-Type: application/json' \
      -d '{}' \
      "$virdes_base/api/v1/terminals/$virdes_env_terminal/destroy" >/dev/null 2>&1; then
      virdes_env_created=0
    fi
  fi
  if [ -n "$virdes_gui_pid" ]; then
    docker compose exec -T --user desktop desktop kill "$virdes_gui_pid" >/dev/null 2>&1 || true
    virdes_gui_pid=
  fi
  if [ -n "$virdes_probe_script" ]; then
    docker compose exec -T --user desktop desktop rm -f "$virdes_probe_script" >/dev/null 2>&1 || true
  fi
  if [ -n "$virdes_probe_out" ]; then
    docker compose exec -T --user desktop desktop rm -f "$virdes_probe_out" >/dev/null 2>&1 || true
  fi
  rm -f "$virdes_gui_launch_file"
}
trap virdes_storage_cleanup EXIT

virdes_storage_stat=$(docker compose exec -T --user desktop desktop stat -c '%U:%G %a %F %n' \
  /home/desktop/.cache /home/desktop/.cache/tmp /home/desktop/scratch \
  /home/desktop/artifacts /home/desktop/workspace /home/desktop/Downloads)
echo "$virdes_storage_stat" | rg -q '^desktop:desktop 755 directory /home/desktop/\.cache$'
echo "$virdes_storage_stat" | rg -q '^desktop:desktop 700 directory /home/desktop/\.cache/tmp$'
echo "$virdes_storage_stat" | rg -q '^desktop:desktop 755 directory /home/desktop/scratch$'
echo "$virdes_storage_stat" | rg -q '^desktop:desktop 755 directory /home/desktop/artifacts$'
echo "$virdes_storage_stat" | rg -q '^desktop:\S+ [0-9]+ directory /home/desktop/workspace$'
echo "$virdes_storage_stat" | rg -q '^desktop:\S+ [0-9]+ directory /home/desktop/Downloads$'

virdes_probe_script=$(docker compose exec -T --user desktop desktop \
  mktemp /home/desktop/.cache/tmp/virdes-smoke22.XXXXXX)
virdes_probe_out=$(docker compose exec -T --user desktop desktop \
  mktemp /home/desktop/.cache/tmp/virdes-smoke22-out.XXXXXX)
docker compose exec -T --user desktop desktop sh -c \
  "cat > '$virdes_probe_script' && chmod 755 '$virdes_probe_script'" <<'VIRDES_STORAGE_PROBE'
#!/bin/sh
out=${1:-}
[ -n "$out" ] && : > "$out"
emit() { printf '%s\n' "$1"; if [ -n "$out" ]; then printf '%s\n' "$1" >> "$out"; fi; }
ok=1
bad() { emit "VIRDES_SMOKE_ENV_FAIL_$1"; ok=0; }
[ "$XDG_CACHE_HOME" = "/home/desktop/.cache" ] || bad XDG_CACHE_HOME
[ "$TMPDIR" = "/home/desktop/.cache/tmp" ] || bad TMPDIR
[ "$npm_config_cache" = "/home/desktop/.cache/npm" ] || bad npm_config_cache
[ "$PIP_CACHE_DIR" = "/home/desktop/.cache/pip" ] || bad PIP_CACHE_DIR
[ "$GOCACHE" = "/home/desktop/.cache/go-build" ] || bad GOCACHE
[ "$GOMODCACHE" = "/home/desktop/.cache/go-mod" ] || bad GOMODCACHE
[ "$PLAYWRIGHT_BROWSERS_PATH" = "/home/desktop/.cache/ms-playwright" ] || bad PLAYWRIGHT_BROWSERS_PATH
try_write() {
  mkdir -p "$1" 2>/dev/null || { bad "WRITE_$2"; return; }
  f=$(mktemp "$1/.virdes-smoke22.XXXXXX" 2>/dev/null) || { bad "WRITE_$2"; return; }
  rm -f "$f" || bad "WRITE_$2"
}
try_write "$XDG_CACHE_HOME" XDG_CACHE_HOME
try_write "$npm_config_cache" npm_config_cache
try_write "$PIP_CACHE_DIR" PIP_CACHE_DIR
try_write "$GOCACHE" GOCACHE
try_write "$GOMODCACHE" GOMODCACHE
try_write "$PLAYWRIGHT_BROWSERS_PATH" PLAYWRIGHT_BROWSERS_PATH
try_write "$TMPDIR" TMPDIR
virdes_tmp_probe=$(mktemp "$TMPDIR/virdes-smoke22.XXXXXX" 2>/dev/null) && rm -f "$virdes_tmp_probe" || bad TMPDIR_MKTEMP
virdes_sock_dir=$(mktemp -d "$TMPDIR/virdes-smoke22.XXXXXX" 2>/dev/null) || bad TMPDIR_SOCKDIR
if [ -n "$virdes_sock_dir" ]; then
  python3 -c 'import socket,sys; s=socket.socket(socket.AF_UNIX); s.bind(sys.argv[1]); s.close()' "$virdes_sock_dir/virdes-smoke22.sock" 2>/dev/null || bad TMPDIR_SOCKET
  rm -f "$virdes_sock_dir/virdes-smoke22.sock" || bad TMPDIR_SOCKET_RM
  rmdir "$virdes_sock_dir" || bad TMPDIR_SOCKDIR_RM
fi
[ "$ok" = 1 ] && emit VIRDES_SMOKE_ENV_DONE_OK || emit VIRDES_SMOKE_ENV_DONE_FAIL
VIRDES_STORAGE_PROBE

curl -fsS -X POST -H "$virdes_auth" -H 'Content-Type: application/json' \
  -d "{\"name\":\"$virdes_env_terminal\"}" \
  "$virdes_base/api/v1/terminals" >/dev/null
virdes_env_created=1
virdes_env_input=$(python3 -c 'import json,sys; print(json.dumps({"text": "bash " + sys.argv[1], "enter": True}))' "$virdes_probe_script")
curl -fsS -X POST -H "$virdes_auth" -H 'Content-Type: application/json' \
  -d "$virdes_env_input" \
  "$virdes_base/api/v1/terminals/$virdes_env_terminal/input" >/dev/null
virdes_env_attempt=0
virdes_env_output=
until virdes_env_output=$(curl -fsS -H "$virdes_auth" \
  "$virdes_base/api/v1/terminals/$virdes_env_terminal/capture" \
  | python3 -c 'import json,sys; print(json.load(sys.stdin).get("output", ""))') \
  && printf '%s' "$virdes_env_output" | rg -q 'VIRDES_SMOKE_ENV_DONE'; do
  virdes_env_attempt=$((virdes_env_attempt + 1))
  if [ "$virdes_env_attempt" -ge 30 ]; then
    echo "agent terminal storage env probe did not finish within 30s" >&2
    printf '%s\n' "$virdes_env_output" >&2
    exit 1
  fi
  sleep 1
done
if printf '%s' "$virdes_env_output" | rg -q 'VIRDES_SMOKE_ENV_FAIL'; then
  echo "agent terminal storage env check failed:" >&2
  printf '%s\n' "$virdes_env_output" >&2
  exit 1
fi
printf '%s' "$virdes_env_output" | rg -q 'VIRDES_SMOKE_ENV_DONE_OK'
if [ "$virdes_env_created" = 1 ]; then
  if curl -fsS -X POST -H "$virdes_auth" -H 'Content-Type: application/json' \
    -d '{}' \
    "$virdes_base/api/v1/terminals/$virdes_env_terminal/destroy" >/dev/null; then
    virdes_env_created=0
  fi
fi

docker compose exec -T --user desktop desktop python3 - \
  "$virdes_probe_script" "$virdes_probe_out" > "$virdes_gui_launch_file" <<'VIRDES_GUI_LAUNCH'
import subprocess
import sys
import time

import pyatspi

script_path, out_path = sys.argv[1], sys.argv[2]


def xdotool(*args):
    return subprocess.run(["xdotool", *args], capture_output=True, text=True).stdout


def parent_comm(pid):
    try:
        stat = open("/proc/%s/stat" % pid).read()
        ppid = stat.rsplit(")", 1)[1].split()[1]
        return open("/proc/%s/comm" % ppid).read().strip()
    except Exception:
        return ""


def terminal_pids():
    out = subprocess.run(
        ["pgrep", "-x", "xfce4-terminal"], capture_output=True, text=True
    ).stdout
    return set(out.split())


def launcher_button():
    desktop = pyatspi.Registry.getDesktop(0)

    def walk(node):
        try:
            if node.name == "Xfce Terminal" and node.getRoleName() == "push button":
                return node
        except Exception:
            pass
        for i in range(node.childCount):
            found = walk(node.getChildAtIndex(i))
            if found is not None:
                return found
        return None

    for i in range(desktop.childCount):
        app = desktop.getChildAtIndex(i)
        if app.name == "xfce4-panel":
            button = walk(app)
            if button is not None:
                return button
    return None


subprocess.run(["xdotool", "mousemove", "720", "899"], check=False)
time.sleep(0.5)
button = launcher_button()
if button is None:
    raise SystemExit("xfce4-terminal launcher not found on the panel")
x, y, w, h = button.queryComponent().getExtents(0)
subprocess.run(
    ["xdotool", "mousemove", str(x + w // 2), str(y + h // 2)], check=True
)
time.sleep(1)
before = terminal_pids()
subprocess.run(["xdotool", "click", "1"], check=True)

deadline = time.time() + 20
pid = None
while time.time() < deadline and pid is None:
    for w in xdotool("search", "--class", "xfce4-terminal").split():
        p = xdotool("getwindowpid", w).strip()
        if not p or p == "1" or p in before:
            continue
        if parent_comm(p) == "xfce4-panel":
            xdotool("windowactivate", w)
            time.sleep(0.5)
            xdotool("type", "--delay", "15", "bash %s %s" % (script_path, out_path))
            xdotool("key", "Return")
            pid = p
            break
    if pid is None:
        time.sleep(0.5)
if pid is None:
    raise SystemExit("no new xfce4-terminal window appeared")
print(pid)
VIRDES_GUI_LAUNCH
virdes_gui_pid=$(cat "$virdes_gui_launch_file")
[ -n "$virdes_gui_pid" ]

virdes_gui_attempt=0
until docker compose exec -T desktop sh -c \
  "grep -q 'VIRDES_SMOKE_ENV_DONE' '$virdes_probe_out'" 2>/dev/null; do
  virdes_gui_attempt=$((virdes_gui_attempt + 1))
  if [ "$virdes_gui_attempt" -ge 30 ]; then
    echo "GUI terminal storage env probe did not finish within 30s" >&2
    docker compose exec -T desktop cat "$virdes_probe_out" >&2 2>/dev/null || true
    exit 1
  fi
  sleep 1
done
virdes_gui_out=$(docker compose exec -T desktop cat "$virdes_probe_out")
echo "$virdes_gui_out" | rg -q 'VIRDES_SMOKE_ENV_DONE_OK'
if echo "$virdes_gui_out" | rg -q 'VIRDES_SMOKE_ENV_FAIL'; then
  echo "GUI terminal storage env check failed:" >&2
  printf '%s\n' "$virdes_gui_out" >&2
  exit 1
fi

if [ -n "$virdes_gui_pid" ]; then
  docker compose exec -T --user desktop desktop kill "$virdes_gui_pid" >/dev/null 2>&1 || true
  sleep 1
  virdes_gui_pid=
fi
docker compose exec -T --user desktop desktop rm -f \
  "$virdes_probe_script" "$virdes_probe_out"
rm -f "$virdes_gui_launch_file"
trap - EXIT

curl -fsS -H "$virdes_auth" "$virdes_base/api/v1/accessibility" \
  | python3 -c 'import json,sys; data=json.load(sys.stdin); assert data["role"] == "desktop frame"'

curl -fsS "$virdes_base/metrics" | rg -q 'virdes_info'
curl -fsS "$virdes_base/api/v1/health" \
  | python3 -c 'import json,sys; assert json.load(sys.stdin)["profile"] == "dev"'
[ "$(curl -sS -o /dev/null -w '%{http_code}' -X POST \
  -H "$virdes_auth" -H 'Content-Type: application/json' -d '{"profile":"demo"}' \
  "$virdes_base/api/v1/profile")" = 403 ]
curl -fsS -X POST \
  -H "$virdes_human_auth" -H 'Content-Type: application/json' \
  -d '{"profile":"demo"}' "$virdes_base/api/v1/profile" >/dev/null
virdes_showcase_ok=0
for _ in 1 2 3 4 5; do
  curl -fsS -X POST \
    -H "$virdes_auth" -H 'Content-Type: application/json' \
    -d '{"agentId":"container-smoke"}' \
    "$virdes_base/api/v1/control/agent/claim" >/dev/null
  curl -fsS -X POST \
    -H "$virdes_auth" -H 'Content-Type: application/json' \
    -d '{"agentId":"container-smoke","actions":[{"type":"move","x":400,"y":300}]}' \
    "$virdes_base/api/v1/input" >/dev/null
  if curl -fsS "$virdes_base/api/v1/health" \
    | python3 -c 'import json,sys; data=json.load(sys.stdin); assert "recording" in data and "streaming" in data; assert data["showcase"]["zoom"] == 2.0; assert data["showcase"]["pivot"] == {"x": 400, "y": 300}'; then
    virdes_showcase_ok=1
    break
  fi
done
[ "$virdes_showcase_ok" = 1 ]

curl -fsS -X POST \
  -H "$virdes_auth" -H 'Content-Type: application/json' \
  -d '{"agentId":"container-smoke"}' \
  "$virdes_base/api/v1/control/agent/claim" >/dev/null
curl -fsS -X POST \
  -H "$virdes_auth" -H 'Content-Type: application/json' \
  -d '{}' \
  "$virdes_base/api/v1/recording/start" >/dev/null
sleep 1
curl -fsS -X POST \
  -H "$virdes_auth" -H 'Content-Type: application/json' \
  -d '{"agentId":"container-smoke","actions":[{"type":"move","x":1100,"y":700},{"type":"text","text":"smoke-secret"}]}' \
  "$virdes_base/api/v1/input" >/dev/null
# A pause in which nothing happens; the saved video must leave most of it out.
sleep 5
curl -fsS -X POST \
  -H "$virdes_auth" -H 'Content-Type: application/json' \
  -d '{"agentId":"container-smoke","actions":[{"type":"move","x":400,"y":300}]}' \
  "$virdes_base/api/v1/input" >/dev/null
virdes_recording_result=$(curl -fsS -X POST \
  -H "$virdes_auth" -H 'Content-Type: application/json' \
  -d '{}' \
  "$virdes_base/api/v1/recording/stop")
virdes_recording_path=$(printf '%s' "$virdes_recording_result" \
  | python3 -c 'import json,sys; data=json.load(sys.stdin); assert data["status"]=="saved", data; assert data["sizeBytes"]>0; assert data["skippedMs"]>1500, data; assert data["videoDurationMs"]<data["durationMs"]-1500, data; print(data["path"])')
docker compose exec -T desktop ffprobe -v error \
  -show_entries stream=width,height \
  -of csv=p=0:s=x \
  "$virdes_recording_path" | rg -q '^1440x900$'
curl -fsS -X POST -H "$virdes_auth" -H 'Content-Type: application/json' -d '{}' \
  -o /tmp/virdes-smoke-review.jpg "$virdes_base/api/v1/recording/review"
file /tmp/virdes-smoke-review.jpg | rg -q 'JPEG image data.* 1452x'
# The capture stays for a second render; its timeline must not hold typed text.
virdes_timeline_path="$(dirname "$virdes_recording_path")/.$(basename "$virdes_recording_path" .mp4).timeline.json"
docker compose exec -T desktop cat "$virdes_timeline_path" \
  | python3 -c 'import json,sys; raw=sys.stdin.read(); data=json.loads(raw); assert data["rendered"] is True; assert "smoke-secret" not in raw; assert {"move","type"} <= {a["kind"] for a in data["actions"]}; assert data["windows"], data'
curl -fsS -X POST \
  -H "$virdes_auth" -H 'Content-Type: application/json' \
  -d '{"keepPauses":true}' \
  "$virdes_base/api/v1/recording/render" \
  | python3 -c 'import json,sys; data=json.load(sys.stdin); assert data["status"]=="saved" and data["skippedMs"]==0, data; assert data["videoDurationMs"]>data["durationMs"]-1000, data'

# A person can open their web apps. VirDes's own services must not be among them: a new
# one that runs as the desktop user belongs in VIRDES_PORTS of preview.py.
curl -fsS -H "$virdes_human_auth" "$virdes_base/api/v1/previews" | rg -q '"ports":\[\]'
virdes_preview_port=$(curl -sS -X POST -H "$virdes_human_auth" -H 'Content-Type: application/json' \
  -d '{"port":9222}' "$virdes_base/api/v1/previews/open")
echo "$virdes_preview_port" | rg -q 'PORT_RESERVED'
virdes_status=$(curl -sS -o /dev/null -w '%{http_code}' -H 'Host: 9222.localhost' "$virdes_base/json")
[ "$virdes_status" = 401 ]

curl -fsSI "$virdes_base/" | rg -qi '^Content-Security-Policy:'

echo "Container smoke checks passed"
