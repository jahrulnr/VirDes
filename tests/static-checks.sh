#!/bin/sh
set -eu

python3 -m unittest discover -s tests -v
python3 -m compileall -q desktop
if command -v docker >/dev/null 2>&1; then
  docker compose config -q
  docker compose -f compose.yaml -f compose.persist.yaml config -q
  docker compose config --format json | python3 -c '
import json
import sys

config = json.load(sys.stdin)
assert set(config["services"]) == {"desktop"}, "community build must use one container"
environment = config["services"]["desktop"]["environment"]
assert len(environment["VNC_PASSWORD"]) >= 8, "default VNC_PASSWORD must be at least 8 characters"
assert len(environment["CONTROL_TOKEN"]) >= 12, "default CONTROL_TOKEN must be at least 12 characters"
assert len(environment["CODDY_HTTP_TOKEN"]) >= 16
desktop = config["services"]["desktop"]
assert not desktop.get("volumes"), "default compose must not mount volumes"
assert not config.get("volumes"), "default compose must not declare volumes"
'
  docker compose -f compose.yaml -f compose.persist.yaml config --format json | python3 -c '
import json
import sys

config = json.load(sys.stdin)
mounts = config["services"]["desktop"].get("volumes") or []
pairs = sorted((m.get("source"), m.get("target")) for m in mounts)
assert pairs == [
    ("coddy-state", "/var/lib/coddy"),
    ("desktop-home", "/home/desktop"),
    ("desktop-state", "/var/lib/relay"),
], pairs
assert set(config.get("volumes") or {}) == {"desktop-home", "desktop-state", "coddy-state"}
'
  relay_project_dir=$(mktemp -d)
  relay_empty_env="$relay_project_dir/empty.env"
  : > "$relay_empty_env"
  RELAY_PROJECT_PATH="$relay_project_dir" RELAY_DESKTOP_UID=1000 RELAY_DESKTOP_GID=1000 \
    docker compose --env-file "$relay_empty_env" -f compose.yaml -f compose.project.yaml config --format json | python3 -c '
import json
import sys

config = json.load(sys.stdin)
mounts = config["services"]["desktop"].get("volumes") or []
assert len(mounts) == 1, mounts
mount = mounts[0]
assert mount["type"] == "bind", mount
assert mount["source"] == sys.argv[1], mount
assert mount["target"] == "/home/desktop/workspace/host-project", mount
assert mount["bind"].get("create_host_path") is not True, mount
env = config["services"]["desktop"]["environment"]
assert env["RELAY_PROJECT_MOUNT"] == "true"
assert env["RELAY_DESKTOP_UID"] == "1000"
assert env["RELAY_DESKTOP_GID"] == "1000"
' "$relay_project_dir"
  RELAY_PROJECT_PATH="$relay_project_dir" \
    docker compose --env-file "$relay_empty_env" -f compose.yaml -f compose.persist.yaml -f compose.project.yaml config --format json | python3 -c '
import json
import os
import sys

config = json.load(sys.stdin)
mounts = config["services"]["desktop"].get("volumes") or []
pairs = sorted((m.get("type"), m.get("source"), m.get("target")) for m in mounts)
assert pairs == [
    ("bind", sys.argv[1], "/home/desktop/workspace/host-project"),
    ("volume", "coddy-state", "/var/lib/coddy"),
    ("volume", "desktop-home", "/home/desktop"),
    ("volume", "desktop-state", "/var/lib/relay"),
], pairs
assert set(config.get("volumes") or {}) == {"desktop-home", "desktop-state", "coddy-state"}
' "$relay_project_dir"
  RELAY_PROJECT_PATH="$relay_project_dir" RELAY_DESKTOP_UID=12345 RELAY_DESKTOP_GID=12346 \
    docker compose --env-file "$relay_empty_env" -f compose.yaml -f compose.project.yaml config --format json | python3 -c '
import json
import sys

env = json.load(sys.stdin)["services"]["desktop"]["environment"]
assert env["RELAY_DESKTOP_UID"] == "12345"
assert env["RELAY_DESKTOP_GID"] == "12346"
'
  if env -u RELAY_PROJECT_PATH docker compose --env-file "$relay_empty_env" -f compose.yaml -f compose.project.yaml config -q >/dev/null 2>&1; then
    echo "compose.project.yaml must require RELAY_PROJECT_PATH" >&2
    exit 1
  fi
  rm -rf "$relay_project_dir"
else
  python3 -c '
import pathlib
import re
text = pathlib.Path("compose.yaml").read_text()
assert "127.0.0.1:3000:8080" in text
assert re.search(r"VNC_PASSWORD:.*testtest", text)
assert re.search(r"CONTROL_TOKEN:.*test-control-token", text)
assert "CODDY_HTTP_TOKEN" in text
print("compose.yaml fixtures checked without docker")
'
fi
if rg -n '^VOLUME' Dockerfile; then
  echo "image must not declare VOLUME; the writable layer is the default store" >&2
  exit 1
fi
if rg -n '^\s*(#\s*)?volumes:' compose.yaml; then
  echo "compose.yaml must not declare volumes; persistence is opt-in via compose.persist.yaml" >&2
  exit 1
fi
rg -q 'desktop-home:/home/desktop' compose.persist.yaml
rg -q 'desktop-state:/var/lib/relay' compose.persist.yaml
rg -q 'coddy-state:/var/lib/coddy' compose.persist.yaml
rg -q '^volumes:' compose.persist.yaml
rg -q '^  desktop-home:' compose.persist.yaml
rg -q '^  desktop-state:' compose.persist.yaml
rg -q '^  coddy-state:' compose.persist.yaml
rg -q 'host-project' compose.project.yaml
rg -q 'create_host_path: false' compose.project.yaml
rg -q 'RELAY_PROJECT_MOUNT' compose.project.yaml
rg -q 'RELAY_DESKTOP_UID' compose.project.yaml
rg -q 'RELAY_DESKTOP_GID' compose.project.yaml
rg -q 'RELAY_PROJECT_PATH:?' compose.project.yaml
rg -q 'project-setup.sh' desktop/scripts/entrypoint.sh
rg -q 'home-ownership.sh' desktop/scripts/entrypoint.sh
rg -q 'RELAY_PROJECT_MOUNT' desktop/scripts/project-setup.sh
rg -q 'mountpoint -q' desktop/scripts/project-setup.sh
rg -q 'runuser -u desktop' desktop/scripts/project-setup.sh
rg -q 'invalid desktop UID or GID' desktop/scripts/project-setup.sh
rg -q 'conflicts with an existing account or group' desktop/scripts/project-setup.sh
rg -q 'project mount is missing or not writable by the desktop user' desktop/scripts/project-setup.sh
rg -q '4294967294' desktop/scripts/project-setup.sh
rg -q 'mountpoint -q /home/desktop/workspace/host-project' desktop/scripts/home-ownership.sh
rg -q 'path /home/desktop/workspace/host-project -prune' desktop/scripts/home-ownership.sh
rg -q 'chown -h desktop:desktop' desktop/scripts/home-ownership.sh
if rg -n 'chown -R desktop:desktop /home/desktop' desktop/scripts/entrypoint.sh desktop/scripts/home-ownership.sh; then
  echo "recursive home chown must not traverse the project mount" >&2
  exit 1
fi
VNC_PASSWORD=test CONTROL_TOKEN=test-control-token CODDY_HTTP_TOKEN=test-coddy-http-token-change-me \
  desktop/scripts/validate-config.sh >/dev/null 2>&1 && {
    echo "short VNC_PASSWORD unexpectedly passed validation" >&2
    exit 1
  }
VNC_PASSWORD=testtest CONTROL_TOKEN=test CODDY_HTTP_TOKEN=test-coddy-http-token-change-me \
  desktop/scripts/validate-config.sh >/dev/null 2>&1 && {
    echo "short CONTROL_TOKEN unexpectedly passed validation" >&2
    exit 1
  }
VNC_PASSWORD=testtest CONTROL_TOKEN=test-control-token CODDY_HTTP_TOKEN=test-coddy-http-token-change-me \
  desktop/scripts/validate-config.sh

for relay_script in desktop/scripts/*.sh tests/*.sh; do
  sh -n "$relay_script"
done

if rg -n -- '--privileged|pid: host|network_mode: host|/var/run/docker.sock|cap_add:' compose.yaml; then
  echo "unsafe container privilege or host integration found" >&2
  exit 1
fi

rg -q '127.0.0.1:3000:8080' compose.yaml
rg -q '127.0.0.1:8091:8091' compose.yaml
rg -q 'RELAY_MCP_EXTERNAL_LISTEN: "0.0.0.0:8091"' compose.yaml
rg -q 'MCP_AUTH_TOKEN' compose.yaml .env.example
rg -q 'NewExternalHTTPHandler' computer-mcp/internal/mcpserver/server.go
rg -q 'RELAY_MCP_EXTERNAL_LISTEN requires RELAY_MCP_TOKEN' computer-mcp/cmd/server/main.go
rg -q 'RELAY_MCP_EXTERNAL_LISTEN requires RELAY_MCP_TOKEN' desktop/scripts/validate-config.sh
rg -q 'Content-Security-Policy' desktop/config/nginx.conf
rg -q 'X-Content-Type-Options' desktop/config/nginx.conf
rg -Uq 'location ~ \\.mjs\$ \{[^}]*default_type application/javascript;' desktop/config/nginx.conf
rg -q '^user=relayapi$' desktop/config/supervisord.conf
rg -q '^COPY desktop/home/ /opt/relay/home-template/$' Dockerfile
rg -q '/opt/relay/home-template' desktop/scripts/entrypoint.sh
rg -q 'class="control-pill take-control"' web/index.html
rg -q 'class="observer-shield"' web/index.html
rg -qF 'Control+Enter Meta+Enter' web/index.html
rg -q '/home/desktop/workspace' desktop/scripts/entrypoint.sh Dockerfile
rg -q 'relay-tmux' desktop/scripts/entrypoint.sh
rg -q '/home/desktop/\.cache/tmp' desktop/scripts/entrypoint.sh
rg -q '/home/desktop/scratch' desktop/scripts/entrypoint.sh
rg -q '/home/desktop/artifacts' desktop/scripts/entrypoint.sh
rg -qF 'XDG_CACHE_HOME=/home/desktop/.cache' desktop/scripts/desktop-storage-env.sh
rg -qF 'TMPDIR=/home/desktop/.cache/tmp' desktop/scripts/desktop-storage-env.sh
rg -qF 'npm_config_cache=/home/desktop/.cache/npm' desktop/scripts/desktop-storage-env.sh
rg -qF 'PIP_CACHE_DIR=/home/desktop/.cache/pip' desktop/scripts/desktop-storage-env.sh
rg -qF 'GOCACHE=/home/desktop/.cache/go-build' desktop/scripts/desktop-storage-env.sh
rg -qF 'GOMODCACHE=/home/desktop/.cache/go-mod' desktop/scripts/desktop-storage-env.sh
rg -qF 'PLAYWRIGHT_BROWSERS_PATH=/home/desktop/.cache/ms-playwright' desktop/scripts/desktop-storage-env.sh
rg -q 'desktop-storage-env.sh' desktop/scripts/start-desktop.sh
rg -q 'desktop-storage-env.sh' desktop/scripts/start-a11y-adapter.sh
rg -q 'desktop-storage-env.sh' desktop/scripts/start-playwright.sh
rg -q 'install -d -m 0700 -o desktop -g desktop /home/desktop/\.cache/tmp' desktop/scripts/entrypoint.sh
rg -q 'start-a11y-adapter.sh' desktop/config/supervisord.conf
if rg -n 'XDG_CACHE_HOME|TMPDIR|npm_config_cache|PIP_CACHE_DIR|GOCACHE|GOMODCACHE|PLAYWRIGHT_BROWSERS_PATH' \
  Dockerfile compose.yaml desktop/config/supervisord.conf; then
  echo "desktop storage env must stay out of global service configuration" >&2
  exit 1
fi
for pkg in build-essential git jq mousepad openssh-client python3-pip python3-venv ripgrep unzip; do
  rg -q "^        ${pkg}( |$)" Dockerfile
done
rg -q 'COPY --from=playwright-mcp-build /usr/local/lib/node_modules/npm /usr/local/lib/node_modules/npm' Dockerfile
rg -q 'npm-cli.js' Dockerfile
rg -q 'npx-cli.js' Dockerfile
if rg -n 'nodejs' Dockerfile; then
  echo "Debian nodejs must not be installed; Node comes from the Playwright stage" >&2
  exit 1
fi
rg -q 'Downloads/recordings' desktop/scripts/entrypoint.sh
rg -q 'chown desktop:relayaccess /home/desktop/Downloads/recordings' desktop/scripts/entrypoint.sh
rg -q 'chmod 2770 /home/desktop/Downloads/recordings' desktop/scripts/entrypoint.sh
rg -q 'chgrp relayaccess /home/desktop/Downloads' desktop/scripts/entrypoint.sh
rg -q '0751' desktop/scripts/entrypoint.sh
rg -q '^directory=/home/desktop/workspace$' desktop/config/supervisord.conf
rg -q -- '-dpi 80' desktop/config/supervisord.conf desktop/scripts/run-native.sh
if rg -n -- '-dpi 96' desktop/config/supervisord.conf desktop/scripts/run-native.sh; then
  echo "Xvfb logical DPI must use the compact 80 DPI profile" >&2
  exit 1
fi
rg -q 'aria-controls="control-drawer"' web/index.html
rg -q 'aria-controls="agent-drawer"' web/index.html
rg -q 'data-agent-open' web/index.html web/app.js web/styles.css
rg -q 'X-Human-Control-Token' desktop/control/agent_gateway.py
rg -q 'plugin/skills/ ' Dockerfile
rg -q 'REVIEW' computer-mcp/internal/mcpserver/server.go
rg -q '2ba0ec9cc531e31954c2565b2984d92d4bc890d3' compose.yaml Dockerfile
rg -q '^\[program:computer-mcp\]$' desktop/config/supervisord.conf
rg -q '^\[program:coddy\]$' desktop/config/supervisord.conf
rg -q '^\[program:playwright-mcp\]$' desktop/config/supervisord.conf
rg -q 'PLAYWRIGHT_MCP_VERSION' Dockerfile compose.yaml
rg -q 'name: playwright' agent/config.yaml
rg -qF 'url: "http://127.0.0.1:8090/playwright/mcp"' agent/config.yaml
rg -q '127.0.0.1' desktop/scripts/start-playwright.sh
rg -q 'cdpEndpoint.*127.0.0.1:9222' desktop/config/playwright.json
rg -Uq 'initPage[\s\S]*playwright-init.ts' desktop/config/playwright.json
if rg -n 'userDataDir|launchOptions|executablePath|contextOptions' desktop/config/playwright.json; then
  echo "playwright.json must attach to the shared Chromium over CDP, not launch its own browser" >&2
  exit 1
fi
rg -q 'COPY desktop/config/chromium-relay /etc/chromium.d/relay' Dockerfile
rg -q 'remote-debugging-address=127.0.0.1' desktop/config/chromium-relay
rg -q 'remote-debugging-port=9222' desktop/config/chromium-relay
rg -q 'user-data-dir=/home/desktop/.config/chromium' desktop/config/chromium-relay
rg -q 'force-renderer-accessibility' desktop/config/chromium-relay
rg -q 'window-size=1100,680' desktop/config/chromium-relay
rg -qF 'mux.Handle("/playwright/mcp", browser)' computer-mcp/cmd/server/main.go
rg -qF 'BearerAuth(browser, token)' computer-mcp/cmd/server/main.go
rg -q 'NewPlaywrightProxy' computer-mcp/internal/mcpserver/playwright.go
rg -q 'func \(c \*Client\) Lease' computer-mcp/internal/relay/client.go
rg -q 'START_PAGE.*start-page/index.html' desktop/config/playwright-init.ts
rg -q 'const context = page\.context\(\)' desktop/config/playwright-init.ts
rg -q 'context\.pages\(\)' desktop/config/playwright-init.ts
rg -q 'preparedContexts' desktop/config/playwright-init.ts
rg -q 'WeakSet' desktop/config/playwright-init.ts
rg -q 'restore_on_startup' desktop/scripts/configure-chromium-profile.py
rg -q 'startup_urls' desktop/scripts/configure-chromium-profile.py
rg -q 'show_on_all_tabs' desktop/scripts/configure-chromium-profile.py
rg -q 'caps devtools' desktop/scripts/start-playwright.sh
rg -q 'ShowcaseCamera' desktop/control/showcase.py desktop/control/api.py
rg -q 'set_pointer_observer' desktop/control/input_controller.py desktop/control/api.py
rg -q 'showcase.camera' desktop/control/api.py web/app.js
# Recordings plan their own camera after the take; they do not replay the live one.
rg -q 'camera_plan' desktop/control/recording.py
rg -q 'set_action_observer' desktop/control/input_controller.py desktop/control/api.py
if rg -n 'ShowcaseCamera|\.showcase' desktop/control/recording.py desktop/control/camera_plan.py; then
  echo "saved recordings must not depend on the live observer camera" >&2
  exit 1
fi
if rg -n 'showcase_zoom|/api/v1/showcase/zoom' \
  computer-mcp/internal/mcpserver/server.go \
  computer-mcp/internal/computer/service.go \
  computer-mcp/internal/relay/client.go \
  desktop/control agent; then
  echo "showcase camera must stay automatic and out of the agent tool surface" >&2
  exit 1
fi
rg -q 'pointerOrigin' web/zoom.mjs web/app.js
rg -q 'TEXT_DELAY_MS = 110' desktop/control/input_controller.py
rg -q 'textDeltaRunes = 12' computer-mcp/internal/computer/service.go
rg -q 'actionSettleDelayMS = 180' computer-mcp/internal/computer/service.go
rg -q 'splitTextDeltas' computer-mcp/internal/computer/service.go
if rg -n 'lease-warning|renew-lease|Control lease expiring soon' web; then
  echo "lease expiry warning must stay out of the observer viewport" >&2
  exit 1
fi
if rg -n 'connection-chip|mode-banner|lease-countdown|showcase-zoom-status|showcase-zoom-level|AI focus|Signal live' web; then
  echo "redundant session badges must stay out of the user-facing shell" >&2
  exit 1
fi
if rg -n 'connection-(dot|label|chip)|mode-banner|lease-countdown|showcaseZoomLevel|syncModeBanner|setConnection' web/app.js; then
  echo "removed session badges must not leave dead UI state in the web client" >&2
  exit 1
fi
rg -q 'class="sidebar-session"' web/index.html
rg -q 'class="sidebar-reopen"' web/index.html
rg -q 'class="control-pill take-control"' web/index.html
rg -q 'Ready for the next task\.' web/start-page/index.html
if rg -n 'id="zoom-(out|reset|in)"|stage-zoom-rail|setDesktopZoom\(nextZoom' web; then
  echo "showcase zoom must be AI-controlled, not a user input rail" >&2
  exit 1
fi
if rg -n 'chromium' desktop/scripts/start-desktop.sh; then
  echo "the desktop session must not launch a second browser" >&2
  exit 1
fi
rg -q 'body\[data-owner="human-self"\].*release-control' web/styles.css
rg -q 'body\[data-owner="human-self"\].*observer-shield.*display: none' web/styles.css
rg -Uq '\.observer-shield \{[^}]*cursor: default;' web/styles.css
rg -q 'document.body.dataset.owner' web/app.js
rg -q 'id="shortcuts-dialog"' web/index.html
rg -q 'id="new-agent-session"' web/index.html
rg -q 'id="collapse-agent"' web/index.html
rg -q 'aria-label="Collapse sidebar"' web/index.html
rg -q 'aria-label="Expand sidebar"' web/index.html
rg -q 'runtime_status' computer-mcp/internal/mcpserver/server.go
rg -q 'path == "/api/v1/events"' desktop/control/api.py
rg -q 'events/stream' desktop/control/api.py
rg -q 'path == "/metrics"' desktop/control/api.py
rg -q '/api/v1/recording' desktop/control/api.py
rg -q 'api/v1/recordings/' desktop/control/api.py
rg -q 'RECORDING_NAME' desktop/control/api.py
rg -q 'video/mp4' desktop/control/api.py
rg -q '/api/v1/terminals' desktop/control/api.py
rg -q 'record_screen' computer-mcp/internal/mcpserver/server.go
rg -q 'desktop_info' computer-mcp/internal/mcpserver/server.go
rg -q 'wait_for_idle' computer-mcp/internal/mcpserver/server.go
rg -q 'RECOVERY' computer-mcp/internal/mcpserver/server.go
rg -q 'save_path' computer-mcp/internal/mcpserver/server.go
rg -q 'RAW_RECORDING_NAME' desktop/control/api.py
rg -q 'recording/recovery' desktop/control/api.py
rg -q 'screenshot/save' desktop/control/api.py
rg -q 'SCREENSHOT_DIR' desktop/control/api.py
rg -q 'Name: +"terminal"' computer-mcp/internal/mcpserver/server.go
rg -q 'RENDER_STATUS' computer-mcp/internal/mcpserver/server.go
rg -q 'RENDER_AGAIN' computer-mcp/internal/mcpserver/server.go
rg -q 'api/v1/screenshots/' desktop/control/api.py
rg -q 'RELAY_STREAMING' compose.yaml
rg -q 'location = /metrics' desktop/config/nginx.conf
rg -q 'location /selkies/' desktop/config/nginx.conf
rg -q 'id="recording-toggle"' web/index.html
if rg -n 'id="start-recording"|id="stop-recording"|id="reconnect"|id="copy-session-id"|id="disconnect"|id="session-meta"' web/index.html; then
  echo "desktop controls must use the compact stateful actions" >&2
  exit 1
fi
rg -q 'id="activity-log"' web/index.html
rg -q 'EventSource\("/api/v1/events/stream"\)' web/app.js
rg -qF -- '--addr 127.0.0.1' desktop/scripts/start-selkies.sh
rg -q 'connectSelkies' web/app.js
rg -q 'RELAY_NATIVE_DISPLAY:-99' desktop/scripts/run-native.sh
rg -q 'native-smoke' Makefile
if rg -n 'TODO|\[TODO' plugin; then
  echo "unfinished plugin scaffold found" >&2
  exit 1
fi
if rg -n 'Openbox|Tint2|control-rail|console-shell' web README.md docs; then
  echo "stale legacy desktop or web-shell references found" >&2
  exit 1
fi
rg -q -- '--no-sandbox' desktop/scripts/start-desktop.sh && {
  echo "Chromium sandbox must not be disabled" >&2
  exit 1
}

if command -v node >/dev/null 2>&1; then
  node --check web/app.js
  node --check web/agent-view.mjs
  node --check web/desktop-keyboard.mjs
  node --check web/idle-control.mjs
  node --test tests/web-agent-view.test.mjs tests/web-desktop-keyboard.test.mjs tests/web-idle-control.test.mjs tests/web-shell.test.mjs tests/web-zoom.test.mjs
fi

echo "Static checks passed"
