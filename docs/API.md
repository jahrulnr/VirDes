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

When no `VNC_PASSWORD` is set, the desktop makes a random one at each start, and the page reads it from `GET /api/v1/session`:

| Status | Body | When |
| --- | --- | --- |
| 200 | `{"humanToken":"…"}` | No password is set and the request comes from a person at this computer: it arrives through the published port, `Host` is `localhost`, `127.0.0.1`, or `[::1]`, and `Origin` is absent or equals `Host`. |
| 404 | `SESSION_NEEDS_PASSWORD` | A password is set. |
| 403 | `SESSION_REFUSED` | No password is set, but the request does not meet the rule above. Programs inside the desktop and other containers get this. |

## Health and lease

- `GET /api/v1/health` — status, version and source revision (`dev` and `null` for a
  build from source), uptime, display dimensions with `display.orientation` and
  `display.revision`, `display.ready` once the desktop is
  drawn after a start, current lease, recording
  state, streaming backend (`vnc`), last observed desktop browser
  launch state, storage free/total summary, AI showcase zoom state, the active
  `profile`, and
  `handoff.idleLimitSeconds`, the time a viewer keeps control without input
  (`0` means no limit); public. `idle` is `{seconds, stopAfterSeconds}`: the time since the
  last use, and the limit of `VIRDES_IDLE_STOP_SECONDS` or `null`. At the limit the
  container stops itself with exit code 0. Every request with a valid token is a use,
  whatever it asks; it stays at 0 while somebody has control, a request for a person is
  open, or a recording runs or renders. Read it without a token to leave it as it is.
- `GET /api/v1/events` — recent control and lifecycle events; public.
- `GET /api/v1/events/stream` — Server-Sent Events stream of the same event log; public.
- `GET /metrics` — Prometheus text exposition of the VirDes counters; public.
- `GET /api/v1/control` — current lease; public.
- `POST /api/v1/control/agent/{claim|heartbeat|release}` — body
  `{"agentId":"operator-1"}`; bearer token required.
- `POST /api/v1/control/human/{claim|heartbeat|release}` — body
  `{"sessionId":"browser-uuid"}`; human header required.

A lease response is:

```json
{"owner":"agent","ownerId":"operator-1","expiresInMs":11998,"takeovers":0}
```

`takeovers` counts how often a person took control since the desktop started.

`browser.status` in the health document is the session adapter's last observed
`open_url` outcome: `unknown` before any validated launch attempt, `ready`
after the last launch succeeded, `failed` after the last validated launch
failed, and `unavailable` when the adapter cannot answer within 0.5 s. It is a
last-observed state, not a live probe, carries no log content, and never
changes the health HTTP status — a failed browser does not make the container
unhealthy because the rest of the desktop remains usable.

Human claim always preempts, unless a person has
[locked it](#how-a-person-takes-control). Agent conflicts and input after preemption return 409.
If takeover occurs while a batch is already running, the controller cancels the
current xdotool process, releases every key and pointer button that X still
reports as pressed, and re-checks the lease before every remaining action. The
release finishes before the claim returns, so a key the agent was typing does not
repeat into the human's window. A claim while a human already has control leaves
pressed keys alone. The interrupted agent request also returns 409.

### Ask a person to take over

The agent can ask for a takeover with a short reason. There is one request at a time:
`pending` → `taken` → `handed_back`, or `pending` → `declined` or `expired`. The last
request stays readable after it ended.

- `POST /api/v1/handoff` — bearer token; body `{"agentId":"operator-1","reason":"Please
  sign in to the shop"}`. The reason is one line of plain text, at most 300 characters.
  Releases the agent's lease and opens the request. The same reason again returns the open
  request; another reason returns 409. When a person already has control, the request
  starts as `taken`.
- `GET /api/v1/handoff` — bearer token or human capability; returns `{status, id?, reason?,
  expiresInMs?, note?}`, `{"status":"none"}` before the first request. A host application
  can read this to show its own prompt.
- `POST /api/v1/handoff/decline` — human header; body `{"id":"…"}`. Returns 409 when the
  request is no longer pending.

A human claim takes the request. The human `release` accepts an optional `note` (at most
500 characters) for the agent. When the page is closed instead, the request is handed back
without a note once the lease runs out. A request that nobody takes expires after 15
minutes. Health reports only the status, as `handoff.request`; the reason is not public.
The events are `handoff.requested` and `handoff.declined`.

### How a person takes control

`POST /api/v1/takeover` with `{"takeover": "button"}`, `"click"`, or `"locked"` sets it for
every viewer. It needs the human capability, so an agent cannot lock a person out. Health
reports it as `takeover`, and a public `takeover.changed` event follows.

- `button`, the default: with **Take control** or `T`.
- `click`: also with a click anywhere on the screen. That click does not reach the desktop,
  and neither does the second one of a double click.
- `locked`: not at all, for a demo that nobody should disturb. A claim returns 409
  `CONTROL_LOCKED`, and locking ends the control that a person has. **Unlock control** on
  the page, or this route, ends it. A request from `ask_human` waits for that.

The choice lasts until the container restarts; `VIRDES_TAKEOVER` sets the one it starts with.

### Private while a person has control

From a human claim until the lease is released or expires, a caller with the operator
or MCP token can neither see the desktop nor act on it, so a person can type a password.

- Looking returns 409 with code `OBSERVATION_PAUSED`: `/screenshot`, `/screenshot/save`,
  `/accessibility`, `/ui/observe`, `/ui/resolve`, `/cursor`, `/terminals/{name}/capture`,
  and `/recording/start`. A look that was already running is discarded, also when the
  person has released control again in the meantime.
- Acting returns 409 with code `CONTROL_CONFLICT`: `/input`, `/apps/open`, creating a
  terminal session, and terminal input. Commands that already run go on.
- Browser tools are refused, and the result of a browser call that was running is
  withheld. Afterwards the browser's network and console logs stay unreadable until the
  agent loads a page with `browser_navigate`, because a login the person did is in them.
  Playwright traces and videos are not available: they would run on through a takeover.
- A running recording pauses, and no frame of the takeover is captured. The video holds a
  still frame there, which is left out like any other pause. Only a recording that the
  person started while they had control goes on. `recording.paused` in the health
  document and the events `recording.paused` and `recording.resumed` report this.
- Health, the lease, events, recording state, and saved files stay readable. The live
  view of the person is not affected.

The desktop browser does not offer to save passwords, because the agent uses the same
browser. You can turn that on in its settings.

After release the agent sees whatever is still on the screen, so close anything private
first. Text that the person pasted from their own computer is taken out of the desktop
clipboard; text they copied inside the desktop stays there. This keeps a cooperative agent from seeing a
takeover; it does not contain a program that the agent started in the desktop before it.

### Screen orientation

`POST /api/v1/display` with `{"orientation":"portrait"}` or `"landscape"` turns the screen without a restart and answers `{width, height, orientation, revision}`. A person sends `sessionId` with the human capability; an agent sends `agentId` with the operator token and gets the agent lease. Application windows are moved inside the new screen. A portrait recording has no camera zoom. The orientation is not kept across a container restart.

| Status | Code | When |
|---|---|---|
| 409 | `AGENT_ACTIVE` | a person asks while the agent holds control |
| 409 | `CONTROL_HELD` | another person has control |
| 409 | `RECORDING_ACTIVE` | a recording runs or renders |
| 503 | `DEPENDENCY_UNAVAILABLE` | this display cannot rotate, for example in native mode |
| 422 | `VALIDATION_ERROR` | the orientation is missing or not `portrait`/`landscape` |

## Observe

- `GET /api/v1/screenshot` — bearer token; returns `image/png` in the size of the screen, 1280x720 by default.
- `POST /api/v1/screenshot/save` — bearer token or human capability; body
  `{"path":"/tmp/shot.png"}` (absolute) or `{"path":"step.png"}` (a file
  name of letters, digits, dots, dashes, and underscores, written under
  `/home/desktop/Downloads/screenshots/`). Absolute paths must end in `.png` and stay under the screenshots folder, the recordings dir,
  `/tmp`, `/home/desktop`, or `/var/lib/virdes`. Captures a fresh frame and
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

- `POST /api/v1/ui/observe` — bearer token; optional body `{"window":"active"}` or part of
  a title. Returns `{snapshot, truncated, windows:[{title, app, active, bounds,
  elements:[{ref?, depth, role, name, value?, states, bounds}]}]}`. It lists what is
  visible: controls, which carry a `ref`, and named text such as headings. The window in
  front comes first. At most 250 elements, 5000 visited nodes, and 5 seconds; `truncated`
  says when a limit was reached. Password text is never returned. An unknown window
  answers 422 with the open titles.
- `POST /api/v1/ui/resolve` — bearer token; body `{"ref":"s412e7"}`. Checks the element
  against the live desktop and returns `{ref, role, name, x, y, bounds, moved}`, where
  `x`,`y` is the centre of its visible part. An element that only moved is accepted at its
  new place, with `moved: true`. It answers 410 `OBSERVE_AGAIN` when the ref belongs to an
  older observation, or when the element is gone, renamed, hidden, disabled, or covered by
  another window or an open menu. Only the refs of the last observation are kept.

  The check happens before the pointer starts to move, so a change during that half
  second is not noticed.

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
amount is 1–10. Wait and held-key duration are bounded. With the optional
`displayRevision`, the batch is refused with 409 `DISPLAY_CHANGED` when the
screen was turned since that revision.

The `computer` MCP service turns pointer moves into a capped, blocking path. It
uses a quintic smootherstep (a friction-like ease-in/ease-out curve), waits
between points, and awaits each move subprocess before continuing. Clicks
and scrolls with a target coordinate include the same path. Dragging is expanded
into a paced move, button-down, paced held move, and button-up sequence; the
generated batch remains within the 50-action limit. Human takeover cancels the
active subprocess and releases any held input.

The `computer` MCP `type` action sends the text in blocking deltas, preferring whitespace boundaries so words are not split when
possible. Each delta is applied separately so a human takeover can stop between
deltas. A `text` action of `/api/v1/input` accepts `delayMs` (1 to 200), the time for one
character. Without it the pace of the active [profile](#profiles) applies. The HTTP API
does not split text. ASCII text is delivered through
`xdotool type`; each run of non-ASCII characters is delivered through
`key U<hex>` keysyms, so the full Unicode range (accents, CJK, emoji) types
correctly into focused controls. MCP click and key actions append a
short blocking settle pause, so a window or page can react before the next action.

### Profiles

- `GET /api/v1/profile` — `{profile, profiles, pace}`; public. `pace` is what applies now:
  `characterMs`, `textMaxMs`, `textChunk`, `settleMs`, `moveSteps`, and `moveDelayMs`.
- `POST /api/v1/profile` — `{"profile": "dev"}` or `"demo"`; human capability, so the agent
  cannot switch. The open browser window moves to its place in that profile, and a public
  `profile.changed` event follows. The choice lasts until the container restarts;
  `VIRDES_PROFILE` sets the one it starts with.

While a recording runs, `pace` is that of `demo` in both profiles. The selected profile,
its view, and its browser window stay as they are. A text is never typed for longer than
`textMaxMs`, one minute: a long one goes faster. All values live in
`desktop/control/profiles.py`.

Coordinates mean the same in both profiles.

### Automatic AI showcase camera

The camera works in the `demo` profile only. In `dev` the zoom stays 1.0.

It is part of `/api/v1/input`, not a separate agent action. After each
successful AI `move`, `click`, `button`, or `drag` action (not `scroll`), the
control runtime updates an activity-driven 200% camera around the resulting real
X pointer. Health returns the current camera state:

```json
{
  "zoom": 2.0,
  "pivot": {"x": 900, "y": 420},
  "display": {"width": 1280, "height": 720, "orientation": "landscape", "revision": 0}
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
The AI's coordinates and the guest application are unchanged.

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
  take again and replaces its MP4. Optional body `{"name": "virdes-….mp4",
  "keepPauses": true}`; without `name` it uses the newest kept take. Answers like
  `stop`. Returns 404 when the take is no longer kept and 409 while a capture or render
  is running.
- `POST /api/v1/recording/review` — bearer token or human capability; returns an
  `image/jpeg` with 3 to 15 evenly spaced frames of a saved recording and their times.
  Optional body `{"name": "virdes-….mp4"}`; without `name` it uses the newest recording.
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
  retained `.virdes-…source.mp4`. The same info is available as
  `POST /api/v1/recording/recovery` (body `{}`) for MCP clients.
- `GET /api/v1/recordings/{name}` — bearer token or human capability; streams one
  saved MP4 or raw source capture. `name` must match
  `virdes-YYYYMMDD-HHMMSS.mp4` or `.virdes-YYYYMMDD-HHMMSS.source.mp4`; anything else
  returns 422 and a missing file returns 404. The response is `video/mp4` with
  `Content-Disposition: attachment`. A `Range` header with one byte range gets a 206
  answer, so a player can seek; a range outside the file gets 416.

Only one recording may be active at a time. Conflicts return 409.

## Evidence

Saved recordings and screenshots are the evidence of a session. They stay in
`/home/desktop/Downloads/recordings` and `/home/desktop/Downloads/screenshots`, so they
survive `docker compose restart`. Recreating the container removes them unless the home
is persistent.

- `GET /api/v1/evidence` — bearer token or human capability; the 50 newest files, newest
  first: `{files: [{name, type, sizeBytes, createdAt, downloadPath}], total, totalBytes,
  limitBytes, render?}`. `render` is the status of the last render, with `error` when it
  failed.
- `POST /api/v1/evidence/link` — bearer token or human capability; body
  `{"name": "virdes-….mp4"}`; returns `{url, expiresInSeconds}` for a video or image element,
  which cannot send a token. An unknown name returns 404.
- `GET /api/v1/evidence/files/{ticket}` — no token; the unguessable ticket in the URL is
  the permission. It opens one file and returns 404 when it has expired.

When all files together pass `VIRDES_EVIDENCE_MAX_MB` (default 4096, `0` for no limit), the
oldest are removed after the next save. The newest recording, the newest screenshot, a
recording that is still rendering, and raw captures always stay. Each removal is an
`evidence.pruned` event.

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
same cheap summary, and `/metrics` publishes `virdes_storage_free_bytes` and
`virdes_storage_total_bytes` gauges when the summary is available. Neither
path ever triggers a filesystem scan.

The computer MCP `storage` tool mirrors this contract: `action` accepts
`status` (default), `preview`, or `run` and returns the same JSON documents.

## Applications

- `POST /api/v1/apps/open` — bearer token; body `{"url":"http://127.0.0.1:8077"}`.
  Opens the URL inside the human's desktop session (the `desktop` account,
  shared `/home/desktop/.config/chromium` profile, and the Chromium flags
  every container browser launch sources from `/etc/chromium.d/virdes`). The
  request is forwarded to the UID-1000 session adapter on
  `/run/virdes-access/a11y.sock`. When a visible Chromium window already
  exists, the URL opens as a tab in the frontmost one; otherwise a new window
  is spawned. Either way the window is then moved to the place that the active
  [profile](#profiles) gives it and raised, so coordinate-targeted input stays
  deterministic across calls. Only `http` and `https` URLs without embedded
  credentials are accepted (422 otherwise). A browser process that exits
  nonzero reports 503 with its exit code and the last useful line of browser
  output. A launch that produces no window within ten seconds also reports
  503. Browser output is appended to `/tmp/virdes-chromium.log` inside the
  container. On success the response is
  `{"url":..., "windowId":..., "title":..., "focused":...}`.

## Computer MCP

External agents connect to `http://127.0.0.1:8091/mcp` (published by Compose)
using stateless Streamable HTTP and a bearer token:

```http
POST /mcp HTTP/1.1
Authorization: Bearer <MCP_AUTH_TOKEN>
```

Requests without a valid token return 401. The token comes from
`MCP_AUTH_TOKEN` in `.env` and must contain at least 16 characters; the
container refuses to start the listener otherwise. The loopback listener on
`127.0.0.1:8090` serves only `GET /healthz` for the container healthcheck —
`/mcp`, `/playwright/mcp`, and screenshot downloads answer 404 there. The
server exposes:

- `computer` with actions `screenshot`, `mouse_move`, `left_click`,
  `right_click`, `middle_click`, `double_click`, `triple_click`,
  `left_click_drag`, `left_mouse_down`, `left_mouse_up`, `cursor_position`,
  `type`, `key`, `hold_key`, `scroll`, `wait`, `wait_for_idle`, `open_url`,
  and `release_control`. `open_url` takes a `url` string and behaves like
  `POST /api/v1/apps/open` — the URL opens in the desktop's canonical
  Chromium window, which is moved to its place in the active profile and raised. The `screenshot` action accepts an optional `save_path`
  (absolute `.png` path or bare filename). Bare filenames are written under
  `/home/desktop/Downloads/screenshots/`; absolute paths must stay under
  the screenshots folder, the recordings dir, `/tmp`, `/home/desktop`, or
  `/var/lib/virdes`. The response text then includes the saved path and
  timestamp. `wait_for_idle` polls the control lease until no agent or human
  holds it (default 30 s, max 110 s; pass it as `duration`). `actions` runs
  several steps in one call; see [Action lists](#action-lists);
- `desktop_info` — one-call snapshot combining runtime status (including the
  browser launch state), recording state, showcase camera, and cursor
  position; make it the first call. `workingRules` is a short digest of the
  `virtual-desktop` skill, for clients that do not load the skill by themselves;
- `ui_inspect` returns the visible windows and their elements as text, plus a screenshot
  taken right after. Options: `window` (`"active"` or part of a title) and `screenshot`
  (default true). `computer` accepts the refs as `ref`, or `start_ref` for the start of a
  drag, in place of a coordinate; `type` with a `ref` clicks the element first. In an
  action list every ref is checked before the list starts, and again when its step runs;
- `record_screen` with modes `START_RECORDING`, `SAVE_RECORDING`,
  `DISCARD_RECORDING`, `RENDER_STATUS`, `LIST`, `REVIEW`, `RENDER_AGAIN`, and `RECOVERY`. `SAVE_RECORDING`
  stops capture immediately and waits a bounded time for the render; on
  multi-minute takes that outlive the wait it answers with a `rendering`
  status instead of blocking until client timeouts — keep polling
  `RENDER_STATUS` until it reports `saved` (with `path`, `downloadPath`, and
  `sizeBytes`) or `failed`. `LIST` returns the [evidence](#evidence) listing. `RENDER_AGAIN` renders a kept take again; `name` selects it and defaults to
  the newest. `REVIEW` returns a picture with frames of a saved recording. `SAVE_RECORDING` and `RENDER_AGAIN` accept `keep_pauses`. `RECOVERY` reports the retained raw capture (`rawPath`,
  `sizeBytes`, `recordingActive`, `downloadPath`) after a failed render
  without disturbing anything;
- `ask_human` asks the person at the desktop to take over: `reason`, and `wait_seconds` (0 to
  110, default 45) for how long the call waits for the outcome. Without a reason it keeps
  waiting for the open request. See [Ask a person to take over](#ask-a-person-to-take-over);
- `terminal` with actions `list`, `create`, `capture`, `send`, and `destroy`;
- `storage` with `action` `status` (default), `preview`, or `run` — disk usage
  categories plus age-based cleanup preview or an explicit cleanup run, see
  [Disk cleanup](#disk-cleanup).

### Playwright browser automation

Agents connect to the headed Playwright MCP server through the admission
proxy at `http://127.0.0.1:8091/playwright/mcp` with the same bearer token.
The proxy forwards Streamable HTTP to the pinned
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
for DOM, console, network, and browser debugging; use `virdes__computer` for
the OS desktop, window manager, pointer, keyboard, and non-browser
surfaces. Both surfaces address the same visible browser session.

The same listener also serves the Playwright admission proxy at
`POST /playwright/mcp` behind the same bearer token and the same
control-lease gating described above.

Files are not returned through MCP. An agent downloads them from the same address as the
MCP server, with the same bearer token. The listener serves three read-only routes for
this, and streams them from the control API:

- `GET /api/v1/evidence`
- `GET /api/v1/recordings/{name}`
- `GET /api/v1/screenshots/{name}`

```bash
curl -OJ -H "Authorization: Bearer $MCP_AUTH_TOKEN" \
  http://127.0.0.1:8091/api/v1/recordings/virdes-20261225-090000.mp4
```

`record_screen` returns the path of each file as `downloadPath`. A download may take up to
one hour. See [Evidence](#evidence) for the formats and the size limit.

Screenshots also travel inside the MCP `computer` result as an `image` content block with
the raw, unzoomed framebuffer (the observer camera and the recording camera never
affect it). A client that cannot show image content can pass `save_path: "name.png"` to
`screenshot` and download the file.

#### Action lists

`computer` takes either `action` for one step or `actions` for 1 to 60 steps:

```json
{
  "actions": [
    {"action": "left_click", "coordinate": [420, 310]},
    {"action": "type", "text": "Ada Lovelace"},
    {"action": "key", "key": "Tab"},
    {"action": "type", "text": "ada@example.com"}
  ],
  "settle_ms": 500,
  "screenshot": true
}
```

- Each step has the same fields as a single action. The pointer, keyboard, `scroll`, and
  `wait` actions are allowed. `screenshot`, `cursor_position`, `wait_for_idle`,
  `open_url`, and `release_control` are not.
- The whole list is checked first: field values, key names, coordinates against the
  screen size, and the estimated time, at most 90 seconds. When a check fails, nothing
  runs.
- Steps run in order and stop at the first failure. The result is then marked as an
  error, names the step that failed and the ones that ran, and still shows the screen.
- The list runs under one control lease. When a human takes control, it stops, held keys
  and buttons are released, and it does not resume, even if control is handed back
  between two steps. This result has no screenshot.
- `settle_ms` (0 to 5000, default 500) is the pause before the final screenshot.
  `screenshot: false` leaves the picture out.

Example client config for an agent:

```json
{
  "mcpServers": {
    "virdes": {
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
actions accept `[x,y]` in framebuffer pixels, or omit `coordinate` to act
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
plans the camera of saved recordings. The agent only chooses normal `computer` actions;
camera zoom and follow behavior never enter the model's tool-selection loop and
do not change the MCP framebuffer coordinate contract.

## Embedding the screen

`/embed` shows the desktop inside a page of another application: the screen, who has
control, **Take control**, **Release control**, and the agent's request for help. It has
no tools. Set the origins that may frame it, and use exact ones:

```bash
VIRDES_EMBED_ORIGINS="https://app.example.com http://127.0.0.1:5173"
```

Without a value only VirDes's own origin may. Paths and wildcards are refused at startup.
Every other page of VirDes stays closed to frames.

### Sign-in

Without a `VNC_PASSWORD` the frame signs itself in and needs no ticket; see above. With
one, the person is not asked for it: the server of the host, which knows the VNC password,
gets a ticket, and the host page hands it to the frame.

- `POST /api/v1/embed/tickets` — human capability, body `{}`; returns
  `{ticket, expiresInSeconds}`. A ticket works once, within 60 seconds. The operator token
  cannot create one.
- `POST /api/v1/embed/session` — `{ticket}`; for the frame only. Returns `{humanToken}`,
  or 403 `TICKET_REFUSED`.
- `GET /api/v1/embed` — `{version, origins}`; public.

Call the first route from the server, never from the page: it needs the password, and
VirDes sends no CORS headers. Do not put a ticket in the path or the query of a URL.

The normal page `/` accepts a ticket too, as `/#ticket=…`, and removes it from the address
before it uses it. The part behind `#` is not sent to a server. The
[launcher](LAUNCHER.md) opens the user's own browser this way.

### Messages

All messages are objects with `virdes: 1`, sent with `postMessage`. Check `event.origin`
and `event.source` in the host page, and give VirDes's origin as the target. The frame does
the same check: it hears only its parent window at a listed origin.

From the frame:

| Message | Meaning |
| --- | --- |
| `{type: "ready", reason}` | Send a ticket now. `reason` is `start`, `expired` when the password has changed, or `refused` when the last ticket did not work |
| `{type: "state", connection, control, request, display, signedIn}` | Sent on every change. `connection`: `connecting`, `connected`, `disconnected` (it retries every 2 seconds), or `unreachable` (the desktop has probably stopped). `control`: `none`, `agent`, `self`, or `other` for another viewer. `takeover`: `button`, `click`, or `locked`, and `null` until it is known. `request`: `{reason, pending}` while the agent asks for help, else `null` |
| `{type: "error", command, message}` | A command failed |

To the frame: `{type: "ticket", ticket}`, `{type: "take_control"}`,
`{type: "release_control", note}` with an optional answer to the agent's request, and
`{type: "focus"}`.

```html
<iframe id="virdes" src="http://127.0.0.1:3000/embed" allow="fullscreen"></iframe>
<script type="module">
  const virdes = "http://127.0.0.1:3000";
  const frame = document.querySelector("#virdes");
  addEventListener("message", async ({ origin, source, data }) => {
    if (origin !== virdes || source !== frame.contentWindow || data?.virdes !== 1) return;
    if (data.type === "ready") {
      // Your own route. It calls POST /api/v1/embed/tickets.
      const { ticket } = await (await fetch("/virdes-ticket", { method: "POST" })).json();
      source.postMessage({ virdes: 1, type: "ticket", ticket }, virdes);
    }
  });
</script>
```

### What the host has to provide

- **Its own message when nothing loads.** With the container stopped, the frame has no page
  and sends nothing. Treat no `ready` within a few seconds as "not running".
- **`frame-src`** with VirDes's origin, when the host page has a Content Security Policy.
- **HTTPS on both sides**, or loopback addresses. An HTTPS page cannot frame plain HTTP,
  except on loopback.
- **`allow="fullscreen"`** for the shortcut Ctrl+Shift+F.
- **Nothing for the clipboard, and no cookies.** Copy and paste work in the frame without
  a permission. `allow="clipboard-write"` is optional: with it, a copy also arrives when
  the desktop takes several seconds to make it.
- **Focus.** Call `frame.focus()` before `take_control`, so that the keyboard goes to the
  desktop. While the person has control every key does, Tab included. Ctrl+Shift+Enter
  releases control, and Tab then leaves the frame.

The panel needs a width of about 400 pixels. Opened on its own instead of in a frame,
`/embed` signs in like the full page: by itself when no password is set, otherwise with the VNC password. A host application that signs the person in with tickets sets a password. A frame with `sandbox` without `allow-same-origin` cannot sign itself in.

## Files

A person can drop files anywhere on the page, or use **Files** in the sidebar, which also
downloads single files from `~/Downloads`, `~/artifacts`, and `~/workspace`. All routes but the download
link need the VNC password in `X-Human-Control-Token`; control of the desktop is not
needed. The operator token is refused: an agent uses the terminal.

| Route | Request | Answer |
| --- | --- | --- |
| `POST /api/v1/files/upload` | The file as the body, with `Content-Length`. Its name in `X-File-Name`, percent-encoded UTF-8 | 201 `{name, path, sizeBytes}` |
| `POST /api/v1/files/list` | `{folder}`, such as `"workspace/app"`; empty for the three top folders | `{folder, entries, truncated, maxUploadBytes}`; an entry has `name`, `path`, `type` (`file` or `folder`), `sizeBytes`, `modifiedAt` |
| `POST /api/v1/files/link` | `{path}` of a listed file | `{url, expiresInSeconds}`; the link works for 60 seconds without a header |

- An upload lands in `/home/desktop/Downloads` and belongs to the desktop user. It never
  replaces a file: the second `a.txt` becomes `a (1).txt`. It appears only when it is
  complete; a canceled or interrupted one leaves nothing.
- `VIRDES_UPLOAD_MAX_MB` is the largest size, 2048 by default. The desktop also keeps
  256 MB of free disk space for itself.
- A name with a path in it is refused with 422. Control characters become `_`.
- Failures: 413 `PAYLOAD_TOO_LARGE`, 507 `DISK_FULL`, 400 `UPLOAD_INCOMPLETE`.
- Hidden files are not listed. Links that lead out of these folders do not work.
- The public event `file.uploaded` has the size, not the name.

Nothing is opened or installed automatically. To install a `.deb`, see
[Runtime installs](#runtime-installs).

## Web apps

**Web apps** in the sidebar lists the ports that programs of the desktop user listen on.
**Open** shows the app in the browser of the person, at `http://5173.localhost:3000` for
port 5173 when VirDes is at port 3000. Hot reload and apps that live at `/` work without
settings in the app, and the app may listen on `localhost` only.

| Route | Request | Answer |
| --- | --- | --- |
| `GET /api/v1/previews` | | `{ports: [{port, program}]}` |
| `POST /api/v1/previews/open` | `{port}` | `{host, path, expiresInSeconds}` |

Both need the VNC password in `X-Human-Control-Token`; the operator token is refused. Send
the browser to `http://<host>:<port of VirDes><path>` as a top-level page within 60 seconds.
The path works once and leaves a cookie for that one app. Another browser gets 401.

- VirDes's own ports are refused with 403 `PORT_RESERVED`, and so is every request to them.
  A port without an app is 404, and so is one of another user, such as a system service.
- The app has its own origin and cookies. It cannot reach the page or the session of VirDes.
- The address works only on the computer that runs VirDes, or through an SSH tunnel to it.
  Chrome, Edge, and Firefox know `*.localhost`. Safari needs macOS 26, or a line such as
  `127.0.0.1 5173.localhost` in `/etc/hosts`.
- A page that calls a second server at `http://localhost:4000` does not find it, because
  that is the computer of the person. Let the dev server pass such calls on, for example
  with `server.proxy` in Vite.
- An opened app stays open for that browser until the browser closes or the desktop restarts.

## Clipboard

While a person has control, the page shares clipboard text with their computer:

- **Into the desktop:** Ctrl+V, Ctrl+Shift+V, or Cmd+V first puts the text of this
  computer into the desktop clipboard, then presses the shortcut there. Whichever side
  copied last wins. This works without any permission, also over plain HTTP. Paste from
  a menu inside the desktop uses what the desktop clipboard already holds.
- **Out of the desktop:** after Ctrl+C, Ctrl+X, or a click, the page looks whether
  something new was copied and puts it into the clipboard of this computer.

Only text is shared, up to 64 KiB. The page uses two routes. Both need the VNC password
in `X-Human-Control-Token`, and the `sessionId` that holds control; the operator token is
refused, and without control the answer is 409. The text is in no log and no event.

| `POST` | Body | Answer |
| --- | --- | --- |
| `/api/v1/clipboard/read` | `{sessionId}` | `{text, tooLong, version}`; `text` is `null` when no text was copied or it is too long. `version` changes with every copy. |
| `/api/v1/clipboard/write` | `{sessionId, text}` | `{version}` |

When control ends, also by itself, text that was written this way is removed from the
desktop clipboard, unless something else was copied since. A plain VNC viewer gets no
clipboard at all.

## Runtime installs

Inside the desktop, use `virdes-install` (run `virdes-install --help`). It picks the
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
  "log": "/var/log/virdes-install/apt.log"
}
```

`status` is `unchanged` when there was nothing to do. An invalid or unknown name
returns 422, and for an unknown package the message lists close matches. The broker
accepts no shell command, URL, or path outside the desktop home. Package lists
refresh at most once an hour, and again after a repository is enabled. An install
may take several minutes; the client timeout is 920 seconds.

Languages are not available on this route, because mise runs as the desktop user.
Use `virdes-install` in a terminal session.

Each install emits `install.completed` or `install.failed` in the event log,
including installs started with `virdes-install`.

## Errors

Errors have a stable envelope:

```json
{"error":{"code":"CONTROL_CONFLICT","message":"a human currently controls the desktop"}}
```

Expected statuses are 400 malformed JSON, 401 missing/invalid bearer token, 403
missing/invalid human capability, 404 unknown route or missing terminal
session, 409 lease conflict, 413 oversized
body, 422 validation failure, 507 full disk, and 503 failed desktop dependency. Internal exception
details are not returned.
