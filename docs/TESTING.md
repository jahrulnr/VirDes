# Testing and validation

## Automated checks

Run from the repository root. `tests/integration-check.py IMAGE` runs the commands of
[the host integration contract](INTEGRATION.md), and `tests/pull-check.sh IMAGE` starts a
published image from `compose.yaml` alone:

```bash
make test
make static
docker compose up -d --build
make smoke
```

When Docker is unavailable, a temporary host stack can exercise lease, input,
screenshot, recording, and tmux on an isolated Xvfb `:99` display. It does not
start Chromium, AT-SPI, or the install broker, and it must not
attach to an existing desktop such as Cloud Agent TigerVNC on `:1`:

```bash
make native-smoke
make native-down
```

The native UI is `http://127.0.0.1:8080` with VNC password `testtest`.

The default local VNC password is `testtest`; the matching operator fixture is
`test-control-token`. They are intentionally predictable fixtures for the
loopback community setup.

Unit tests cover lease expiration/preemption, validated input translation, API
authentication/error contracts, recording and terminal routes, Prometheus metrics,
SSE event streams, bounded accessibility serialization, package install plans,
path confinement, `.deb` replacement, automatic camera
keyframes, and mandatory showcase rendering without a raw-video fallback.
Static checks compile Python, parse Compose, syntax-check shell, require loopback
binding and expected response headers, reject dangerous host integration, and forbid
`--no-sandbox`. The live smoke test checks health, metrics, the VNC greeting
through the browser's websocket path, recording/streaming fields, actual X pointer movement, human preemption and 409 rejection, no key left pressed after a takeover during typing, a 1440x900
screenshot, a 1440x900 camera-rendered MP4 with no published raw capture, AT-SPI
output, that no port of VirDes can be previewed, clipboard text both ways and its removal on release, and expected response headers.

`tests/containers-check.sh IMAGE` checks
[Docker inside the desktop](../README.md#docker-inside-the-desktop) with a small Compose
project. It takes about a minute and downloads Docker.

`tests/launcher-check.py dist/virdes` starts a real desktop through the launcher, uses the
screen and the browser, stops it, and removes it. Set `VIRDES_IMAGE` for another image.

The launcher's Go tests use a stand-in for Docker. To check it by hand, build it with
`make launcher`, then follow [Set it up](LAUNCHER.md#set-it-up) with two agent sessions. Set
`VIRDES_IDLE_STOP_SECONDS=60` to see the automatic stop.

Go tests additionally cover VirDes response validation, smooth-move generation,
the full computer action inventory, MCP image blocks, stateless reconnects, and
control conflict propagation.

The container smoke also covers the Playwright admission proxy in one of two
orders per invocation: by default `apps/open` launches Chromium before the MCP
tools attach; `VIRDES_SMOKE_PLAYWRIGHT_FIRST=1` skips that open so the first
browser tool call cold-starts the shared browser through the proxy, then
`apps/open` runs after the Playwright assertions. The script never kills
desktop processes, so use a fresh isolated Compose project with a different
`COMPOSE_PROJECT_NAME` and non-conflicting ports for each order. A second run
on the same container reuses the live browser.

To inspect the final desktop image:

```bash
docker compose ps
docker compose exec -T desktop ps -eo user:16,pid,args
docker compose logs --no-color --tail=100 desktop
```

Chromium should run as `desktop`, have renderer/zygote children, and must not contain
`--no-sandbox`.

## Disk cleanup live check

Run this only on a fresh, disposable Compose project — never against a stack
that holds real user data. Use a dedicated project name and ports, with
`COMPOSE_DISABLE_ENV_FILE=1` and synthetic `VNC_PASSWORD`, `CONTROL_TOKEN`,
and `MCP_AUTH_TOKEN` values so ambient credentials are not picked up:

```bash
COMPOSE_PROJECT_NAME=virdes-storage-check COMPOSE_DISABLE_ENV_FILE=1 \
VNC_PASSWORD=testtest CONTROL_TOKEN=test-control-token \
MCP_AUTH_TOKEN=test-mcp-token \
VIRDES_CLEANUP_ENABLED=false \
VIRDES_CLEANUP_CACHE_LIMIT_BYTES=1048576 \
VIRDES_CLEANUP_RECENT_SECONDS=0 \
VIRDES_CLEANUP_LOW_FREE_BYTES=0 \
docker compose up -d --build
```

`VIRDES_CLEANUP_ENABLED=false` keeps automatic passes off so only explicit
jobs run; the 1 MiB cache limit and zero recent-window make a small fixture
trigger eviction deterministically; `LOW_FREE_BYTES=0` isolates the cache
trigger from disk-pressure logic.

Inside the container as the `desktop` user:

1. Record workspace integrity first — pick a project under `~/workspace`,
   checksum it, and keep the manifest outside the container:

   ```bash
   docker compose exec -T desktop sh -lc \
     'cd ~/workspace/<project> && find . -type f -print0 | sort -z | xargs -0 sha256sum' \
     > /tmp/workspace-before.txt
   ```

2. Grow the npm cache with a locally generated, non-compressible fixture —
   no network access required:

   ```bash
   docker compose exec -T desktop sh -lc '
     set -e
     mkdir -p /tmp/pkg-fixture && cd /tmp/pkg-fixture
     head -c 2097152 /dev/urandom > blob.bin
     npm init -y >/dev/null 2>&1 || true
     npm pack --ignore-scripts >/dev/null
     npm cache add ./<generated-tarball>.tgz
   '
   ```

   Confirm `du -sb ~/.cache/npm` reports well over 1 MiB.

3. Drive cleanup through the API or the MCP `storage` tool. `GET
   /api/v1/storage` reports categories and `busy`; `POST
   /api/v1/storage` with `{"action":"preview"}` returns 202 and a job id —
   poll GET until `job.state` is `completed` and inspect
   `job.candidates`/`job.estimatedFreedBytes`. Repeat with
   `{"action":"run"}` to apply. Expect the npm store eviction to appear in
   `job.evictions` with `status: "evicted"` and `~/.cache/npm` allocated
   bytes to drop; age-based `~/scratch`/`~/.cache/tmp` fixtures older than
   the configured ages should appear as `age` candidates.

4. Verify nothing else moved: re-run the workspace checksum and diff against
   `/tmp/workspace-before.txt` (must be identical), confirm
   `~/Downloads`, `~/artifacts`, and `~/workspace` contents are untouched,
   and confirm a project still installs offline — e.g. `npm ci
   --offline`/`npm install` inside the fixture project using only the
   remaining cache, or `npm cache verify`.

5. Check the adapter log for the pass accounting:

   ```bash
   docker compose exec -T desktop sh -lc \
     'tail -n 50 /var/log/virdes-storage/cleanup.log'
   ```

Expected outcomes: preview lists candidates without deleting; run frees
bytes only inside the mutating roots; report-only roots are byte-identical
afterward; a second `run` finds no replayed work. If the npm cache cannot
be populated offline, substitute any locally generatable tarball — the
requirement is only that `npm cache add` stores more than
`VIRDES_CLEANUP_CACHE_LIMIT_BYTES` inside the container.

## Manual two-controller handoff

1. Start VirDes and open `http://127.0.0.1:3000` in a browser. Enter the configured
   VNC password (`testtest` in the loopback-only Compose default). Leave the UI in
   observer mode. Confirm the stage has no floating session overlays, the lease
   card and desktop controls are in the sidebar, and centered **Take control**
   remains visible for takeover.
2. In a terminal, read the local operator token and run the claim/input example in
   the README, or drive the desktop through the MCP endpoint on `127.0.0.1:8091`
   with `MCP_AUTH_TOKEN`. Confirm the real cursor moves in the browser and the
   lease card identifies **AI operator**.
3. Start an agent heartbeat every five seconds:

   ```bash
   while true; do
     curl -fsS -X POST http://127.0.0.1:3000/api/v1/control/agent/heartbeat \
       -H "Authorization: Bearer $VIRDES_TOKEN" \
       -H 'Content-Type: application/json' \
       -d '{"agentId":"demo-agent"}' >/dev/null || break
     sleep 5
   done
   ```

4. Click **Take control** or press `T`. Confirm **Release** appears, then
   type and move the mouse inside the desktop. Copy text on the host and paste it
   in a desktop terminal, then copy inside the desktop and paste in the host. The
   AI heartbeat/input must receive 409, in-flight agent input must stop, and the
   browser remains on the same windows/session.
   Repeat once while the agent is executing a 10-second `wait` or `hold_key`: the
   claim must return promptly, the pending input request must become 409, and no key
   or mouse button may remain held.
5. Click **Release** or press `R`. Have the agent claim again and move the
   pointer.
   Confirm the browser becomes view-only, returns to 100% zoom, and smoothly follows
   the agent's real pointer. Start a recording, let the agent type into a field, pause
   for ten seconds, and click a link that opens a new page. In the saved MP4 the camera
   must hold still through the typing, show the new page in full, and leave the pause out.
6. Optional multi-viewer check: open a second browser/private window. Both should
   see the same desktop and real cursor; a takeover in either window makes the other
   observer-only on its next status refresh.

7. Start the desktop with `VIRDES_CONTROL_IDLE_SECONDS=20`, take control, and stop
   using the page. A warning must appear after 10 seconds, moving the pointer must
   remove it, and 20 seconds without input must release control and show the reason.

Pass means no reconnect/session replacement occurs, only one controller produces
input at a time through the provided clients, human preemption is immediate, and
the cursor is visually continuous across both directions of handoff.

## Persistence test

Create a harmless desktop file, record its path, then stop and restart Compose
without deleting volumes:

```bash
docker compose down
docker compose up -d
curl -fsS http://127.0.0.1:3000/api/v1/health
curl -fsS http://127.0.0.1:3000/api/v1/control
```

Confirm the single `desktop` service becomes healthy, neither endpoint returns
502, and the file remains. Call a computer tool once more over the MCP
endpoint; it must complete — the MCP transport is stateless across recreation.

For install replay, install a harmless package from a desktop terminal with
`virdes-install tree`, then recreate the desktop:

```bash
docker compose up -d --force-recreate
docker compose exec -T desktop tree --version
```

The install manifest is replayed at startup when its volume is persisted. Then verify the reset path:

```bash
docker compose down -v
docker compose up -d --build
```

The home profile, files, and install manifest should be absent after reset.

## Sidebar browser check

At 1440×900, 1024×768, 768×1024, and 390×844:

1. Authenticate to VNC and confirm the sidebar shows the lease card and
   **Desktop controls** without a separate agent panel.
2. Collapse the sidebar with the header button or `Ctrl+.` and reopen it with
   the strip button; focus must land on the matching control each time.
3. Open **Disk usage**, confirm it loads, close it, and reopen it; polling
   must stop while closed.
4. Toggle **Record** on and off; **Discard** appears only while recording.
5. Open the shortcuts dialog with `?` or the header button.
