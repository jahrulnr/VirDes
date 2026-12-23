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

relay_token=$(docker compose exec -T desktop sh -c 'cat /run/ai-desktop/operator-token')
relay_human_token=$(docker compose exec -T desktop sh -c 'cat /run/ai-desktop/human-token')
relay_auth="Authorization: Bearer $relay_token"
relay_human_auth="X-Human-Control-Token: $relay_human_token"

relay_approval_status=$(curl -sS -o /tmp/relay-smoke-human-auth.json -w '%{http_code}' \
  -X POST -H "$relay_auth" -H 'Content-Type: application/json' \
  -d '{"plan":{"kind":"apt","packages":["jq"]}}' \
  "$relay_base/api/v1/approvals")
[ "$relay_approval_status" = 403 ]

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

relay_status=$(curl -sS -o /tmp/relay-smoke-conflict.json -w '%{http_code}' \
  -X POST -H "$relay_auth" -H 'Content-Type: application/json' \
  -d '{"agentId":"container-smoke","actions":[{"type":"click"}]}' \
  "$relay_base/api/v1/input")
[ "$relay_status" = 409 ]

curl -fsS -X POST \
  -H "$relay_human_auth" -H 'Content-Type: application/json' \
  -d '{"sessionId":"container-smoke-browser"}' \
  "$relay_base/api/v1/control/human/release" >/dev/null

curl -fsS -H "$relay_auth" "$relay_base/api/v1/screenshot" -o /tmp/relay-smoke.png
file /tmp/relay-smoke.png | rg -q 'PNG image data, 1440 x 900'

relay_playwright_attempt=0
until relay_playwright_init=$(docker compose exec -T desktop curl -isS -X POST \
  -H 'Content-Type: application/json' \
  -H 'Accept: application/json, text/event-stream' \
  --data '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-03-26","capabilities":{},"clientInfo":{"name":"relay-smoke","version":"1"}}}' \
  http://localhost:8931/mcp) && echo "$relay_playwright_init" | rg -q 'serverInfo'; do
  relay_playwright_attempt=$((relay_playwright_attempt + 1))
  if [ "$relay_playwright_attempt" -ge 30 ]; then
    echo "Playwright MCP did not become ready" >&2
    exit 1
  fi
  sleep 1
done

relay_playwright_session=$(echo "$relay_playwright_init" | sed -n 's/^mcp-session-id: //Ip' | tr -d '\r')
[ -n "$relay_playwright_session" ]
relay_playwright_initial=$(docker compose exec -T desktop curl -fsS -X POST \
  -H 'Content-Type: application/json' \
  -H 'Accept: application/json, text/event-stream' \
  -H "MCP-Session-ID: $relay_playwright_session" \
  --data '{"jsonrpc":"2.0","id":2,"method":"tools/call","params":{"name":"browser_snapshot","arguments":{}}}' \
  http://localhost:8931/mcp)
echo "$relay_playwright_initial" | rg -q 'Page URL: http://127.0.0.1:8080/start-page/index.html'
echo "$relay_playwright_initial" | rg -q 'Ready for the next task\.'
relay_playwright_navigation=$(docker compose exec -T desktop curl -fsS -X POST \
  -H 'Content-Type: application/json' \
  -H 'Accept: application/json, text/event-stream' \
  -H "MCP-Session-ID: $relay_playwright_session" \
  --data '{"jsonrpc":"2.0","id":3,"method":"tools/call","params":{"name":"browser_navigate","arguments":{"url":"http://127.0.0.1:8080/"}}}' \
  http://localhost:8931/mcp)
echo "$relay_playwright_navigation" | rg -q 'Page URL: http://127.0.0.1:8080/'

# apps/open runs after the Playwright checks: both browsers share one
# Chromium profile, so whichever launches first owns it. Playwright going
# first lets the desktop open delegate into the same window.
curl -fsS -X POST \
  -H "$relay_auth" -H 'Content-Type: application/json' \
  -d '{"url":"http://127.0.0.1:8080/start-page/index.html"}' \
  "$relay_base/api/v1/apps/open" \
  | python3 -c 'import json,sys; data=json.load(sys.stdin); assert data["url"] == "http://127.0.0.1:8080/start-page/index.html"; assert isinstance(data["windowId"], int)'
curl -fsS "$relay_base/api/v1/health" \
  | python3 -c 'import json,sys; data=json.load(sys.stdin); assert data["browser"]["status"] == "ready"'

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
echo "$relay_processes" | rg -q '^coddy +/usr/local/bin/coddy http '
if echo "$relay_processes" | rg -q -- '--no-sandbox'; then
  echo "Chromium is running without its application sandbox" >&2
  exit 1
fi

relay_runtime_permissions=$(docker compose exec -T desktop stat -c '%U:%G %a %n' \
  /run/ai-desktop/operator-token /run/ai-desktop/human-token /run/ai-desktop/installer.sock)
echo "$relay_runtime_permissions" | rg -q '^relayapi:relayapi 600 /run/ai-desktop/operator-token$'
echo "$relay_runtime_permissions" | rg -q '^relayapi:relayapi 600 /run/ai-desktop/human-token$'
echo "$relay_runtime_permissions" | rg -q '^root:relayapi 660 /run/ai-desktop/installer.sock$'
docker compose exec -T --user desktop desktop sh -c \
  'test ! -r /run/ai-desktop/operator-token && test ! -r /run/ai-desktop/human-token && test ! -w /run/ai-desktop/installer.sock'
docker compose exec -T --user desktop desktop sh -c \
  'test -r /home/desktop/.agents/skills/os-operator/SKILL.md && \
   test -x /home/desktop/.agents/skills/os-operator/scripts/relayctl.py'

# Desktop toolchain (#3): the shipped image must give the desktop user a
# working build basics set — compilers, git/ssh, Node 22 with npm/npx
# reused from the Playwright build stage (never Debian's nodejs), Python
# venv+pip, and the small utilities — without runtime package approvals.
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

# Terminal isolation (bug #2): sessions must run as the desktop user, so
# they cannot read operator tokens or reach the installer socket, while
# workspace file ownership stays desktop. The session name carries this
# script's PID and the cleanup trap is only installed after a successful
# create, so a failed create can never destroy a pre-existing session; the
# workspace probe uses mktemp so it can never delete a pre-existing file.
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
ok=1; f=$(mktemp "$HOME/workspace/relay-smoke.XXXXXX") || { echo RELAY_SMOKE_CHECK""_FAIL_CREATE; ok=0; f=; }; [ "$(id -un)" = desktop ] || { echo RELAY_SMOKE_CHECK""_FAIL_USER; ok=0; }; if [ -n "$f" ]; then printf 'relay-smoke\n' > "$f" && grep -q '^relay-smoke$' "$f" || { echo RELAY_SMOKE_CHECK""_FAIL_WRITE; ok=0; }; [ -f "$f" ] && [ "$(stat -c %U "$f")" = desktop ] || { echo RELAY_SMOKE_CHECK""_FAIL_OWNER; ok=0; }; printf 'relay-smoke-2\n' >> "$f" && grep -q '^relay-smoke-2$' "$f" || { echo RELAY_SMOKE_CHECK""_FAIL_APPEND; ok=0; }; rm -f "$f" && [ ! -e "$f" ] || { echo RELAY_SMOKE_CHECK""_FAIL_DELETE; ok=0; }; fi; for t in /run/ai-desktop/operator-token /run/ai-desktop/human-token; do [ ! -r "$t" ] || { echo RELAY_SMOKE_CHECK""_FAIL_TOKEN; ok=0; }; done; grep -q '/run/ai-desktop/installer.sock' /proc/net/unix || { echo RELAY_SMOKE_CHECK""_FAIL_SOCKET; ok=0; }; python3 -c 'import socket,errno; raise SystemExit(0 if socket.socket(socket.AF_UNIX).connect_ex("/run/ai-desktop/installer.sock") in (errno.EACCES, errno.EPERM) else 1)' 2>/dev/null || { echo RELAY_SMOKE_CHECK""_FAIL_SOCKET; ok=0; }; [ "$ok" = 1 ] && echo RELAY_SMOKE_CHECK""_DONE_OK || echo RELAY_SMOKE_CHECK""_DONE_FAIL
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
  -d '{"agentId":"container-smoke","actions":[{"type":"move","x":1100,"y":700}]}' \
  "$relay_base/api/v1/input" >/dev/null
sleep 1
relay_recording_result=$(curl -fsS -X POST \
  -H "$relay_auth" -H 'Content-Type: application/json' \
  -d '{}' \
  "$relay_base/api/v1/recording/stop")
relay_recording_path=$(printf '%s' "$relay_recording_result" \
  | python3 -c 'import json,sys; data=json.load(sys.stdin); assert data["status"]=="saved"; assert data["sizeBytes"]>0; print(data["path"])')
docker compose exec -T desktop ffprobe -v error \
  -show_entries stream=width,height \
  -of csv=p=0:s=x \
  "$relay_recording_path" | rg -q '^1440x900$'
relay_recording_directory=$(dirname "$relay_recording_path")
relay_recording_stem=$(basename "$relay_recording_path" .mp4)
relay_raw_path="$relay_recording_directory/.$relay_recording_stem.source.mp4"
if docker compose exec -T desktop test -e "$relay_raw_path"; then
  echo "raw framebuffer capture was published after showcase rendering" >&2
  exit 1
fi

curl -fsSI "$relay_base/" | rg -qi '^Content-Security-Policy:'

echo "Container smoke checks passed"
