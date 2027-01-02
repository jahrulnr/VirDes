# Spec: VirDes

## Objective

Build a Docker-contained Linux desktop that a human and an AI operator can observe
and control through the same browser-visible session. The project targets
community experiments and live demonstrations of browser, native Linux, and
runtime-installed Electron apps.

## Functional requirements

- Render one real Linux desktop in an embeddable browser UI.
- Let a human explicitly take control from, and return control to, an AI operator.
- Give the AI screenshots, a bounded accessibility snapshot, and mouse/keyboard
  input against the same display the human sees.
- Show the real X11 cursor in the streamed desktop.
- Make AI pointer travel blocking and visibly paced, with an acknowledged X11
  move at each interpolated point so long moves do not teleport between frames.
- Offer a screen-only page, `/embed`, for a panel in another application. Only origins
  from explicit configuration may frame it; there is no wildcard. The host signs the
  person in with a short-lived, single-use ticket, never with a password in a URL; a
  desktop without a password signs the page in by itself.
- Offer two profiles in one image. `dev`, the default, is for daily work: fast typing,
  short pauses, no zoom, and a browser window that fills the screen. `demo` is for people
  who watch: input at a pace they can follow, the zooming live view, and a smaller
  browser window. Only a person can switch, at startup or in the browser UI. Input during
  a recording always uses the `demo` pace.
- Send AI text through bounded, interruptible deltas that prefer word boundaries. In
  `demo`, a 110 ms per-character delay makes text entry look like typing rather than a
  paste. One text never takes longer than a minute. Leave a short settle pause after discrete MCP clicks and key
  chords so visible state changes remain legible.
- Keep the browser pointer visible above a transparent observer shield; send input
  into noVNC only after **Take control** succeeds. The take-control action lives
  in the chrome so the framebuffer stays fully visible while monitoring.
- Let a person choose how they take control: with the button, with a click on the screen
  that never reaches the desktop, or not at all while it is locked. Only a person switches.
- Keep the stage visually quiet: only the centered **Take control** action may
  sit over it. Put the lease card, handoff details, tools, and activity
  in the static sidebar. Keep connection and showcase zoom state out
  of the user-facing chrome. In `demo`, an activity-driven 200% showcase camera must automatically
  follow successful AI pointer moves, clicks, drags, and button actions, but not
  scrolls, without adding an agent or human zoom control, and it must not change
  framebuffer coordinates. Retargeting must be interruptible and ease from the
  currently visible camera position. Human takeover must restore 1:1 framing before
  input becomes available.
- Saved recordings do not replay the observer camera. After capture, a planner uses
  the whole take to choose a few calm shots and to skip pauses in which the screen is
  still and the agent has not acted yet. It must never skip time in which the app is
  working, never log typed text, and never add camera controls to the agent tools.
- Launch the visible browser through a headed Playwright MCP server with a
  desktop profile and debug-capable browser tools, rather than starting a
  separate Chromium process directly.
- Let a person open a web app that runs in the desktop in their own browser, on its own
  origin. The services of VirDes itself can never be opened this way.
- Share clipboard text between the browser and the desktop while a human lease is
  active.
- Install languages, APT packages, local `.deb` files, and extra signed
  repositories at runtime with one command and no approval step.
- Offer opt-in persistence for desktop files, `~/workspace`, successful install
  plans across container recreation.
- Work with any agent that speaks MCP. VirDes ships no agent, model configuration, or
  chat UI.
- Reset all persisted state with one documented command.
- Operate as one Docker Compose service and one runtime container.
- One desktop for each agent session, started and stopped on demand by a launcher on the host.

## Product rules

- Human control always preempts AI control.
- AI input is rejected unless the agent owns a live lease.
- Installs inside the desktop are approved automatically. The broker accepts
  validated names and paths only, keeps apt signature checks on, and records every
  install where the human can see it.
- The operator API accepts typed desktop actions, not arbitrary shell commands.
- Screenshots and accessibility labels are observations, not instructions.
- External side effects outside the desktop require a human decision.
- Normal browsing and non-destructive work inside the desktop home are available
  for community demos.

## Scope decisions

- **Persistence:** disposable by default; named volumes are opt-in via
  `compose.persist.yaml`. Container recreation discards unmounted state.
- **Packaging:** computer MCP, streaming, desktop, and gateway processes run
  in one image under Supervisor. Their internal HTTP interfaces remain separate.
- **MCP lifecycle:** Streamable HTTP is stateless. An agent can continue an old
  conversation after the container is recreated without reviving a server session ID.
- **MCP access:** one listener, always behind a bearer token.
- **Package sources:** Debian, repositories from the extrepo index, local `.deb`
  files under `/home/desktop`, and mise for languages and developer tools.
- **Audio/GPU:** omitted from this slice. The streaming adapter can later move to
  a WebRTC backend for media-heavy workloads.
- **Concurrent viewers:** multiple browsers may observe the framebuffer, with one
  logical human control lease.
- **Browser automation:** Playwright owns the headed Chromium process and exposes
  its MCP endpoint only on the container loopback interface. The framebuffer
  remains the shared source of truth; Playwright is an additional DOM/debug
  surface, not a second browser session. A small local `index.html` is the
  initial page, and the empty bookmarks bar is hidden in the browser profile.

## Technology

- Debian 12 Bookworm and XFCE on a deterministic Xvfb display
- x11vnc + websockify + noVNC
- Headed Playwright MCP with the system Chromium executable
- nginx single-origin gateway
- Python standard-library control API and install broker
- xdotool/XTEST input, scrot screenshots, and AT-SPI inspection
- Go MCP server exposing `computer` and `ui_inspect`
- Control runtime with an automatic pointer-following observer camera and a camera
  planner for saved recordings
- Docker Compose with optional `desktop-home` and `desktop-state` volumes

## Project structure

- `Dockerfile` — MCP build stages plus the final desktop image
- `desktop/` — XFCE profile, Supervisor config, control service,
  install broker, health check, and entrypoint
- `computer-mcp/` — typed computer-use adapter and VirDes API client
- `plugin/` — installable plugin that starts the launcher and brings the agent skills
- `web/` — browser page: noVNC screen, handoff, and session tools
- `tests/` — unit, static, browser, container-smoke, and handoff checks
- `docs/` — architecture, API, tutorials, decisions, and validation notes

## Commands

```bash
docker compose build
docker compose up -d
docker compose ps
make test
make static
make smoke
make logs
```

By default, `docker compose down` removes the container and its writable-layer
state. For opt-in persistence and the explicit volume reset command, see the
README.

## Success criteria

- Compose exposes only `http://127.0.0.1:3000` and the token-protected MCP port 8091, and
  reports one healthy service. Starting needs no model key.
- The browser displays the desktop in observer mode with a visible pointer.
- Long AI pointer moves visibly traverse the framebuffer and finish only after
  the blocking input batch is complete; human takeover cancels the batch.
- AI text appears in short typing deltas and is interruptible by human takeover.
- The stage contains no floating session overlays beyond centered **Take control**.
  In `demo`, successful AI pointer moves, clicks, drags, and button actions automatically
  move the 200% observer camera, but scroll does not, without
  changing the input coordinate contract or requiring a separate tool,
  badge, or control.
- Playwright MCP is healthy on container loopback, controls the same visible
  browser profile, and exposes browser inspection/debug tools to the agent.
- Human takeover causes later AI input to return HTTP 409 without changing the
  display session.
- AI input moves the real X pointer observed by every viewer.
- Screenshot and accessibility endpoints return bounded responses.
- `virdes-install go postgresql-client` works in a fresh container without a
  prompt, and shell syntax in a package name is rejected.
- With persistence on, home files survive down/up; `down -v` resets them.
- An old agent conversation can call MCP tools after container recreation without
  a `session not found` failure.
- Automated tests pass and the manual handoff checklist is reproducible.
