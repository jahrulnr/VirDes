# Architecture

VirDes gives a human and an AI operator one shared Linux desktop. The browser is
embeddable, takeover does not create a second session, and persistent storage is an explicit choice rather than the default.

The implementation assumes a community project used locally by one person or a
small demo group. Identity, fleet scheduling, GPU acceleration, audio, and WAN
streaming are outside this build. Compose publishes the UI on `127.0.0.1:3000`.

## One-container process layout

```text
browser -- HTTP/WebSocket --> nginx :8080
                                  |-- web client + noVNC
                                  |-- control API :8000
                                  `-- websockify -> x11vnc
                                                       |
                                                Xvfb :0 + XFCE
                                                       |
                                        shared Chromium :9222 (CDP, loopback)
                                          /                    \
                          Playwright MCP :8931            apps/open + launcher
                          (loopback upstream)            opens the same browser

external agent -- bearer-token MCP --> computer-mcp :8091 --> control API
             -- /playwright/mcp lease-gated proxy --> Playwright MCP :8931
```

Supervisor starts and watches every process in one image. Docker therefore has
one health check, one log stream, and one lifecycle command. The internal code is
still separated by purpose: the Go MCP server owns computer-use tools, the control API
owns leases and validated X11 input, and nginx serves the browser page. The agent, its
model, and its conversations live outside; see
[ADR 0003](decisions/0003-external-agents-only.md).

The MCP server uses stateless Streamable HTTP, so an agent can continue an old
conversation after `compose down` / `up` without a `session not found` failure.

The headed Playwright MCP server is a separate loopback service in the same
container. It no longer launches its own browser: it attaches over CDP to the
shared visible `/usr/bin/chromium` on `127.0.0.1:9222`, using the persistent
`/home/desktop/.config/chromium` profile and the flags every container
Chromium launch sources from `/etc/chromium.d/virdes`. Browser
DOM/console/network observations and the noVNC framebuffer therefore refer
to one visible browser. Its init page opens the local `index.html` start
page, and startup profile preparation hides the empty bookmarks bar without
deleting saved bookmarks. Each MCP session attaches to that browser
independently, so a new session always finds the current Chromium; a
session whose Chromium exits underneath it keeps a dead attachment and
must reconnect. Both the DevTools endpoint and the Playwright
upstream bind to container loopback and are not externally published.

Agents reach Playwright through an admission proxy on the MCP listener
(`/playwright/mcp` on `:8091`). The proxy forwards Streamable HTTP to the pinned upstream and gates
browser operations on the control lease: while a human or another agent
holds the desktop, `tools/call` and session teardown are refused while
protocol discovery stays available. The first browser tool call on a cold
desktop launches the shared browser through the normal `apps/open` path
before forwarding, so Playwright never spawns a second Chromium. The gate
is admission-only: it refuses new requests while a human or another agent
holds the lease, but operations already delivered to Chromium are not
rolled back. The DevTools endpoint and the Playwright upstream bind to
container loopback only — no raw CDP or direct Playwright route is ever
published.

The MCP listener is `0.0.0.0:8091` in the container, published on `127.0.0.1:8091`,
behind a constant-time bearer-token check. There is no token-free way in: a second
listener on container loopback, `127.0.0.1:8090`, answers only the health check, so a
web page or program inside the desktop cannot drive the desktop through it.

The [launcher](LAUNCHER.md) is the only part outside the container. It starts one container
for each agent session and forwards the tool calls. Compose does not need it. The container
does not know which of the two started it; `VIRDES_IDLE_STOP_SECONDS` alone decides whether
it stops itself, through the supervised `idle-stop` program.

## Display and streaming

VirDes uses X11 + Xvfb + x11vnc + websockify + noVNC. Applications, AI input, and
human input all meet at the same X server. noVNC can switch `viewOnly` at runtime,
so takeover changes who may send input without reconnecting the viewer.

| Option | Good fit | Why VirDes does or does not use it |
| --- | --- | --- |
| x11vnc + noVNC | Local demos, browser embeds, shared viewers | Selected: easy to inspect and operate, with acceptable desktop latency |
| KasmVNC | A richer browser-first VNC stack | Useful, but larger and more opinionated than this source-visible reference needs |

The lease, input, and grounding contracts do not depend on VNC.

## Input, grounding, and cursor

The AI sends typed JSON actions. The control API checks screen coordinates, key
names, text length, scroll distance, action count, and the current lease before it
constructs `xdotool` argument arrays. XTEST then delivers normal pointer and
keyboard events to the desktop.

Human typing goes through a hidden text field in the web page, not through the noVNC
canvas (`web/desktop-keyboard.mjs`). Key presses still pass through noVNC. Text that
arrives without a key press, from an input method or from a host that streams the page
such as the NusaShell Browser pane, is turned into key events. A canvas drops such text.

The Go MCP surface intentionally stays small:

- `computer` provides screenshot, smooth move, click variants, drag, mouse
  down/up, cursor position, typing, key chords, held keys, scroll, wait, and
  release-control;
- `ui_inspect` returns the visible controls with references, and a screenshot. The
  accessibility adapter keeps the live objects of the last answer and checks a reference
  against the desktop, including which X window is on top, before the pointer moves.

Two profiles, `dev` and `demo`, set how fast agent input runs, whether the live view zooms,
and how large the browser window is. `desktop/control/profiles.py` holds every value. The
Go service asks the control API for the pace before each input call, the session adapter
gets the window with each `open_url`, and `/etc/chromium.d/virdes` asks the file for the
first window. Only a person can switch. A recording always uses the `demo` pace, because
input that saves time cannot be followed by a viewer, and a forgotten switch would spoil
the take.

Showcase framing deliberately is not an MCP tool. In `demo`, the control runtime observes
successful `move`, `click`, `button`, and `drag` actions, but not `scroll`, and
moves an activity-driven 200% presentation camera around the same coordinates,
keeping camera decisions out of the model's tool-selection loop.

Grounding is hybrid. The operator should inspect AT-SPI first, use Playwright
snapshots for browser DOM/debug data, and use screenshots for canvas, images, or
incomplete Electron accessibility. Long pointer moves use a capped, blocking
quintic smootherstep path with a short wait between points inside the Go service,
so the model chooses an endpoint rather than generating animation frames. Text
is delivered as separate bounded deltas that prefer word boundaries, at the pace
of the active profile. Discrete MCP clicks and key
chords add a short blocking settle pause; every X11 move waits for
acknowledgement before the next point.

VirDes uses the real X cursor. x11vnc draws it into the streamed framebuffer, so AI
moves, human moves, and screen recordings agree on one pointer. In observer mode,
the web client adds a transparent shield above noVNC: the browser pointer remains
visible, but input cannot enter the desktop until the centered **Take control**
action succeeds. The lease card, activity, and tools are static
sidebar content rather than floating overlays on the framebuffer. Connection and
showcase camera state remain available to the service/API without redundant
status badges in the user-facing shell. After each successful AI `move`, `click`,
`button`, or `drag` action (not `scroll`), the control API publishes a
`showcase.camera` event and the web observer smoothly changes the transform origin
to that framebuffer position with an interruptible 240 ms ease-out. Retargeting
starts from the currently rendered position. AI coordinates remain unchanged. Human
takeover switches to 1:1 without a
transition before noVNC input is exposed; release eases back to the showcase
view. Reduced-motion clients follow the same targets without animation.

## Embedded screen

`/embed` is the same page and script as the full UI. `web/view.js` marks it before the
first paint and the style sheet leaves out the tools, so there is one client to maintain.
`web/embed.mjs` holds the message contract with the host.

`desktop/control/embed.py` reads `VIRDES_EMBED_ORIGINS`, refuses anything but exact origins,
and writes two nginx variables: the `frame-ancestors` list, and `X-Frame-Options`, which is
left out for `/embed` because it cannot express a list. The match uses the raw request
path, so an unusual spelling of the address gets the strict headers.

A ticket is worth the human capability, so only that capability can create one. The
operator token cannot: an agent that holds it could otherwise act as the person. The frame
keeps the capability in memory, exactly like the full page after its password prompt. The
host page never sees it, because the frame has another origin.

## Recording camera

The observer camera reacts live, so it cannot know what comes next. A saved recording
can: `desktop/control/camera_plan.py` plans it after the capture has ended.

```mermaid
sequenceDiagram
    participant Agent
    participant API as Control API
    participant Rec as Recorder
    participant Plan as Camera planner
    Agent->>API: START_RECORDING
    API->>Rec: capture the screen at 1:1
    loop while recording
        Agent->>API: move, click, type, scroll
        API->>Rec: log kind, time, position
        Rec->>Rec: note the active window
    end
    Agent->>API: SAVE_RECORDING
    Rec->>Rec: compare frames, list the changed areas
    Rec->>Plan: actions, windows, changed areas
    Plan-->>Rec: pauses to skip, camera moves
    Rec->>Rec: render with ffmpeg
    Rec-->>Agent: path, length, skipped time
```

- **What to show** comes from the picture itself: the recorder compares the take with
  itself ten times per second on a grid of 15 px cells. This finds a suggestion list, a
  focused field, or a new page in any application, including those without
  accessibility data.
- **Shots:** actions close in time and place share one shot, which holds through typing
  and its result. The camera arrives before the action and returns to the app view when
  a new page appears or a click shows its result outside the shot. Neighbouring
  targets are linked directly. A shortcut such as Ctrl+A never moves the camera, and an
  action without a clear target gets no zoom.
- **Calm:** every view stays long enough to be read. A zoom that would be too short, or
  that would show almost the same as the app view, is left out.
- **App view:** the active window without the wallpaper around it.
- **Pauses:** a still screen is skipped only when the agent's next action ends it. A
  still screen that changes by itself is the app working, and plays in real time. No
  moving picture is ever sped up.
- **Timeline:** action kind, time, and position, plus window rectangles. Typed text, key
  names, and window titles are never stored.

The approach follows ideas from
[ScreenForge](https://github.com/alexandrmotologa/screenforge) and
[screenstudio-alternative-skill](https://github.com/connerkward/screenstudio-alternative-skill),
both MIT: group nearby actions, hold through typing, compress idle time. No code was
copied.

## Control handoff

One lease has owner `none`, `agent`, or `human`. Agent leases last 12 seconds and
human leases last 30 seconds while active clients heartbeat. A human claim always
preempts the agent. The interrupted tool receives HTTP 409, any held input is
released, and both sides keep viewing the same applications and framebuffer.

In observer mode the stage keeps only the centered **Take control** action visible;
the sidebar contains the lease card and the rest of the session chrome. **Release**
lives in that sidebar and works only for the human lease. VirDes cannot stop the agent's
own turn: the agent learns of the takeover from the 409 and is told to wait.

While the human lease is live, the page shares clipboard text (`web/clipboard.mjs`). It
does not use VNC for that: x11vnc would send every copy to every viewer, also while the
agent works, and so it runs with `-nosel`. Instead the page takes the text from the
browser's own paste event, and the control API passes it to the session adapter, which
runs `xclip` (`desktop/control/clipboard.py`).

Files take the same way (`desktop/control/files.py`): the control API passes the bytes to
the session adapter in small pieces, and the adapter writes them as the desktop user. An
unfinished upload has a hidden name, and gets its real one through a hard link, which
cannot replace a file.

A web app of the desktop has an address of its own, such as `5173.localhost:3000`
(`desktop/control/preview.py`). A second server block in nginx takes these names, so
nothing of the VirDes page is served there and the app gets another origin. It asks the
control API before every request (`auth_request`). The control API reads `/proc/net/tcp`
and names an address only when the browser has the cookie for that port, the socket
belongs to the desktop user, and the port is not one of VirDes's own. The last rule is
needed because VNC, Playwright, and Chromium run as the desktop user too.

The agent can also ask for a takeover (`ask_human`). `desktop/control/handoff.py` holds one
request; its state follows the lease, so taking control and releasing it answer the
request without extra steps. The page shows the reason below **Take control**, and a field
for a note above **Release control**.

While a person has control the desktop is private: the agent can neither look nor act,
and a running recording pauses. The control API enforces this in one place,
`ControlLease.observe`, and the Playwright proxy does the same for the browser. A
recording pauses by stopping the ffmpeg process with `SIGSTOP`, so frames of the takeover
never exist, not even in the raw capture. A take that is saved during the pause ends just
before it. See [Private while a person has control](API.md#private-while-a-person-has-control).

The web page renews the human lease only while someone uses it. After
`VIRDES_CONTROL_IDLE_SECONDS` without a key press, click, scroll, or pointer movement
(default 300), the page releases control and says why. It warns for the last minute,
and any input during that time keeps control. `0` turns the limit off.

## Persistence

By default the home directory and install state live in the
container writable layer. A restart keeps that layer; recreation discards it.
Separate mounts retain their own data. To opt in, use `compose.persist.yaml`
with `compose.yaml` and the same Compose project name as any existing volumes:

- `desktop-home` stores files, Downloads, browser data, user-local apps, and the
  shared agent workspace at `/home/desktop/workspace` (also `/workspace`);
- `desktop-state` stores successful system package installs for replay.

With the override selected, Compose `down` preserves these volumes and `down -v`
explicitly deletes their contents. Switching modes does not delete old volumes.
A local `.deb` replay also verifies its path and SHA-256 digest before installation.
See the README for exact commands and the data-loss warning.

## Host project mount

`compose.project.yaml` optionally mounts one existing host directory at
`/home/desktop/workspace/host-project`. The source comes from
`VIRDES_PROJECT_PATH` and Compose refuses to create a missing host directory.
Startup excludes the mounted path from home ownership repair, including a bind
mount backed by the same filesystem. Linux users can select the desktop UID and
GID using `VIRDES_DESKTOP_UID` and `VIRDES_DESKTOP_GID`; these default to 1000 and
must not conflict with another container account or group. Startup fails if the
mount is missing or not writable. It never adjusts host project permissions.
The mount can be combined with the optional persistent home volume; it retains
its own lifetime independently of the container. See the README for setup and
platform caveats.

## Runtime installs

`virdes-install` is one command with two routes. System packages go through the
install broker, the only component that runs as root for the desktop user.
Languages and developer tools go through mise as the desktop user, without root.

```mermaid
sequenceDiagram
    participant A as Agent terminal (desktop)
    participant C as virdes-install
    participant B as Install broker (root)
    participant M as mise (desktop)
    participant E as Control API event log
    A->>C: virdes-install go postgresql-client
    C->>B: plan: apt postgresql-client
    B->>B: validate, refresh lists, simulate, install
    B-->>C: version, size, time
    B-->>E: install.completed
    C->>M: mise use -g go@latest
    M-->>C: version and path
    C->>B: report go
    B-->>E: install.completed
    C-->>A: one line per result, and the log path
```

The broker listens on `/run/virdes-install/installer.sock`, which the `desktop` and
`virdesapi` accounts can reach through the `virdesaccess` group. It runs commands
without a shell, keeps apt signature checks on, and handles one install at a time.
Command output goes to `/var/log/virdes-install/apt.log`, and one JSON line per
install to `installs.jsonl` beside it. An extra repository is enabled only on
request, and disabled again when its package lists cannot be read.

mise settings that apply to every shell are in `/etc/mise/config.toml`, and its
shims are added to `PATH` by `desktop-storage-env.sh`, the same file that sets the
cache locations below. Configuration files under `~/workspace` are trusted, so
`mise install` asks nothing. A cloned project can therefore set environment
variables and tasks through its `mise.toml`, just as its npm scripts can run code.

**Accepted trade-off.** Package scripts run as root in the container. An agent that
installs any `.deb` can effectively become root there, so the separation between
the desktop user and the control services guards against accidents, not against a
malicious package. That fits a disposable instance on loopback. Revisit it before
exposing the desktop to a network or hardening the container.

## Desktop storage layout

Paths below are inside the container and use `/home/desktop` as `~`.

| Location | Intended contents | Retention |
| --- | --- | --- |
| `~/workspace/<project>` | Project source and project-owned output such as `node_modules`, `dist`, and `target` | Never automatically cleaned; measured and reported only |
| `~/.cache` | Re-downloadable or rebuildable tool caches | Size-managed: native stores evicted via their own tools above budget or low space |
| `~/.cache/tmp` | Temporary files; the desktop session sets `TMPDIR` here | Age-based cleanup after 1 day |
| `~/scratch` | Experiments and disposable working files | Age-based cleanup after 7 days |
| `~/artifacts/<project>` | Results intended for handover | Report-only until explicitly removed |
| `~/Downloads` | Incoming downloads | Report-only until explicitly removed |
| `~/.local/share/mise`, `~/.rustup`, `~/.cargo` | Languages and tools from `virdes-install`, when present | Report-only, outside the kept-data warning: removing an in-use toolchain can break projects |

The XFCE session, the desktop-user adapter behind the MCP terminal, and the
managed Playwright service source the same environment. It directs npm, pip,
Go's build and module caches, and Playwright browser downloads to directories
under `~/.cache`. The environment does not itself install these tools or control
project-local outputs. A user or tool can override these defaults.

Go may also write checksum database state under `~/go/pkg/sumdb` when `GOPATH`
is unset. `GOMODCACHE` does not redirect that state. VirDes leaves `GOPATH`
unchanged because it can also contain user-installed tools and workspace files;
that directory must not be treated as a disposable cache wholesale.

Saved screenshots are in `~/Downloads/screenshots` and recordings in
`~/Downloads/recordings`. The disk cleanup only measures them. Their own limit,
`VIRDES_EVIDENCE_MAX_MB`, removes the oldest files first; see
[Evidence](API.md#evidence).
A container restart keeps files in the existing container; recreation can lose
them unless the relevant location is explicitly persisted or exported.

### Disk cleanup policy

The desktop-user adapter (`desktop/control/storage.py`) runs one bounded
scanner that measures every root above and, when enabled, applies a narrow
cleanup policy. Only two roots are ever mutated by age:
`~/scratch` entries older than 7 days and `~/.cache/tmp` entries older than
1 day, where age is `max(atime, mtime, ctime)` and directories use
mtime/ctime so scanning never resets eligibility. A 15-minute "recent"
quiet period protects anything touched in the last 15 minutes, and a
recently-touched directory shields its whole subtree. Native package
caches under `~/.cache` (`npm`, `pip`, `go-build`, `go-mod`) are evicted
only through their own tools — `npm cache clean`, `pip cache purge`,
`go clean -cache`/`-modcache` — and only when cache usage exceeds 2 GiB or
free space drops below a 1 GiB floor; the largest eligible store goes first
until both thresholds pass. Report-only roots (toolchains, `Downloads`, `artifacts`,
screenshots, recordings, `workspace` including likely duplicate projects)
are measured but never deleted; evidence retention policy is deferred to
the session-evidence work (#13).

Every mutation path fails closed: candidates are built from lexical paths
under the approved roots (never `resolve()`), each deletion reopens its
parent through an `O_NOFOLLOW` fd chain whose mount IDs must match the
home volume, and entries are skipped when they are in use (same-user
process fds, working directories, or mapped inodes observed through
`/proc` — best-effort, since a process can open a file after the check),
symlinks, mounts of any kind including same-device binds, hardlinked
files, special files, or too recent. A matching tool process (`npm`,
`pip`, `go`) also blocks its store, and the check repeats immediately
before the eviction command spawns. Report-only destinations (`workspace`,
`Downloads`, `artifacts`, the screenshots dir, and the recordings dir) are
protected in both their configured and resolved forms, re-resolved on
every plan and apply: an age candidate overlapping one is skipped, and a
native store overlapping one in either direction is wholly ineligible for
eviction. Missing or malformed mount/process metadata disables deletions
rather than guessing.

Tuning is via `VIRDES_CLEANUP_*` environment variables (see `compose.yaml`
for the full list and defaults): `ENABLED`, `INTERVAL_SECONDS` (1 h
cadence), `SCRATCH_AGE_SECONDS`, `TEMP_AGE_SECONDS`,
`CACHE_LIMIT_BYTES`, `LOW_FREE_BYTES`, `KEPT_WARN_BYTES`, and
`RECENT_SECONDS` (0 is accepted for disposable tests). `ENABLED=false`
disables only the automatic passes — explicit preview/run jobs remain
available, and disk-pressure sampling still refreshes the report.

Cleanup activity is logged to `/var/log/virdes-storage/cleanup.log`
(1 MiB × 3 rotating files, outside every cleanup root); log write failures
are suppressed so a full disk cannot spam the adapter. Job IDs live only
in memory: a restart rescans from scratch and never replays an interrupted
run.

When a host project is mounted into `~/workspace`, the configured caches and
`TMPDIR` remain in the container home, but project-owned build output remains in
the project and therefore can appear on the host mount. In particular,
`node_modules` installed for Linux can contain native binaries that do not work
on a macOS or Windows host; keep separate installations for each platform.

## Container isolation

Compose relaxes two Docker confinement layers so Chromium's own sandbox can
start on AppArmor-enforcing kernels (for example Debian 13, where the default
profile denies `userns_create`):

- `systempaths=unconfined`, only with `compose.containers.yaml`, shows the whole `/proc`, which
  the kernel requires before a container inside the desktop may have its own. Root in the
  desktop can then write host settings such as `/proc/sys/kernel/core_pattern`. See
  [Docker inside the desktop](../README.md#docker-inside-the-desktop).
- `seccomp=unconfined` lifts Docker's default syscall filter, which blocks the
  nested namespaces Chromium/Electron sandboxes create;
- `apparmor=unconfined` permits those user-namespace creations.

`apparmor=unconfined` removes AppArmor confinement from every process in the
container, not only Chromium — that is the deliberate tradeoff for a
loopback-only community desktop. Chromium's own sandbox stays enabled; the
flag does not pass `--no-sandbox`. Hosts that want narrower confinement can
load a custom AppArmor profile that permits Chromium's user namespaces and
reference it from `security_opt` instead; that recipe is host-specific and is
intentionally not shipped here. Docker Desktop and Docker in WSL were not
tested against this change.

Ubuntu 23.10 and later refuse user namespaces to programs *without* a profile
(`kernel.apparmor_restrict_unprivileged_userns=1`), so `apparmor=unconfined` has the opposite
effect there: Chromium stops with "Failed to move to new namespace". `VIRDES_APPARMOR` names
the profile to use. Ubuntu brings `runc` and `crun`, which allow user namespaces and restrict
nothing else, so the isolation is the same as elsewhere. The launcher chooses one by itself.

## Reference implementations

Research informed the shape rather than being copied wholesale:

- [LinuxServer Webtop](https://github.com/linuxserver/docker-webtop) demonstrates
  the supervised container-desktop pattern.
- [Selkies](https://github.com/selkies-project/selkies) is the candidate streaming
  upgrade if audio or smooth video is needed.
- [KasmVNC](https://github.com/kasmtech/KasmVNC) demonstrates a browser-oriented
  VNC stack and shared viewing.
- [Anthropic's computer-use demo](https://github.com/anthropics/anthropic-quickstarts/tree/main/computer-use-demo)
  validates the Xvfb, x11vnc, noVNC, scrot, and xdotool combination. VirDes adds
  explicit leases, human preemption, accessibility grounding, and persistence.
- [Cua](https://github.com/trycua/cua) informed the hybrid screenshot,
  accessibility, and action abstraction.

The underlying client mechanisms are documented by the
[noVNC RFB API](https://github.com/novnc/noVNC/blob/master/docs/API.md) and the
[x11vnc project](https://github.com/LibVNC/x11vnc).
