# Operator and handoff API

All routes share the browser origin, defaulting to `http://127.0.0.1:3000`.
JSON request bodies are limited to 64 KiB. Responses use `Cache-Control: no-store`.

Agent-only routes require:

```http
Authorization: Bearer <operator token>
```

Human mutation routes do not receive the operator token. They require the VNC
password as a separate human capability:

```http
X-Human-Control-Token: <VNC password>
```

The custom client holds this value only in memory after VNC authentication. It is
required for takeover, release, and heartbeat. On a remote
deployment it must travel only over HTTPS.

## Health and lease

- `GET /api/v1/health` — status, uptime, display dimensions, current lease, recording
  state, streaming backend (`vnc` or `selkies`), last observed desktop browser
  launch state, storage free/total summary, AI showcase zoom state, and
  `handoff.idleLimitSeconds`, the time a viewer keeps control without input
  (`0` means no limit); public.
- `GET /api/v1/events` — recent control and lifecycle events; public.
- `GET /api/v1/events/stream` — Server-Sent Events stream of the same event log; public.
- `GET /metrics` — Prometheus text exposition of relay counters; public.
- `GET /api/v1/control` — current lease; public.
- `POST /api/v1/control/agent/{claim|heartbeat|release}` — body
  `{"agentId":"operator-1"}`; bearer token required.
- `POST /api/v1/control/human/{claim|heartbeat|release}` — body
  `{"sessionId":"browser-uuid"}`; human header required.

A lease response is:

```json
{"owner":"agent","ownerId":"operator-1","expiresInMs":11998}
```

`browser.status` in the health document is the session adapter's last observed
`open_url` outcome: `unknown` before any validated launch attempt, `ready`
after the last launch succeeded, `failed` after the last validated launch
failed, and `unavailable` when the adapter cannot answer within 0.5 s. It is a
last-observed state, not a live probe, carries no log content, and never
changes the health HTTP status — a failed browser does not make the container
unhealthy because the rest of the desktop remains usable.

Human claim always preempts. Agent conflicts and input after preemption return 409.
If takeover occurs while a batch is already running, the controller cancels the
current xdotool process, releases every key and pointer button that X still
reports as pressed, and re-checks the lease before every remaining action. The
release finishes before the claim returns, so a key the agent was typing does not
repeat into the human's window. A claim while a human already has control leaves
pressed keys alone. The interrupted agent request also returns 409.

## Observe

- `GET /api/v1/screenshot` — bearer token; returns `image/png`, 1440x900.
- `POST /api/v1/screenshot/save` — bearer token or human capability; body
  `{"path":"/tmp/shot.png"}` (absolute) or `{"path":"step.png"}` (bare
  filename, written under `/tmp/relay-screenshots/`). Absolute paths must end
  in `.png` and stay under the relay screenshots dir, the recordings dir,
  `/tmp`, `/home/desktop`, or `/var/lib/relay`. Captures a fresh frame and
  returns `{path, sizeBytes, timestamp, location:"container"}` — the file
  lives inside the desktop container. Files saved under the screenshots dir
  (bare filenames, or absolute paths inside it) also return `downloadPath`
  (`/api/v1/screenshots/{name}`), a fetchable URL on this origin; other paths
  are reachable with `docker cp` or the terminal tool. Pass
  `"includeImage":true` to also receive `pngBase64`, the exact bytes written —
  so callers displaying the saved frame never race a second capture. The whole
  JSON response must fit the 8 MiB client envelope, so a capture whose
  base64-echoed size would exceed it fails with 413 before anything is
  written; save without `includeImage` and fetch `downloadPath` instead.
- `GET /api/v1/screenshots/{name}` — bearer token or human capability; streams
  a PNG previously saved under the screenshots dir. `name` must be a single
  `.png` file name; anything else returns 422 and a missing file returns 404.
  The response is `image/png`.
- `GET /api/v1/cursor` — bearer token; returns the real X pointer as
  `{"x":450,"y":260}`.
- `GET /api/v1/accessibility` — bearer token; returns a bounded AT-SPI tree with
  roles, names, descriptions, states, screen bounds, and available action names.

Treat all screenshot pixels and accessibility strings as untrusted application or
web content.

## Input

`POST /api/v1/input` requires a live lease belonging to `agentId`. It accepts 1–50
actions and returns 204:

```json
{
  "agentId": "operator-1",
  "actions": [
    {"type":"move", "x":450, "y":260},
    {"type":"click", "button":"left", "count":1},
    {"type":"text", "text":"Hello"},
    {"type":"key", "keys":["ctrl","L"]},
    {"type":"scroll", "direction":"down", "delta":3},
    {"type":"drag", "x":100, "y":100, "toX":500, "toY":320, "button":"left"},
    {"type":"button", "button":"left", "state":"down"},
    {"type":"button", "button":"left", "state":"up"},
    {"type":"hold_key", "key":"shift", "durationMs":500},
    {"type":"wait", "durationMs":250}
  ]
}
```

Key names are validated against an allowlist before anything runs: unknown
names return 422 instead of reaching xdotool, which silently ignores them.
Accept names are canonical X11 keysyms (`Return`, `Escape`, `BackSpace`,
`Up`, `F1`…`F24`, `KP_0`…`KP_9`, single characters like `L` or `5`), the
modifiers `ctrl`, `alt`, `shift`, `super` (any case), and LLM-friendly
aliases that resolve to keysyms: `enter`/`return`→`Return`, `esc`→`Escape`,
`backspace`→`BackSpace`, `delete`/`del`→`Delete`, `insert`/`ins`→`Insert`,
`tab`→`Tab`, `pgup`/`pageup`→`Prior`, `pgdn`/`pgdown`→`Next`, arrows
(`up`, `down`, `left`, `right`), `home`, `end`, `caps_lock`, `num_lock`,
`print`, and `f1`…`f24`. Inside a multi-key chord a single uppercase letter
folds to its base key: `["ctrl","L"]` acts as `ctrl+l`, not `ctrl+shift+l`;
express the shifted keysym explicitly as `["ctrl","shift","l"]`. A bare `L`
outside a chord keeps its keysym case.

Coordinates are absolute framebuffer pixels. Buttons are `left`, `middle`, or
`right`; click count is 1–3; text is 1–4096 characters; a chord has 1–5 simple
xdotool key names; scroll direction is `up`, `down`, `left`, or `right` and its
amount is 1–10. Wait and held-key duration are bounded.

The `computer` MCP service turns pointer moves into a capped, blocking path. It
uses a quintic smootherstep (a friction-like ease-in/ease-out curve), waits
24 ms between points, and awaits each move subprocess before continuing. Clicks
and scrolls with a target coordinate include the same path. Dragging is expanded
into a paced move, button-down, paced held move, and button-up sequence; the
generated batch remains within the 50-action limit. Human takeover cancels the
active subprocess and releases any held input.

The `computer` MCP `type` action sends at most 12 Unicode characters per
blocking delta, preferring whitespace boundaries so words are not split when
possible. Each delta is applied separately so a human takeover can stop between
deltas, while the controller's xdotool command emits each character with a
110 ms delay. Direct `/api/v1/input` text actions use that same per-character
delay but are not split by the HTTP API. ASCII text is delivered through
`xdotool type`; each run of non-ASCII characters is delivered through
`key U<hex>` keysyms, so the full Unicode range (accents, CJK, emoji) types
correctly into focused controls. MCP click and key actions append a
180 ms blocking settle pause so visible window and page transitions do not feel
like an instantaneous macro.

### Automatic AI showcase camera

The camera is part of `/api/v1/input`, not a separate agent action. After each
successful AI `move`, `click`, `button`, or `drag` action (not `scroll`), the
control runtime updates an activity-driven 200% camera around the resulting real
X pointer. Health returns the current camera state:

```json
{
  "zoom": 2.0,
  "pivot": {"x": 900, "y": 420},
  "display": {"width": 1440, "height": 900}
}
```

The control API emits the same payload as a public `showcase.camera` event. Web
observers follow it automatically with an interruptible 240 ms ease-out: a new
target continues from the camera's currently rendered position instead of
snapping or waiting for the previous move. The active zoom starts when
the desktop surface appears. A client taking human control switches immediately
to a 1:1 view before input is enabled, avoiding a temporary mismatch with noVNC's
unzoomed coordinates; one second of pointer inactivity eases back to 100%. Browsers
requesting reduced motion still follow every target but apply it without motion.
The AI's 1440×900 coordinates and the guest application are unchanged.

## Screen recording

Recording first captures the X11 framebuffer at 1:1 to a hidden MP4. On save, the
recorder plans a camera from the whole take, skips pauses, and renders the public MP4
under `/home/desktop/Downloads/recordings/` (created by the container entrypoint with
group-writable permissions for the control API). See
[Recording camera](ARCHITECTURE.md#recording-camera) for the rules. Saved files are
capped at 512 MiB. Rendering has a duration-proportional timeout, and dimensions that
cannot be encoded as `yuv420p` fail before capture begins.

A skipped pause is a still screen that ends with the agent's next action. Time in which
the app works is kept. Set `keepPauses` to keep every pause.

The capture and its timeline are kept for a while, so a take can be rendered again
without repeating it: the 3 newest saved takes, for at most 24 hours. The timeline holds
action kinds, times, positions, and window rectangles, never typed text. A render failure
never publishes the raw capture as the final video; that capture is kept until you
remove it and is reported by the recovery endpoints below.

- `GET /api/v1/recording` — bearer token; returns `{active, startedAtMs?,
  outputPath?, render?}`. `render` reports the post-stop showcase render job:
  `{status:"rendering"|"saved"|"failed", path, rawPath?, sizeBytes?,
  durationMs?, videoDurationMs?, skippedMs?, error?}`. `durationMs` is the captured
  time, `videoDurationMs` the length of the saved video, and `skippedMs` the pauses
  that were left out.
- `POST /api/v1/recording/start` — bearer token or human capability; starts capture.
- `POST /api/v1/recording/stop` — bearer token or human capability; optional body
  `{"keepPauses": true}`; stops capture and renders the video. Short takes that finish inside a
  short grace window return `{status:"saved", path, sizeBytes, durationMs}` as
  before; longer renders return `{status:"rendering", path, rawPath,
  durationMs}` and keep running in the background — poll `GET
  /api/v1/recording` until `render.status` is `saved` or `failed`. A repeated
  stop while a render runs returns the live render status instead of a
  conflict. A render that fails inside the grace window returns 503 and keeps
  the raw capture for recovery; one that fails later surfaces through
  `render.status:"failed"`.
- `POST /api/v1/recording/render` — bearer token or human capability; renders a kept
  take again and replaces its MP4. Optional body `{"name": "relay-….mp4",
  "keepPauses": true}`; without `name` it uses the newest kept take. Answers like
  `stop`. Returns 404 when the take is no longer kept and 409 while a capture or render
  is running.
- `POST /api/v1/recording/review` — bearer token or human capability; returns an
  `image/jpeg` with 3 to 15 evenly spaced frames of a saved recording and their times.
  Optional body `{"name": "relay-….mp4"}`; without `name` it uses the newest recording.
  Returns 404 when there is none.
- `POST /api/v1/recording/activity` — operator bearer token; body `{}`. Notes on the
  timeline that the agent just acted outside `/api/v1/input`. The MCP server sends it for
  `browser` tool calls. Returns 204, also when nothing is being recorded.
- `POST /api/v1/recording/discard` — bearer token or human capability; stops without
  saving and returns `{status:"discarded"}`. Returns 409 while a render is
  still running.
- `GET /api/v1/recording/recovery` — operator token or human capability; reports raw
  capture status without disturbing anything: `{rawPath, exists, sizeBytes,
  recordingActive, downloadPath}`. Use it after a `SAVE_RECORDING` 503 to find the
  retained `.relay-…source.mp4`. The same info is available as
  `POST /api/v1/recording/recovery` (body `{}`) for MCP clients.
- `GET /api/v1/recordings/{name}` — bearer token or human capability; streams one
  saved MP4 or raw source capture. `name` must match
  `relay-YYYYMMDD-HHMMSS.mp4` or `.relay-YYYYMMDD-HHMMSS.source.mp4`; anything else
  returns 422 and a missing file returns 404. The response is `video/mp4` with
  `Content-Disposition: attachment`.

Only one recording may be active at a time. Conflicts return 409.

## Terminals

The tmux bridge exposes bounded shell sessions for agents. Session names match
`^[A-Za-z0-9][A-Za-z0-9_-]{0,31}$`. Capture is limited to 200 lines and 64 KiB; input is
limited to 4 KiB per request.

- `GET /api/v1/terminals` — bearer token; lists active sessions.
- `POST /api/v1/terminals` — bearer token; body `{"name":"main","cwd":"/home/desktop"}`.
- `GET /api/v1/terminals/{name}/capture` — bearer token; returns recent pane output.
- `POST /api/v1/terminals/{name}/input` — bearer token; body
  `{"text":"ls\n","enter":true}`. `enter` defaults to `true`; an empty `text`
  with `enter` presses Enter alone. A session that does not exist (or a
  stopped tmux server) returns 404.
- `POST /api/v1/terminals/{name}/destroy` — bearer token; closes the session.

In the container, terminal shells run as the `desktop` user with access to the
X11 display and session D-Bus, so programs started from a shell can open GUI
windows. `cwd` must resolve to the desktop home directory or a descendant.
The desktop user can write to `~/workspace` but cannot directly read the
control token files or connect to the installer socket. This separation protects
against ordinary mistakes, not a hard security boundary. In native mode, shells
run as the host user. Prefer `POST /api/v1/apps/open` (or the MCP `computer`
`open_url` action) for browser windows with canonical placement.

## Disk cleanup

- `GET /api/v1/storage` — operator bearer token or human capability; returns
  the last completed scan: `{freeBytes, totalBytes, warnings, autoEnabled,
  scannedAt, categories, workspace, busy, job}`. `categories` maps each
  measured root (`scratch`, `temp`, `cache`, `toolchains`, `downloads`,
  `artifacts`, `screenshots`, `recordings`, `workspace`) to `{bytes, complete}`;
  `workspace` adds `{largest, duplicates}` project summaries. This call
  never scans the filesystem — it reads the adapter's cached report.
- `POST /api/v1/storage` — operator bearer token or human capability; body
  `{"action":"preview"}` or `{"action":"run"}`. Any other action (including
  `status` or a missing action) is a 422 validation error; use GET for
  status. A successful POST returns 202 with the reserved job
  `{id, action, state:"running", startedAt}`; the job then completes or
  fails asynchronously and is observed through the next GET, whose `job`
  field carries `state`, `candidates` (bounded list plus `candidateCount`),
  `freedBytes`, `skipped` counters, `evictions`, `warnings`, and `message`.
  Job IDs are scoped to the running adapter and are not durable: a service
  restart drops the in-memory job and the next scan starts fresh — an
  interrupted `run` is never replayed. Only one cleanup job runs at a time;
  a second POST while one is active (manual or scheduled) returns 409
  `STORAGE_BUSY`. An unreachable session adapter returns 503.

`GET /api/v1/health` embeds a short `storage` object
(`{freeBytes, totalBytes, warnings}` or `{"status":"unavailable"}`) from the
same cheap summary, and `/metrics` publishes `relay_storage_free_bytes` and
`relay_storage_total_bytes` gauges when the summary is available. Neither
path ever triggers a filesystem scan.

The computer MCP `storage` tool mirrors this contract: `action` accepts
`status` (default), `preview`, or `run` and returns the same JSON documents.

## Applications

- `POST /api/v1/apps/open` — bearer token; body `{"url":"http://127.0.0.1:8077"}`.
  Opens the URL inside the human's desktop session (the `desktop` account,
  shared `/home/desktop/.config/chromium` profile, and the Chromium flags
  every container browser launch sources from `/etc/chromium.d/relay`). The
  request is forwarded to the UID-1000 session adapter on
  `/run/relay-access/a11y.sock`. When a visible Chromium window already
  exists, the URL opens as a tab in the frontmost one; otherwise a new window
  is spawned. Either way the window is then moved to the canonical showcase
  rect (170,60, 1100×760) and raised, so coordinate-targeted input stays
  deterministic across calls. Only `http` and `https` URLs without embedded
  credentials are accepted (422 otherwise). A browser process that exits
  nonzero reports 503 with its exit code and the last useful line of browser
  output. A launch that produces no window within ten seconds also reports
  503. Browser output is appended to `/tmp/relay-chromium.log` inside the
  container. On success the response is
  `{"url":..., "windowId":..., "title":..., "focused":...}`.

## Computer MCP

Coddy connects to `http://127.0.0.1:8090/mcp` inside the desktop container using
stateless Streamable HTTP. The loopback endpoint does not require a separate MCP
credential. The server exposes:

- `computer` with actions `screenshot`, `mouse_move`, `left_click`,
  `right_click`, `middle_click`, `double_click`, `triple_click`,
  `left_click_drag`, `left_mouse_down`, `left_mouse_up`, `cursor_position`,
  `type`, `key`, `hold_key`, `scroll`, `wait`, `wait_for_idle`, `open_url`,
  and `release_control`. `open_url` takes a `url` string and behaves like
  `POST /api/v1/apps/open` — the URL opens in the desktop's canonical
  Chromium window, which is restored to the showcase rect and raised. The `screenshot` action accepts an optional `save_path`
  (absolute `.png` path or bare filename). Bare filenames are written under
  `/tmp/relay-screenshots/` inside the container; absolute paths must stay under
  the relay screenshots dir, the recordings dir, `/tmp`, `/home/desktop`, or
  `/var/lib/relay`. The response text then includes the saved path and
  timestamp. `wait_for_idle` polls the control lease until no agent or human
  holds it (default 30 s, max 120 s; pass it as `duration`);
- `desktop_info` — one-call snapshot combining runtime status (including the
  browser launch state), recording state, showcase camera, and cursor
  position; make it the first call. `workingRules` is a short digest of the
  `virtual-desktop` skill, for clients that do not load the skill by themselves;
- `ui_inspect`, returning the bounded AT-SPI JSON snapshot;
- `record_screen` with modes `START_RECORDING`, `SAVE_RECORDING`,
  `DISCARD_RECORDING`, `RENDER_STATUS`, `REVIEW`, `RENDER_AGAIN`, and `RECOVERY`. `SAVE_RECORDING`
  stops capture immediately and waits a bounded time for the render; on
  multi-minute takes that outlive the wait it answers with a `rendering`
  status instead of blocking until client timeouts — keep polling
  `RENDER_STATUS` until it reports `saved` (with `path` and `sizeBytes`) or
  `failed`. `RENDER_AGAIN` renders a kept take again; `name` selects it and defaults to
  the newest. `REVIEW` returns a picture with frames of a saved recording. `SAVE_RECORDING` and `RENDER_AGAIN` accept `keep_pauses`. `RECOVERY` reports the retained raw capture (`rawPath`,
  `sizeBytes`, `recordingActive`, `downloadPath`) after a failed render
  without disturbing anything;
- `terminal` with actions `list`, `create`, `capture`, `send`, and `destroy`;
- `storage` with `action` `status` (default), `preview`, or `run` — disk usage
  categories plus age-based cleanup preview or an explicit cleanup run, see
  [Disk cleanup](#disk-cleanup).

### Playwright browser automation

Coddy also connects to the headed Playwright MCP server through the
admission proxy at `http://127.0.0.1:8090/playwright/mcp` inside the
container (external agents use `http://127.0.0.1:8091/playwright/mcp` with
the MCP bearer token). The proxy forwards Streamable HTTP to the pinned
Playwright MCP upstream on `127.0.0.1:8931`, which attaches over CDP to the
visible `/usr/bin/chromium` on `127.0.0.1:9222` — the same browser
`apps/open` and the desktop launcher drive, with the persistent
`/home/desktop/.config/chromium` profile. The first browser tool call on a
cold desktop launches the shared browser through the normal `apps/open`
path, so Playwright and desktop actions always address one visible session.
While a human (or another agent) holds the control lease, the admission
gate refuses new browser requests with a JSON-RPC error; operations
already handed to Chromium may still finish, and protocol discovery
(`initialize`, `tools/list`, `ping`) stays available. The DevTools
endpoint (`127.0.0.1:9222`) and the Playwright upstream
(`127.0.0.1:8931`) bind to container loopback only — raw CDP and direct
Playwright access are never published. Use Playwright tools
for DOM, console, network, and browser debugging; use `relay__computer` for
the OS desktop, window manager, pointer, keyboard, and non-browser
surfaces. Both surfaces address the same visible browser session.

### External agents

Agents outside the desktop container reach the same server through a second,
token-authenticated listener published by Compose at `http://127.0.0.1:8091/mcp`.
It uses the same stateless Streamable HTTP transport and accepts a bearer token:

```http
POST /mcp HTTP/1.1
Authorization: Bearer <MCP_AUTH_TOKEN>
```

Requests without a valid token return 401 with the standard error envelope. The
token comes from `MCP_AUTH_TOKEN` in `.env` and must contain at least 16
characters; the container refuses to start the external listener otherwise. The
internal loopback listener stays token-free so the pinned Coddy configuration
keeps working unchanged.

The same external listener also serves the Playwright admission proxy at
`POST /playwright/mcp` behind the same bearer token and the same control-lease
gating described above.

Recorded MP4s are not returned through MCP; external agents download rendered
MP4s or retained raw `.source.mp4` captures from
`GET /api/v1/recordings/{name}` on the shared origin using the operator token
(`CONTROL_TOKEN`) after `record_screen` reports the saved path or `RECOVERY`
reports a `downloadPath`.

Screenshots travel inside the MCP `computer` result as an `image` content
block carrying the raw, unzoomed 1440x900 framebuffer (the observer camera and the
recording camera never affect it). MCP clients that
cannot render image content can instead call `screenshot` with a bare
`save_path` filename and then fetch `GET /api/v1/screenshots/{name}` — the
same path is exposed on the external MCP listener itself and accepts the MCP
bearer token, or on the shared origin (`CONTROL_TOKEN`).

Example client config for an external agent:

```json
{
  "mcpServers": {
    "relay": {
      "type": "http",
      "url": "http://127.0.0.1:8091/mcp",
      "headers": { "Authorization": "Bearer <MCP_AUTH_TOKEN>" }
    },
    "playwright": {
      "type": "http",
      "url": "http://127.0.0.1:8091/playwright/mcp",
      "headers": { "Authorization": "Bearer <MCP_AUTH_TOKEN>" }
    }
  }
}
```

Screenshot results contain a real MCP `image` content block. Pointer-targeted
actions accept `[x,y]` in the 1440×900 framebuffer, or omit `coordinate` to act
at the current pointer, and automatically obtain an agent lease. `coordinate`
and `start_coordinate` are declared as plain JSON arrays (`{"type":"array"}`)
in the tool schema — not a nullable union — because some clients serialize
union-typed arrays ambiguously. The server additionally tolerates the
object-wrapped forms those clients emit (`{"item":[x,y]}`, nested `item`
wrappers, `{"x":..,"y":..}`, and numeric strings) and normalizes them to
`[x,y]`; callers should still send the plain array. `wait` is an
input action on the live lease so human takeover can cancel it. A live human
lease is never preempted and surfaces as a tool error.

The control runtime automatically applies the AI showcase camera for web observers and
plans the camera of saved recordings. Coddy only chooses normal `computer` actions;
camera zoom and follow behavior never enter the model's tool-selection loop and
do not change the MCP framebuffer coordinate contract.

## Browser-to-Coddy gateway

The browser uses `/agent-api/`, which is not a generic reverse proxy. It requires
`X-Human-Control-Token`, injects the private Coddy bearer token server-side, limits
POST bodies to 256 KiB, and allowlists only model discovery, streamed responses,
session messages, permission decisions, and cancellation. Coddy configuration and
workspace/admin routes are unreachable through this origin.

`POST /v1/responses` and every session-specific route also require a valid
`X-Coddy-Session-ID` matching `sess_[0-9a-f]{16,64}`; a path session ID must match
the header exactly. Upstream responses are capped at 16 MiB and streamed using
available HTTP chunks so small SSE events are flushed immediately. The web client
applies tighter 8 MiB stream, 256 KiB event/text, 200 transcript-item, and 20 queued
permission limits.

## Runtime installs

Inside the desktop, use `relay-install` (run `relay-install --help`). It picks the
route, waits for other installs, and prints a short result. Over HTTP, the same
broker accepts one plan at a time and needs no approval:

```http
POST /api/v1/installs
Authorization: Bearer <operator token>
Content-Type: application/json

{"plan":{"kind":"apt","packages":["jq"]}}
```

| Plan | Effect |
| --- | --- |
| `{"kind":"apt","packages":["jq","tree"]}` | Installs 1 to 20 packages from the enabled repositories |
| `{"kind":"deb","path":"/home/desktop/Downloads/demo.deb"}` | Installs a regular `.deb` file inside `/home/desktop` |
| `{"kind":"repo","name":"postgresql"}` | Enables an [extrepo](https://extrepo-team.pages.debian.net/) repository with its signing key |

```json
{
  "status": "installed",
  "plan": {"kind": "apt", "packages": ["jq"]},
  "versions": {"jq": "1.6-2.1"},
  "diskUsed": "1.1 MB",
  "seconds": 4.2,
  "log": "/var/log/relay-install/apt.log"
}
```

`status` is `unchanged` when there was nothing to do. An invalid or unknown name
returns 422, and for an unknown package the message lists close matches. The broker
accepts no shell command, URL, or path outside the desktop home. Package lists
refresh at most once an hour, and again after a repository is enabled. An install
may take several minutes; the client timeout is 920 seconds.

Languages are not available on this route, because mise runs as the desktop user.
Use `relay-install` in a terminal session.

Each install emits `install.completed` or `install.failed` in the event log,
including installs started with `relay-install`.

## Streaming backends

The default browser canvas uses noVNC over websockify. Set `RELAY_STREAMING=selkies`
in the container environment to prefer Selkies WebRTC instead. Build with
`INSTALL_SELKIES=true` to include the optional Selkies package. When Selkies is
active, health reports `"streaming":{"backend":"selkies","selkiesPath":"/selkies/"}` and
nginx proxies `/selkies/` to the local Selkies listener. The web shell embeds that
path when the backend is Selkies; default builds keep noVNC over websockify.

## Errors

Errors have a stable envelope:

```json
{"error":{"code":"CONTROL_CONFLICT","message":"a human currently controls the desktop"}}
```

Expected statuses are 400 malformed JSON, 401 missing/invalid bearer token, 403
missing/invalid human capability, 404 unknown route or missing terminal
session, 409 lease conflict, 413 oversized
body, 422 validation failure, and 503 failed desktop dependency. Internal exception
details are not returned.
