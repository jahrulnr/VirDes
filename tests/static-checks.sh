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
assert environment["VNC_PASSWORD"] == "" or len(environment["VNC_PASSWORD"]) >= 8, "VNC_PASSWORD must be empty or at least 8 characters"
assert len(environment["CONTROL_TOKEN"]) >= 12, "default CONTROL_TOKEN must be at least 12 characters"
assert len(environment["VIRDES_MCP_TOKEN"]) >= 16, "default MCP token must be at least 16 characters"
desktop = config["services"]["desktop"]
assert not desktop.get("volumes"), "default compose must not mount volumes"
assert not config.get("volumes"), "default compose must not declare volumes"
assert not desktop.get("devices"), "default compose must not pass devices"
assert not any("systempaths" in option for option in desktop["security_opt"]), "default compose must keep /proc protected"
'
  docker compose -f compose.yaml -f compose.persist.yaml config --format json | python3 -c '
import json
import sys

config = json.load(sys.stdin)
mounts = config["services"]["desktop"].get("volumes") or []
pairs = sorted((m.get("source"), m.get("target")) for m in mounts)
assert pairs == [
    ("desktop-home", "/home/desktop"),
    ("desktop-state", "/var/lib/virdes"),
], pairs
assert set(config.get("volumes") or {}) == {"desktop-home", "desktop-state"}
'
  VIRDES_APPARMOR= docker compose -f compose.yaml -f compose.persist.yaml -f compose.containers.yaml config --format json | python3 -c '
import json
import sys

config = json.load(sys.stdin)
desktop = config["services"]["desktop"]
assert desktop["environment"]["VIRDES_CONTAINERS"] == "true"
assert sorted(desktop["security_opt"]) == [
    "apparmor=unconfined", "seccomp=unconfined", "systempaths=unconfined",
], desktop["security_opt"]
assert not desktop.get("privileged")
assert not any(mount["type"] == "bind" for mount in desktop["volumes"]), "no host folder or Docker socket"
assert set(config["volumes"]) == {"desktop-home", "desktop-state", "desktop-docker"}
'
  virdes_project_dir=$(mktemp -d)
  virdes_empty_env="$virdes_project_dir/empty.env"
  : > "$virdes_empty_env"
  VIRDES_PROJECT_PATH="$virdes_project_dir" VIRDES_DESKTOP_UID=1000 VIRDES_DESKTOP_GID=1000 \
    docker compose --env-file "$virdes_empty_env" -f compose.yaml -f compose.project.yaml config --format json | python3 -c '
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
assert env["VIRDES_PROJECT_MOUNT"] == "true"
assert env["VIRDES_DESKTOP_UID"] == "1000"
assert env["VIRDES_DESKTOP_GID"] == "1000"
' "$virdes_project_dir"
  VIRDES_PROJECT_PATH="$virdes_project_dir" \
    docker compose --env-file "$virdes_empty_env" -f compose.yaml -f compose.persist.yaml -f compose.project.yaml config --format json | python3 -c '
import json
import os
import sys

config = json.load(sys.stdin)
mounts = config["services"]["desktop"].get("volumes") or []
pairs = sorted((m.get("type"), m.get("source"), m.get("target")) for m in mounts)
assert pairs == [
    ("bind", sys.argv[1], "/home/desktop/workspace/host-project"),
    ("volume", "desktop-home", "/home/desktop"),
    ("volume", "desktop-state", "/var/lib/virdes"),
], pairs
assert set(config.get("volumes") or {}) == {"desktop-home", "desktop-state"}
' "$virdes_project_dir"
  VIRDES_PROJECT_PATH="$virdes_project_dir" VIRDES_DESKTOP_UID=12345 VIRDES_DESKTOP_GID=12346 \
    docker compose --env-file "$virdes_empty_env" -f compose.yaml -f compose.project.yaml config --format json | python3 -c '
import json
import sys

env = json.load(sys.stdin)["services"]["desktop"]["environment"]
assert env["VIRDES_DESKTOP_UID"] == "12345"
assert env["VIRDES_DESKTOP_GID"] == "12346"
'
  if env -u VIRDES_PROJECT_PATH docker compose --env-file "$virdes_empty_env" -f compose.yaml -f compose.project.yaml config -q >/dev/null 2>&1; then
    echo "compose.project.yaml must require VIRDES_PROJECT_PATH" >&2
    exit 1
  fi
  rm -rf "$virdes_project_dir"
else
  python3 -c '
import pathlib
import re
text = pathlib.Path("compose.yaml").read_text()
assert "127.0.0.1:3000:8080" in text
assert 'VNC_PASSWORD: "${VNC_PASSWORD:-}"' in text
assert re.search(r"CONTROL_TOKEN:.*test-control-token", text)
assert "MCP_AUTH_TOKEN" in text
print("compose.yaml fixtures checked without docker")
'
fi
sh -n tests/pull-check.sh
python3 -m py_compile tests/integration-check.py tools/build_packages.py tests/package-check.py tests/launcher-check.py tests/test_packages.py
rg -q 'org.opencontainers.image.version="\$VIRDES_VERSION"' Dockerfile
rg -q 'VIRDES_IMAGE:-virdes:local' compose.yaml
if rg -n 'VNC_PASSWORD|_TOKEN' Dockerfile; then
  echo "no password or token belongs in the image" >&2
  exit 1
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
rg -q 'desktop-state:/var/lib/virdes' compose.persist.yaml
rg -q '^volumes:' compose.persist.yaml
rg -q '^  desktop-home:' compose.persist.yaml
rg -q '^  desktop-state:' compose.persist.yaml
rg -q 'host-project' compose.project.yaml
rg -q 'create_host_path: false' compose.project.yaml
rg -q 'VIRDES_PROJECT_MOUNT' compose.project.yaml
rg -q 'VIRDES_DESKTOP_UID' compose.project.yaml
rg -q 'VIRDES_DESKTOP_GID' compose.project.yaml
rg -q 'VIRDES_PROJECT_PATH:?' compose.project.yaml
rg -q 'project-setup.sh' desktop/scripts/entrypoint.sh
rg -q 'home-ownership.sh' desktop/scripts/entrypoint.sh
rg -q 'VIRDES_PROJECT_MOUNT' desktop/scripts/project-setup.sh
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
VNC_PASSWORD=test CONTROL_TOKEN=test-control-token \
  desktop/scripts/validate-config.sh >/dev/null 2>&1 && {
    echo "short VNC_PASSWORD unexpectedly passed validation" >&2
    exit 1
  }
VNC_PASSWORD=testtest CONTROL_TOKEN=test \
  desktop/scripts/validate-config.sh >/dev/null 2>&1 && {
    echo "short CONTROL_TOKEN unexpectedly passed validation" >&2
    exit 1
  }
VNC_PASSWORD=testtest CONTROL_TOKEN=test-control-token \
  desktop/scripts/validate-config.sh
VNC_PASSWORD= CONTROL_TOKEN=test-control-token \
  desktop/scripts/validate-config.sh

for virdes_script in desktop/scripts/*.sh tests/*.sh; do
  sh -n "$virdes_script"
done

if rg -n -- '--privileged|pid: host|network_mode: host|/var/run/docker.sock|cap_add:' compose.yaml; then
  echo "unsafe container privilege or host integration found" >&2
  exit 1
fi

rg -q '127.0.0.1:3000:8080' compose.yaml
rg -q 'VNC_PASSWORD: "\$\{VNC_PASSWORD:-\}"' compose.yaml
rg -q '127.0.0.1:8091:8091' compose.yaml
rg -q 'VIRDES_MCP_EXTERNAL_LISTEN:-0.0.0.0:8091' desktop/scripts/entrypoint.sh
rg -q 'MCP_AUTH_TOKEN' compose.yaml .env.example
rg -q 'NewExternalHTTPHandler' computer-mcp/internal/mcpserver/server.go
rg -q 'VIRDES_MCP_EXTERNAL_LISTEN requires VIRDES_MCP_TOKEN' computer-mcp/cmd/server/main.go
rg -q 'VIRDES_MCP_EXTERNAL_LISTEN requires VIRDES_MCP_TOKEN' desktop/scripts/validate-config.sh
rg -q 'Content-Security-Policy' desktop/config/nginx.conf
rg -q 'X-Content-Type-Options' desktop/config/nginx.conf
for virdes_nginx in desktop/config/nginx.conf desktop/config/nginx-native.conf; do
  rg -qF 'frame-ancestors $virdes_frame_ancestors;' "$virdes_nginx"
  rg -qF 'X-Frame-Options $virdes_frame_options always' "$virdes_nginx"
done
rg -Uq 'location ~ \\.mjs\$ \{[^}]*default_type application/javascript;' desktop/config/nginx.conf
rg -q '^user=virdesapi$' desktop/config/supervisord.conf
rg -q '^COPY desktop/home/ /opt/virdes/home-template/$' Dockerfile
rg -q '/opt/virdes/home-template' desktop/scripts/entrypoint.sh
rg -q 'class="control-pill take-control"' web/index.html
rg -q 'class="observer-shield"' web/index.html
rg -qF 'Control+Enter Meta+Enter' web/index.html
rg -q '/home/desktop/workspace' desktop/scripts/entrypoint.sh Dockerfile
rg -q 'virdes-tmux' desktop/scripts/entrypoint.sh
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
test "$(rg -c 'expires -1;' desktop/config/nginx.conf)" = 2
rg -q 'Downloads/recordings' desktop/scripts/entrypoint.sh
rg -q 'chown desktop:virdesaccess /home/desktop/Downloads/recordings' desktop/scripts/entrypoint.sh
rg -q 'chmod 2770 /home/desktop/Downloads/recordings' desktop/scripts/entrypoint.sh
rg -q 'Downloads/screenshots' desktop/scripts/entrypoint.sh
rg -q 'chgrp virdesaccess /home/desktop/Downloads' desktop/scripts/entrypoint.sh
rg -q '0751' desktop/scripts/entrypoint.sh
rg -q -- '-dpi 80' desktop/config/supervisord.conf desktop/scripts/run-native.sh
if rg -n -- '-dpi 96' desktop/config/supervisord.conf desktop/scripts/run-native.sh; then
  echo "Xvfb logical DPI must use the compact 80 DPI profile" >&2
  exit 1
fi
rg -q 'aria-controls="sidebar"' web/index.html
rg -q 'data-sidebar-open' web/index.html web/app.js web/styles.css
rg -q 'X-Human-Control-Token' web/app.js
rg -q 'plugin/skills/ ' Dockerfile
rg -q 'REVIEW' computer-mcp/internal/mcpserver/server.go
rg -qF 'mux.Handle("/mcp", mcpserver.NewExternalHTTPHandler(service, token))' computer-mcp/cmd/server/main.go
rg -qF 'mux.Handle("/playwright/mcp", mcpserver.BearerAuth(browser, token))' computer-mcp/cmd/server/main.go
rg -q 'func healthMux' computer-mcp/cmd/server/main.go
rg -q 'func mcpMux' computer-mcp/cmd/server/main.go
rg -q '"mcp-agent"' computer-mcp/cmd/server/main.go
rg -q '^\[program:computer-mcp\]$' desktop/config/supervisord.conf
rg -q '^\[program:playwright-mcp\]$' desktop/config/supervisord.conf
rg -q '^\[program:idle-stop\]$' desktop/config/supervisord.conf
rg -q 'idle-stop.py' desktop/config/supervisord.conf
rg -q 'VIRDES_IDLE_STOP_SECONDS' compose.yaml
rg -q 'control/idle.py' desktop/scripts/validate-config.sh
rg -q 'VIRDES_IDLE_STOP_SECONDS must be 0 or a whole number' desktop/control/idle.py
rg -q 'PLAYWRIGHT_MCP_VERSION' Dockerfile compose.yaml
rg -q '127.0.0.1' desktop/scripts/start-playwright.sh
rg -q 'cdpEndpoint.*127.0.0.1:9222' desktop/config/playwright.json
rg -Uq 'initPage[\s\S]*playwright-init.ts' desktop/config/playwright.json
if rg -n 'userDataDir|launchOptions|executablePath|contextOptions' desktop/config/playwright.json; then
  echo "playwright.json must attach to the shared Chromium over CDP, not launch its own browser" >&2
  exit 1
fi
rg -q 'COPY desktop/config/chromium-virdes /etc/chromium.d/virdes' Dockerfile
rg -q 'COPY desktop/config/chromium-policy.json /etc/chromium/policies/recommended/virdes.json' Dockerfile
rg -q '"PasswordManagerEnabled": false' desktop/config/chromium-policy.json
rg -q 'remote-debugging-address=127.0.0.1' desktop/config/chromium-virdes
rg -q 'remote-debugging-port=9222' desktop/config/chromium-virdes
rg -q 'user-data-dir=/home/desktop/.config/chromium' desktop/config/chromium-virdes
rg -q 'force-renderer-accessibility' desktop/config/chromium-virdes
rg -q 'profiles.py chromium-flags' desktop/config/chromium-virdes
rg -qF 'BearerAuth(browser, token)' computer-mcp/cmd/server/main.go
rg -q 'NewPlaywrightProxy' computer-mcp/internal/mcpserver/playwright.go
rg -q 'func \(c \*Client\) Lease' computer-mcp/internal/virdes/client.go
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
  computer-mcp/internal/virdes/client.go \
  desktop/control; then
  echo "showcase camera must stay automatic and out of the agent tool surface" >&2
  exit 1
fi
rg -q 'pointerOrigin' web/zoom.mjs web/app.js
# The profiles are the one source of these values; the Go service reads them over HTTP.
rg -q 'character_ms=110' desktop/control/profiles.py
rg -q '"/api/v1/profile"' computer-mcp/internal/virdes/client.go
if rg -n 'textDeltaRunes|actionSettleDelayMS|moveDelayMS|\bTEXT_DELAY_MS|SHOWCASE_ACTIVE_ZOOM|SHOWCASE_WINDOW' \
  computer-mcp desktop web -g '!*_test.go'; then
  echo "profile values belong in desktop/control/profiles.py only" >&2
  exit 1
fi
# The agent may read the profile, not change it.
if rg -n 'MethodPost, "/api/v1/profile"' computer-mcp; then
  echo "only a person switches the profile" >&2
  exit 1
fi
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
rg -q 'class="sidebar"' web/index.html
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
rg -q 'id="collapse-sidebar"' web/index.html
rg -q 'id="open-sidebar"' web/index.html
rg -q 'aria-label="Hide sidebar"' web/index.html
rg -q 'aria-label="Show sidebar"' web/index.html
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
rg -q 'api/v1/ui/observe' desktop/control/api.py
rg -q 'api/v1/ui/resolve' desktop/control/api.py
rg -q 'OBSERVE_AGAIN' desktop/control/api.py
rg -q 'location = /metrics' desktop/config/nginx.conf
if rg -qi selkies . --glob '!docs/ARCHITECTURE.md' --glob '!docs/decisions/**' --glob '!tests/static-checks.sh'; then
  echo "selkies references remain outside docs/ARCHITECTURE.md and docs/decisions/" >&2
  exit 1
fi
if rg -i 'coddy|openai' . --glob '!docs/decisions/**' --glob '!docs/ARCHITECTURE.md' --glob '!README.md' --glob '!tests/static-checks.sh'; then
  echo "coddy/openai references remain outside docs/decisions/, docs/ARCHITECTURE.md, and README.md" >&2
  exit 1
fi
if rg -l 'import pyatspi' desktop/ | rg -v 'a11y_service\.py|a11y_snapshot\.py'; then
  echo "pyatspi imports must stay inside the a11y adapter modules" >&2
  exit 1
fi
rg -q 'id="recording-toggle"' web/index.html
if rg -n 'id="start-recording"|id="stop-recording"|id="reconnect"|id="copy-session-id"|id="disconnect"|id="session-meta"' web/index.html; then
  echo "desktop controls must use the compact stateful actions" >&2
  exit 1
fi
rg -q 'id="activity-log"' web/index.html
rg -q 'EventSource\("/api/v1/events/stream"\)' web/app.js
rg -q 'VIRDES_NATIVE_DISPLAY:-99' desktop/scripts/run-native.sh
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
  node --check web/clipboard.mjs
  node --check web/desktop-keyboard.mjs
  node --check web/embed.mjs
  node --check web/view.js
  node --check web/evidence.mjs
  node --check web/files.mjs
  node --check web/previews.mjs
  node --check web/handoff.mjs
  node --check web/choice.mjs
  node --check web/profile.mjs
  node --check web/takeover.mjs
  node --check web/ticket.mjs
  node --check web/session.mjs
  node --check web/idle-control.mjs
  node --check packages/npm/virdes.js
  node --test tests/web-clipboard.test.mjs tests/web-desktop-keyboard.test.mjs tests/web-embed.test.mjs tests/web-evidence.test.mjs tests/web-files.test.mjs tests/web-handoff.test.mjs tests/web-idle-control.test.mjs tests/web-previews.test.mjs tests/web-profile.test.mjs tests/web-session.test.mjs tests/web-shell.test.mjs tests/web-ticket.test.mjs tests/web-zoom.test.mjs
fi

echo "Static checks passed"
