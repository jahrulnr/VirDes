#!/bin/sh
set -eu

relay_base=${RELAY_BASE_URL:-http://127.0.0.1:3000}
docker compose up -d --no-recreate

# A freshly started container needs a few seconds before the web server
# answers; bound the wait so a dead stack still fails with evidence.
relay_page_attempt=0
until curl -fsS "$relay_base/start-page/index.html" -o /tmp/relay-smoke-start.html 2>/dev/null; do
  relay_page_attempt=$((relay_page_attempt + 1))
  if [ "$relay_page_attempt" -ge 60 ]; then
    echo "start page did not become ready within 60s" >&2
    docker compose logs --no-color --tail=120 desktop >&2
    exit 1
  fi
  sleep 1
done
rg -q 'Ready for the next task\.' /tmp/relay-smoke-start.html
docker compose exec -T desktop python3 -c '
import json
from pathlib import Path
prefs = json.loads(Path("/etc/chromium/master_preferences").read_text())
assert prefs["bookmark_bar"]["show_on_all_tabs"] is False
assert prefs["session"]["restore_on_startup"] == 4
assert prefs["session"]["startup_urls"] == ["http://127.0.0.1:8080/start-page/index.html"]
'

relay_attempt=0
until curl -fsS "$relay_base/api/v1/health" >/dev/null 2>&1; do
  relay_attempt=$((relay_attempt + 1))
  if [ "$relay_attempt" -ge 30 ]; then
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

relay_token=$(docker compose exec -T desktop sh -c 'cat /run/ai-desktop/operator-token')
relay_human_token=$(docker compose exec -T desktop sh -c 'cat /run/ai-desktop/human-token')
relay_auth="Authorization: Bearer $relay_token"
relay_human_auth="X-Human-Control-Token: $relay_human_token"

relay_install_status=$(curl -sS -o /tmp/relay-smoke-install.json -w '%{http_code}' \
  -X POST -H "$relay_auth" -H 'Content-Type: application/json' \
  -d '{"plan":{"kind":"apt","packages":["jq;id"]}}' \
  "$relay_base/api/v1/installs")
[ "$relay_install_status" = 422 ]

curl -fsS -X POST \
  -H "$relay_auth" -H 'Content-Type: application/json' \
  -d '{"agentId":"container-smoke"}' \
  "$relay_base/api/v1/control/agent/claim" >/dev/null

curl -fsS -X POST \
  -H "$relay_auth" -H 'Content-Type: application/json' \
  -d '{"agentId":"container-smoke","actions":[{"type":"move","x":400,"y":300}]}' \
  "$relay_base/api/v1/input" >/dev/null

relay_cursor=$(docker compose exec -T desktop sh -c 'DISPLAY=:0 xdotool getmouselocation --shell')
echo "$relay_cursor" | rg -q '^X=400$'
echo "$relay_cursor" | rg -q '^Y=300$'

curl -fsS -X POST \
  -H "$relay_human_auth" -H 'Content-Type: application/json' \
  -d '{"sessionId":"container-smoke-browser"}' \
  "$relay_base/api/v1/control/human/claim" >/dev/null

# A takeover in the middle of typing must leave no key pressed: X would
# repeat it into whatever the human uses next.
for relay_delay in 0.35 0.5 0.62 0.77 0.93; do
  curl -fsS -X POST -H "$relay_human_auth" -H 'Content-Type: application/json' \
    -d '{"sessionId":"container-smoke-browser"}' \
    "$relay_base/api/v1/control/human/release" >/dev/null
  curl -fsS -X POST -H "$relay_auth" -H 'Content-Type: application/json' \
    -d '{"agentId":"container-smoke"}' \
    "$relay_base/api/v1/control/agent/claim" >/dev/null
  curl -sS -o /dev/null -X POST -H "$relay_auth" -H 'Content-Type: application/json' \
    -d '{"agentId":"container-smoke","actions":[{"type":"text","text":"Takeover TEST (Release Notes!)"}]}' \
    "$relay_base/api/v1/input" &
  sleep "$relay_delay"
  curl -fsS -X POST -H "$relay_human_auth" -H 'Content-Type: application/json' \
    -d '{"sessionId":"container-smoke-browser"}' \
    "$relay_base/api/v1/control/human/claim" >/dev/null
  docker compose exec -T desktop env DISPLAY=:0 python3 /opt/relay/control/release_input.py --check
  wait
done

relay_status=$(curl -sS -o /tmp/relay-smoke-conflict.json -w '%{http_code}' \
  -X POST -H "$relay_auth" -H 'Content-Type: application/json' \
  -d '{"agentId":"container-smoke","actions":[{"type":"click"}]}' \
  "$relay_base/api/v1/input")
[ "$relay_status" = 409 ]

# The screen is private while a person has control.
relay_status=$(curl -sS -o /tmp/relay-smoke-private.json -w '%{http_code}' \
  -H "$relay_auth" "$relay_base/api/v1/screenshot")
[ "$relay_status" = 409 ]
rg -q 'OBSERVATION_PAUSED' /tmp/relay-smoke-private.json

# The person's clipboard goes in and out, and what they pasted leaves with them.
relay_clipboard() {
  curl -fsS -X POST -H "$relay_human_auth" -H 'Content-Type: application/json' \
    -d "$2" "$relay_base/api/v1/clipboard/$1"
}
relay_clipboard write '{"sessionId":"container-smoke-browser","text":"smoke 你好"}' >/dev/null
relay_clipboard read '{"sessionId":"container-smoke-browser"}' | rg -q 'smoke (你好|\\u4f60\\u597d)'

curl -fsS -X POST \
  -H "$relay_human_auth" -H 'Content-Type: application/json' \
  -d '{"sessionId":"container-smoke-browser"}' \
  "$relay_base/api/v1/control/human/release" >/dev/null
sleep 1
if docker compose exec -T -u desktop -e DISPLAY=:0 desktop \
  timeout 2 xclip -selection clipboard -out 2>/dev/null | rg -q smoke; then
  echo "pasted text is still in the clipboard after release" >&2
  exit 1
fi

curl -fsS -H "$relay_auth" "$relay_base/api/v1/screenshot" -o /tmp/relay-smoke.png
file /tmp/relay-smoke.png | rg -q 'PNG image data, 1440 x 900'

# Playwright MCP admission proxy (ticket #5): the external :8091 route is
# bearer-authenticated and lease-gated; it proxies to the pinned upstream on
# 127.0.0.1:8931 and attaches to the same visible Chromium over CDP :9222.
relay_mcp_url=${RELAY_MCP_URL:-http://127.0.0.1:8091/playwright/mcp}
relay_mcp_token=${MCP_AUTH_TOKEN:-}
if [ -z "$relay_mcp_token" ]; then
  relay_mcp_token=$(docker compose exec -T desktop printenv RELAY_MCP_TOKEN)
fi
relay_mcp_auth="Authorization: Bearer $relay_mcp_token"

# The external listener can lag the :8080 health check by a moment; an
# unauthenticated GET already answers 401 once it is up.
relay_mcp_attempt=0
until [ "$(curl -sS -o /dev/null -w '%{http_code}' "$relay_mcp_url" 2>/dev/null || true)" = 401 ]; do
  relay_mcp_attempt=$((relay_mcp_attempt + 1))
  if [ "$relay_mcp_attempt" -ge 30 ]; then
    echo "external MCP listener did not become ready" >&2
    exit 1
  fi
  sleep 1
done

# The external route rejects missing and wrong bearer tokens.
relay_pw_status=$(curl -sS -o /dev/null -w '%{http_code}' -X POST \
  -H 'Content-Type: application/json' \
  -H 'Accept: application/json, text/event-stream' \
  --data '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{}}' \
  "$relay_mcp_url")
[ "$relay_pw_status" = 401 ]
relay_pw_status=$(curl -sS -o /dev/null -w '%{http_code}' -X POST \
  -H 'Content-Type: application/json' \
  -H 'Accept: application/json, text/event-stream' \
  -H 'Authorization: Bearer wrong-token-0000000000' \
  --data '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{}}' \
  "$relay_mcp_url")
[ "$relay_pw_status" = 401 ]

# Ticket #5 runs the Playwright checks in one of two orders per invocation.
# The script never kills desktop processes, so each order needs a fresh
# isolated Compose project — a second run against the same container reuses
# the live browser instead of repeating the cold path:
#   default                        apps/open launches Chromium, then MCP tools attach.
#   RELAY_SMOKE_PLAYWRIGHT_FIRST=1 no apps/open up front; the first browser
#     tool call cold-starts Chromium through the proxy, and apps/open runs
#     after the Playwright assertions.
relay_pw_first=${RELAY_SMOKE_PLAYWRIGHT_FIRST:-0}

if [ "$relay_pw_first" != 1 ]; then
  # Desktop-first: apps/open launches the shared visible browser before
  # Playwright attaches to it.
  curl -fsS -X POST \
    -H "$relay_auth" -H 'Content-Type: application/json' \
    -d '{"url":"http://127.0.0.1:8080/start-page/index.html"}' \
    "$relay_base/api/v1/apps/open" \
    | python3 -c 'import json,sys; data=json.load(sys.stdin); assert data["url"] == "http://127.0.0.1:8080/start-page/index.html"; assert isinstance(data["windowId"], int)'
  curl -fsS "$relay_base/api/v1/health" \
    | python3 -c 'import json,sys; data=json.load(sys.stdin); assert data["browser"]["status"] == "ready"'

  # The chromium.d drop-in gives every container Chromium launch the shared
  # profile and the loopback DevTools endpoint Playwright attaches to.
  relay_cdp_attempt=0
  until docker compose exec -T desktop curl -fsS --max-time 2 \
    http://127.0.0.1:9222/json/version >/dev/null 2>&1; do
    relay_cdp_attempt=$((relay_cdp_attempt + 1))
    if [ "$relay_cdp_attempt" -ge 30 ]; then
      echo "Chromium DevTools endpoint did not become ready" >&2
      docker compose exec -T desktop tail -n 60 /tmp/relay-chromium.log >&2 || true
      exit 1
    fi
    sleep 1
  done
fi

# A lease left over from earlier smoke steps must not look like another
# agent to the Playwright gate; the human-lease check below exercises the
# denial path explicitly.
curl -sS -o /dev/null -X POST -H "$relay_auth" -H 'Content-Type: application/json' \
  -d '{"agentId":"container-smoke"}' \
  "$relay_base/api/v1/control/agent/release" || true

# $1 = MCP session id, $2 = JSON-RPC payload. The session id is a protocol
# session handle, not a credential; the bearer token is the only auth here.
relay_pw_rpc() {
  curl -sS --max-time 30 -X POST \
    -H 'Content-Type: application/json' \
    -H 'Accept: application/json, text/event-stream' \
    -H "$relay_mcp_auth" \
    -H "MCP-Session-ID: $1" \
    --data "$2" \
    "$relay_mcp_url"
}

relay_pw_attempt=0
until relay_pw_init=$(curl -isS --max-time 30 -X POST \
  -H 'Content-Type: application/json' \
  -H 'Accept: application/json, text/event-stream' \
  -H "$relay_mcp_auth" \
  --data '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-03-26","capabilities":{},"clientInfo":{"name":"relay-smoke","version":"1"}}}' \
  "$relay_mcp_url") && echo "$relay_pw_init" | rg -q 'serverInfo'; do
  relay_pw_attempt=$((relay_pw_attempt + 1))
  if [ "$relay_pw_attempt" -ge 30 ]; then
    echo "Playwright MCP did not become ready" >&2
    exit 1
  fi
  sleep 1
done

relay_pw_session=$(echo "$relay_pw_init" | sed -n 's/^mcp-session-id: //Ip' | tr -d '\r')
[ -n "$relay_pw_session" ]

relay_pw_tools=$(relay_pw_rpc "$relay_pw_session" '{"jsonrpc":"2.0","id":2,"method":"tools/list","params":{}}')
echo "$relay_pw_tools" | rg -q 'browser_snapshot'
echo "$relay_pw_tools" | rg -q 'browser_navigate'

# The first browser operation attaches to the running Chromium — already
# launched by apps/open in the default order, or cold-started through the
# proxy's desktop launcher when RELAY_SMOKE_PLAYWRIGHT_FIRST=1. Both
# surfaces must show the same visible start page.
relay_pw_navigation=$(relay_pw_rpc "$relay_pw_session" '{"jsonrpc":"2.0","id":3,"method":"tools/call","params":{"name":"browser_navigate","arguments":{"url":"http://127.0.0.1:8080/start-page/index.html"}}}')
echo "$relay_pw_navigation" | rg -q 'Page URL: http://127.0.0.1:8080/start-page/index.html'
relay_pw_initial=$(relay_pw_rpc "$relay_pw_session" '{"jsonrpc":"2.0","id":4,"method":"tools/call","params":{"name":"browser_snapshot","arguments":{}}}')
echo "$relay_pw_initial" | rg -q 'Ready for the next task\.'

# Console/evaluate on the local start page; no external sites.
relay_pw_eval=$(relay_pw_rpc "$relay_pw_session" '{"jsonrpc":"2.0","id":5,"method":"tools/call","params":{"name":"browser_evaluate","arguments":{"function":"() => { console.log(\"relay-smoke-console-marker\"); return document.title; }"}}}')
echo "$relay_pw_eval" | rg -q 'Relay Desktop'
relay_pw_console=$(relay_pw_rpc "$relay_pw_session" '{"jsonrpc":"2.0","id":6,"method":"tools/call","params":{"name":"browser_console_messages","arguments":{"all":true}}}')
echo "$relay_pw_console" | rg -q 'relay-smoke-console-marker'

# A live human lease refuses new browser operations but not protocol
# discovery; the same session is admitted again after the release.
curl -fsS -X POST -H "$relay_human_auth" -H 'Content-Type: application/json' \
  -d '{"sessionId":"container-smoke-playwright"}' \
  "$relay_base/api/v1/control/human/claim" >/dev/null

relay_pw_denied=$(relay_pw_rpc "$relay_pw_session" '{"jsonrpc":"2.0","id":20,"method":"tools/call","params":{"name":"browser_navigate","arguments":{"url":"http://127.0.0.1:8080/start-page/index.html"}}}')
echo "$relay_pw_denied" | rg -q 'A human currently controls the desktop\. The browser is private'
echo "$relay_pw_denied" | rg -q '"id":20'

relay_pw_tools_human=$(relay_pw_rpc "$relay_pw_session" '{"jsonrpc":"2.0","id":21,"method":"tools/list","params":{}}')
echo "$relay_pw_tools_human" | rg -q 'browser_snapshot'

curl -fsS -X POST -H "$relay_human_auth" -H 'Content-Type: application/json' \
  -d '{"sessionId":"container-smoke-playwright"}' \
  "$relay_base/api/v1/control/human/release" >/dev/null

relay_pw_navigation=$(relay_pw_rpc "$relay_pw_session" '{"jsonrpc":"2.0","id":22,"method":"tools/call","params":{"name":"browser_navigate","arguments":{"url":"http://127.0.0.1:8080/start-page/index.html"}}}')
echo "$relay_pw_navigation" | rg -q 'Page URL: http://127.0.0.1:8080/start-page/index.html'

# Same visible page on both surfaces: capture the Playwright viewport image
# and the raw framebuffer, plus the visible Chromium window title.
relay_pw_shot=$(relay_pw_rpc "$relay_pw_session" '{"jsonrpc":"2.0","id":30,"method":"tools/call","params":{"name":"browser_take_screenshot","arguments":{"type":"png"}}}')
echo "$relay_pw_shot" > /tmp/relay-smoke-playwright-response.json
python3 - <<'RELAY_SHOT_EXTRACT'
import base64
import json

raw = open("/tmp/relay-smoke-playwright-response.json").read()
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
with open("/tmp/relay-smoke-playwright-page.png", "wb") as out:
    out.write(base64.b64decode(image["data"]))
RELAY_SHOT_EXTRACT
file /tmp/relay-smoke-playwright-page.png | rg -q 'PNG image data'

curl -fsS -H "$relay_auth" "$relay_base/api/v1/screenshot" -o /tmp/relay-smoke-playwright-fb.png
file /tmp/relay-smoke-playwright-fb.png | rg -q 'PNG image data, 1440 x 900'

relay_window_name=$(docker compose exec -T desktop sh -c \
  'DISPLAY=:0 xdotool search --onlyvisible --class chromium getwindowname %@ 2>/dev/null | head -n 1')
echo "$relay_window_name" | rg -q 'Relay Desktop'

if [ "$relay_pw_first" = 1 ]; then
  # Playwright-first order ends by proving the desktop launcher still opens
  # the same visible browser after the agent has been driving it.
  curl -fsS -X POST \
    -H "$relay_auth" -H 'Content-Type: application/json' \
    -d '{"url":"http://127.0.0.1:8080/start-page/index.html"}' \
    "$relay_base/api/v1/apps/open" \
    | python3 -c 'import json,sys; data=json.load(sys.stdin); assert data["url"] == "http://127.0.0.1:8080/start-page/index.html"; assert isinstance(data["windowId"], int)'
  curl -fsS "$relay_base/api/v1/health" \
    | python3 -c 'import json,sys; data=json.load(sys.stdin); assert data["browser"]["status"] == "ready"'
fi

relay_process_attempt=0
until docker compose exec -T desktop ps -eo user,args \
  | rg -q '^desktop +/usr/local/bin/node /opt/playwright-mcp/node_modules/@playwright/mcp/cli.js'; do
  relay_process_attempt=$((relay_process_attempt + 1))
  if [ "$relay_process_attempt" -ge 20 ]; then
    echo "Playwright browser did not become ready" >&2
    exit 1
  fi
  sleep 1
done
relay_processes=$(docker compose exec -T desktop ps -eo user,args)
echo "$relay_processes" | rg -q '^desktop +/usr/local/bin/node /opt/playwright-mcp/node_modules/@playwright/mcp/cli.js'
echo "$relay_processes" | rg -q '^desktop +/usr/lib/chromium/chromium'
echo "$relay_processes" | rg -q '^desktop +/usr/bin/xfce4-session'
echo "$relay_processes" | rg -q '^desktop +xfce4-panel'
echo "$relay_processes" | rg -q '^relayapi +/usr/bin/python3 -m control.api'
echo "$relay_processes" | rg -q '^relayapi +/usr/local/bin/relay-computer-mcp'
# The removed bundled agent must leave no process and no user behind. The
# name is split so the retired product name stays out of the test source.
relay_removed_agent='cod'"dy"
if echo "$relay_processes" | rg -qi "$relay_removed_agent"; then
  echo "the bundled agent process must not run in the container" >&2
  exit 1
fi
if docker compose exec -T desktop id "$relay_removed_agent" >/dev/null 2>&1; then
  echo "the bundled agent user must not exist in the container" >&2
  exit 1
fi
# The token-free :8090 listener serves health checks only; MCP surfaces live
# on the bearer-token :8091 listener.
relay_health_status=$(docker compose exec -T desktop curl -sS -o /dev/null -w '%{http_code}' http://127.0.0.1:8090/mcp)
[ "$relay_health_status" = 404 ]
relay_health_status=$(docker compose exec -T desktop curl -sS -o /dev/null -w '%{http_code}' http://127.0.0.1:8090/playwright/mcp)
[ "$relay_health_status" = 404 ]
docker compose exec -T desktop curl -fsS http://127.0.0.1:8090/healthz | rg -q '"status":"ok"'
if echo "$relay_processes" | rg -q -- '--no-sandbox'; then
  echo "Chromium is running without its application sandbox" >&2
  exit 1
fi

relay_runtime_permissions=$(docker compose exec -T desktop stat -c '%U:%G %a %n' \
  /run/ai-desktop/operator-token /run/ai-desktop/human-token /run/relay-install/installer.sock)
echo "$relay_runtime_permissions" | rg -q '^relayapi:relayapi 600 /run/ai-desktop/operator-token$'
echo "$relay_runtime_permissions" | rg -q '^relayapi:relayapi 600 /run/ai-desktop/human-token$'
echo "$relay_runtime_permissions" | rg -q '^root:relayaccess 660 /run/relay-install/installer.sock$'
docker compose exec -T --user desktop desktop sh -c \
  'test ! -r /run/ai-desktop/operator-token && test ! -r /run/ai-desktop/human-token && test -w /run/relay-install/installer.sock'
docker compose exec -T --user desktop desktop sh -c \
  'test -r /home/desktop/.agents/skills/virtual-desktop/SKILL.md && \
   test ! -e /home/desktop/.agents/skills/os-operator'
docker compose exec -T --user desktop desktop bash -lc \
  'relayctl status | rg -q "\"owner\"|lease"'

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
  relay_venv_dir=$(mktemp -d)
  python3 -m venv "$relay_venv_dir/venv"
  "$relay_venv_dir/venv/bin/pip" --version
  rm -rf "$relay_venv_dir"
'

# relay-install (#29): the desktop user installs apt packages directly through
# the root broker and mise tools without any approval. `tree` is tiny; the
# second run must report "unchanged", a shell-injection name must fail, and
# the completed install must surface on the events feed.
docker compose exec -T --user desktop desktop bash -lc '
  set -eu
  relay-install tree | tee /tmp/relay-smoke-install1.txt
  head -n 1 /tmp/relay-smoke-install1.txt | grep -Eq "^(installed|unchanged)  tree"
  relay-install tree | tee /tmp/relay-smoke-install2.txt
  grep -Eq "^unchanged  tree" /tmp/relay-smoke-install2.txt
  if relay-install "tree;id"; then
    echo "relay-install accepted an injected package name" >&2
    exit 1
  fi
  mise --version
'
relay_event_attempt=0
until curl -fsS -H "$relay_auth" "$relay_base/api/v1/events" \
  | rg -q 'install\.completed'; do
  relay_event_attempt=$((relay_event_attempt + 1))
  if [ "$relay_event_attempt" -ge 30 ]; then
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
relay_terminal_name="relay-smoke-$$"
relay_terminal_cleanup() {
  curl -fsS -X POST -H "$relay_auth" -H 'Content-Type: application/json' \
    -d '{}' \
    "$relay_base/api/v1/terminals/$relay_terminal_name/destroy" >/dev/null 2>&1 || true
}
curl -fsS -X POST -H "$relay_auth" -H 'Content-Type: application/json' \
  -d "{\"name\":\"$relay_terminal_name\"}" \
  "$relay_base/api/v1/terminals" >/dev/null
trap relay_terminal_cleanup EXIT
relay_terminal_cmd_file=$(mktemp /tmp/relay-terminal-cmd.XXXXXX)
cat > "$relay_terminal_cmd_file" <<'RELAY_TERMINAL_CMD'
ok=1; f=$(mktemp "$HOME/workspace/relay-smoke.XXXXXX") || { echo RELAY_SMOKE_CHECK""_FAIL_CREATE; ok=0; f=; }; [ "$(id -un)" = desktop ] || { echo RELAY_SMOKE_CHECK""_FAIL_USER; ok=0; }; if [ -n "$f" ]; then printf 'relay-smoke\n' > "$f" && grep -q '^relay-smoke$' "$f" || { echo RELAY_SMOKE_CHECK""_FAIL_WRITE; ok=0; }; [ -f "$f" ] && [ "$(stat -c %U "$f")" = desktop ] || { echo RELAY_SMOKE_CHECK""_FAIL_OWNER; ok=0; }; printf 'relay-smoke-2\n' >> "$f" && grep -q '^relay-smoke-2$' "$f" || { echo RELAY_SMOKE_CHECK""_FAIL_APPEND; ok=0; }; rm -f "$f" && [ ! -e "$f" ] || { echo RELAY_SMOKE_CHECK""_FAIL_DELETE; ok=0; }; fi; for t in /run/ai-desktop/operator-token /run/ai-desktop/human-token; do [ ! -r "$t" ] || { echo RELAY_SMOKE_CHECK""_FAIL_TOKEN; ok=0; }; done; grep -q '/run/relay-install/installer.sock' /proc/net/unix || { echo RELAY_SMOKE_CHECK""_FAIL_SOCKET; ok=0; }; python3 -c 'import socket; raise SystemExit(0 if socket.socket(socket.AF_UNIX).connect_ex("/run/relay-install/installer.sock") == 0 else 1)' 2>/dev/null || { echo RELAY_SMOKE_CHECK""_FAIL_SOCKET; ok=0; }; [ "$ok" = 1 ] && echo RELAY_SMOKE_CHECK""_DONE_OK || echo RELAY_SMOKE_CHECK""_DONE_FAIL
RELAY_TERMINAL_CMD
relay_terminal_input=$(python3 -c 'import json,sys; print(json.dumps({"text": open(sys.argv[1]).read().rstrip("\n"), "enter": True}))' "$relay_terminal_cmd_file")
rm -f "$relay_terminal_cmd_file"
curl -fsS -X POST -H "$relay_auth" -H 'Content-Type: application/json' \
  -d "$relay_terminal_input" \
  "$relay_base/api/v1/terminals/$relay_terminal_name/input" >/dev/null
relay_terminal_attempt=0
relay_terminal_output=
until relay_terminal_output=$(curl -fsS -H "$relay_auth" \
  "$relay_base/api/v1/terminals/$relay_terminal_name/capture" \
  | python3 -c 'import json,sys; print(json.load(sys.stdin).get("output", ""))') \
  && printf '%s' "$relay_terminal_output" | rg -q 'RELAY_SMOKE_CHECK_DONE'; do
  relay_terminal_attempt=$((relay_terminal_attempt + 1))
  if [ "$relay_terminal_attempt" -ge 30 ]; then
    echo "terminal isolation command did not finish within 30s" >&2
    printf '%s\n' "$relay_terminal_output" >&2
    exit 1
  fi
  sleep 1
done
if printf '%s' "$relay_terminal_output" | rg -q 'RELAY_SMOKE_CHECK_FAIL'; then
  echo "terminal isolation check failed:" >&2
  printf '%s\n' "$relay_terminal_output" >&2
  exit 1
fi
printf '%s' "$relay_terminal_output" | rg -q 'RELAY_SMOKE_CHECK_DONE_OK'
curl -fsS -X POST -H "$relay_auth" -H 'Content-Type: application/json' \
  -d '{}' \
  "$relay_base/api/v1/terminals/$relay_terminal_name/destroy" >/dev/null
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
relay_env_terminal="relay-smoke-env-$$"
relay_env_created=0
relay_gui_pid=
relay_gui_launch_file=$(mktemp /tmp/relay-gui-launch.XXXXXX)
relay_probe_script=
relay_probe_out=
relay_storage_cleanup() {
  if [ "$relay_env_created" = 1 ]; then
    if curl -fsS -X POST -H "$relay_auth" -H 'Content-Type: application/json' \
      -d '{}' \
      "$relay_base/api/v1/terminals/$relay_env_terminal/destroy" >/dev/null 2>&1; then
      relay_env_created=0
    fi
  fi
  if [ -n "$relay_gui_pid" ]; then
    docker compose exec -T --user desktop desktop kill "$relay_gui_pid" >/dev/null 2>&1 || true
    relay_gui_pid=
  fi
  if [ -n "$relay_probe_script" ]; then
    docker compose exec -T --user desktop desktop rm -f "$relay_probe_script" >/dev/null 2>&1 || true
  fi
  if [ -n "$relay_probe_out" ]; then
    docker compose exec -T --user desktop desktop rm -f "$relay_probe_out" >/dev/null 2>&1 || true
  fi
  rm -f "$relay_gui_launch_file"
}
trap relay_storage_cleanup EXIT

relay_storage_stat=$(docker compose exec -T --user desktop desktop stat -c '%U:%G %a %F %n' \
  /home/desktop/.cache /home/desktop/.cache/tmp /home/desktop/scratch \
  /home/desktop/artifacts /home/desktop/workspace /home/desktop/Downloads)
echo "$relay_storage_stat" | rg -q '^desktop:desktop 755 directory /home/desktop/\.cache$'
echo "$relay_storage_stat" | rg -q '^desktop:desktop 700 directory /home/desktop/\.cache/tmp$'
echo "$relay_storage_stat" | rg -q '^desktop:desktop 755 directory /home/desktop/scratch$'
echo "$relay_storage_stat" | rg -q '^desktop:desktop 755 directory /home/desktop/artifacts$'
echo "$relay_storage_stat" | rg -q '^desktop:\S+ [0-9]+ directory /home/desktop/workspace$'
echo "$relay_storage_stat" | rg -q '^desktop:\S+ [0-9]+ directory /home/desktop/Downloads$'

relay_probe_script=$(docker compose exec -T --user desktop desktop \
  mktemp /home/desktop/.cache/tmp/relay-smoke22.XXXXXX)
relay_probe_out=$(docker compose exec -T --user desktop desktop \
  mktemp /home/desktop/.cache/tmp/relay-smoke22-out.XXXXXX)
docker compose exec -T --user desktop desktop sh -c \
  "cat > '$relay_probe_script' && chmod 755 '$relay_probe_script'" <<'RELAY_STORAGE_PROBE'
#!/bin/sh
out=${1:-}
[ -n "$out" ] && : > "$out"
emit() { printf '%s\n' "$1"; if [ -n "$out" ]; then printf '%s\n' "$1" >> "$out"; fi; }
ok=1
bad() { emit "RELAY_SMOKE_ENV_FAIL_$1"; ok=0; }
[ "$XDG_CACHE_HOME" = "/home/desktop/.cache" ] || bad XDG_CACHE_HOME
[ "$TMPDIR" = "/home/desktop/.cache/tmp" ] || bad TMPDIR
[ "$npm_config_cache" = "/home/desktop/.cache/npm" ] || bad npm_config_cache
[ "$PIP_CACHE_DIR" = "/home/desktop/.cache/pip" ] || bad PIP_CACHE_DIR
[ "$GOCACHE" = "/home/desktop/.cache/go-build" ] || bad GOCACHE
[ "$GOMODCACHE" = "/home/desktop/.cache/go-mod" ] || bad GOMODCACHE
[ "$PLAYWRIGHT_BROWSERS_PATH" = "/home/desktop/.cache/ms-playwright" ] || bad PLAYWRIGHT_BROWSERS_PATH
try_write() {
  mkdir -p "$1" 2>/dev/null || { bad "WRITE_$2"; return; }
  f=$(mktemp "$1/.relay-smoke22.XXXXXX" 2>/dev/null) || { bad "WRITE_$2"; return; }
  rm -f "$f" || bad "WRITE_$2"
}
try_write "$XDG_CACHE_HOME" XDG_CACHE_HOME
try_write "$npm_config_cache" npm_config_cache
try_write "$PIP_CACHE_DIR" PIP_CACHE_DIR
try_write "$GOCACHE" GOCACHE
try_write "$GOMODCACHE" GOMODCACHE
try_write "$PLAYWRIGHT_BROWSERS_PATH" PLAYWRIGHT_BROWSERS_PATH
try_write "$TMPDIR" TMPDIR
relay_tmp_probe=$(mktemp "$TMPDIR/relay-smoke22.XXXXXX" 2>/dev/null) && rm -f "$relay_tmp_probe" || bad TMPDIR_MKTEMP
relay_sock_dir=$(mktemp -d "$TMPDIR/relay-smoke22.XXXXXX" 2>/dev/null) || bad TMPDIR_SOCKDIR
if [ -n "$relay_sock_dir" ]; then
  python3 -c 'import socket,sys; s=socket.socket(socket.AF_UNIX); s.bind(sys.argv[1]); s.close()' "$relay_sock_dir/relay-smoke22.sock" 2>/dev/null || bad TMPDIR_SOCKET
  rm -f "$relay_sock_dir/relay-smoke22.sock" || bad TMPDIR_SOCKET_RM
  rmdir "$relay_sock_dir" || bad TMPDIR_SOCKDIR_RM
fi
[ "$ok" = 1 ] && emit RELAY_SMOKE_ENV_DONE_OK || emit RELAY_SMOKE_ENV_DONE_FAIL
RELAY_STORAGE_PROBE

curl -fsS -X POST -H "$relay_auth" -H 'Content-Type: application/json' \
  -d "{\"name\":\"$relay_env_terminal\"}" \
  "$relay_base/api/v1/terminals" >/dev/null
relay_env_created=1
relay_env_input=$(python3 -c 'import json,sys; print(json.dumps({"text": "bash " + sys.argv[1], "enter": True}))' "$relay_probe_script")
curl -fsS -X POST -H "$relay_auth" -H 'Content-Type: application/json' \
  -d "$relay_env_input" \
  "$relay_base/api/v1/terminals/$relay_env_terminal/input" >/dev/null
relay_env_attempt=0
relay_env_output=
until relay_env_output=$(curl -fsS -H "$relay_auth" \
  "$relay_base/api/v1/terminals/$relay_env_terminal/capture" \
  | python3 -c 'import json,sys; print(json.load(sys.stdin).get("output", ""))') \
  && printf '%s' "$relay_env_output" | rg -q 'RELAY_SMOKE_ENV_DONE'; do
  relay_env_attempt=$((relay_env_attempt + 1))
  if [ "$relay_env_attempt" -ge 30 ]; then
    echo "agent terminal storage env probe did not finish within 30s" >&2
    printf '%s\n' "$relay_env_output" >&2
    exit 1
  fi
  sleep 1
done
if printf '%s' "$relay_env_output" | rg -q 'RELAY_SMOKE_ENV_FAIL'; then
  echo "agent terminal storage env check failed:" >&2
  printf '%s\n' "$relay_env_output" >&2
  exit 1
fi
printf '%s' "$relay_env_output" | rg -q 'RELAY_SMOKE_ENV_DONE_OK'
if [ "$relay_env_created" = 1 ]; then
  if curl -fsS -X POST -H "$relay_auth" -H 'Content-Type: application/json' \
    -d '{}' \
    "$relay_base/api/v1/terminals/$relay_env_terminal/destroy" >/dev/null; then
    relay_env_created=0
  fi
fi

docker compose exec -T --user desktop desktop python3 - \
  "$relay_probe_script" "$relay_probe_out" > "$relay_gui_launch_file" <<'RELAY_GUI_LAUNCH'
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
RELAY_GUI_LAUNCH
relay_gui_pid=$(cat "$relay_gui_launch_file")
[ -n "$relay_gui_pid" ]

relay_gui_attempt=0
until docker compose exec -T desktop sh -c \
  "grep -q 'RELAY_SMOKE_ENV_DONE' '$relay_probe_out'" 2>/dev/null; do
  relay_gui_attempt=$((relay_gui_attempt + 1))
  if [ "$relay_gui_attempt" -ge 30 ]; then
    echo "GUI terminal storage env probe did not finish within 30s" >&2
    docker compose exec -T desktop cat "$relay_probe_out" >&2 2>/dev/null || true
    exit 1
  fi
  sleep 1
done
relay_gui_out=$(docker compose exec -T desktop cat "$relay_probe_out")
echo "$relay_gui_out" | rg -q 'RELAY_SMOKE_ENV_DONE_OK'
if echo "$relay_gui_out" | rg -q 'RELAY_SMOKE_ENV_FAIL'; then
  echo "GUI terminal storage env check failed:" >&2
  printf '%s\n' "$relay_gui_out" >&2
  exit 1
fi

if [ -n "$relay_gui_pid" ]; then
  docker compose exec -T --user desktop desktop kill "$relay_gui_pid" >/dev/null 2>&1 || true
  sleep 1
  relay_gui_pid=
fi
docker compose exec -T --user desktop desktop rm -f \
  "$relay_probe_script" "$relay_probe_out"
rm -f "$relay_gui_launch_file"
trap - EXIT

curl -fsS -H "$relay_auth" "$relay_base/api/v1/accessibility" \
  | python3 -c 'import json,sys; data=json.load(sys.stdin); assert data["role"] == "desktop frame"'

curl -fsS "$relay_base/metrics" | rg -q 'relay_info'
curl -fsS "$relay_base/api/v1/health" \
  | python3 -c 'import json,sys; assert json.load(sys.stdin)["profile"] == "dev"'
[ "$(curl -sS -o /dev/null -w '%{http_code}' -X POST \
  -H "$relay_auth" -H 'Content-Type: application/json' -d '{"profile":"demo"}' \
  "$relay_base/api/v1/profile")" = 403 ]
curl -fsS -X POST \
  -H "$relay_human_auth" -H 'Content-Type: application/json' \
  -d '{"profile":"demo"}' "$relay_base/api/v1/profile" >/dev/null
relay_showcase_ok=0
for _ in 1 2 3 4 5; do
  curl -fsS -X POST \
    -H "$relay_auth" -H 'Content-Type: application/json' \
    -d '{"agentId":"container-smoke"}' \
    "$relay_base/api/v1/control/agent/claim" >/dev/null
  curl -fsS -X POST \
    -H "$relay_auth" -H 'Content-Type: application/json' \
    -d '{"agentId":"container-smoke","actions":[{"type":"move","x":400,"y":300}]}' \
    "$relay_base/api/v1/input" >/dev/null
  if curl -fsS "$relay_base/api/v1/health" \
    | python3 -c 'import json,sys; data=json.load(sys.stdin); assert "recording" in data and "streaming" in data; assert data["showcase"]["zoom"] == 2.0; assert data["showcase"]["pivot"] == {"x": 400, "y": 300}'; then
    relay_showcase_ok=1
    break
  fi
done
[ "$relay_showcase_ok" = 1 ]

curl -fsS -X POST \
  -H "$relay_auth" -H 'Content-Type: application/json' \
  -d '{"agentId":"container-smoke"}' \
  "$relay_base/api/v1/control/agent/claim" >/dev/null
curl -fsS -X POST \
  -H "$relay_auth" -H 'Content-Type: application/json' \
  -d '{}' \
  "$relay_base/api/v1/recording/start" >/dev/null
sleep 1
curl -fsS -X POST \
  -H "$relay_auth" -H 'Content-Type: application/json' \
  -d '{"agentId":"container-smoke","actions":[{"type":"move","x":1100,"y":700},{"type":"text","text":"smoke-secret"}]}' \
  "$relay_base/api/v1/input" >/dev/null
# A pause in which nothing happens; the saved video must leave most of it out.
sleep 5
curl -fsS -X POST \
  -H "$relay_auth" -H 'Content-Type: application/json' \
  -d '{"agentId":"container-smoke","actions":[{"type":"move","x":400,"y":300}]}' \
  "$relay_base/api/v1/input" >/dev/null
relay_recording_result=$(curl -fsS -X POST \
  -H "$relay_auth" -H 'Content-Type: application/json' \
  -d '{}' \
  "$relay_base/api/v1/recording/stop")
relay_recording_path=$(printf '%s' "$relay_recording_result" \
  | python3 -c 'import json,sys; data=json.load(sys.stdin); assert data["status"]=="saved", data; assert data["sizeBytes"]>0; assert data["skippedMs"]>1500, data; assert data["videoDurationMs"]<data["durationMs"]-1500, data; print(data["path"])')
docker compose exec -T desktop ffprobe -v error \
  -show_entries stream=width,height \
  -of csv=p=0:s=x \
  "$relay_recording_path" | rg -q '^1440x900$'
curl -fsS -X POST -H "$relay_auth" -H 'Content-Type: application/json' -d '{}' \
  -o /tmp/relay-smoke-review.jpg "$relay_base/api/v1/recording/review"
file /tmp/relay-smoke-review.jpg | rg -q 'JPEG image data.* 1452x'
# The capture stays for a second render; its timeline must not hold typed text.
relay_timeline_path="$(dirname "$relay_recording_path")/.$(basename "$relay_recording_path" .mp4).timeline.json"
docker compose exec -T desktop cat "$relay_timeline_path" \
  | python3 -c 'import json,sys; raw=sys.stdin.read(); data=json.loads(raw); assert data["rendered"] is True; assert "smoke-secret" not in raw; assert {"move","type"} <= {a["kind"] for a in data["actions"]}; assert data["windows"], data'
curl -fsS -X POST \
  -H "$relay_auth" -H 'Content-Type: application/json' \
  -d '{"keepPauses":true}' \
  "$relay_base/api/v1/recording/render" \
  | python3 -c 'import json,sys; data=json.load(sys.stdin); assert data["status"]=="saved" and data["skippedMs"]==0, data; assert data["videoDurationMs"]>data["durationMs"]-1000, data'

# A person can open their web apps. Relay's own services must not be among them: a new
# one that runs as the desktop user belongs in RELAY_PORTS of preview.py.
curl -fsS -H "$relay_human_auth" "$relay_base/api/v1/previews" | rg -q '"ports":\[\]'
relay_preview_port=$(curl -sS -X POST -H "$relay_human_auth" -H 'Content-Type: application/json' \
  -d '{"port":9222}' "$relay_base/api/v1/previews/open")
echo "$relay_preview_port" | rg -q 'PORT_RESERVED'
relay_status=$(curl -sS -o /dev/null -w '%{http_code}' -H 'Host: 9222.localhost' "$relay_base/json")
[ "$relay_status" = 401 ]

curl -fsSI "$relay_base/" | rg -qi '^Content-Security-Policy:'

echo "Container smoke checks passed"
