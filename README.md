# Relay AI Desktop + Coddy Agent

One Linux desktop, shared by a human and an AI operator, packaged as one
ready-to-run Docker container with Coddy and an OpenAI-compatible model gateway.

![Relay AI Desktop in observer mode, with a real Linux cursor and Take control button](docs/assets/relay-desktop.png)

Relay packages a complete XFCE desktop into one Docker container and streams it
to the browser. An AI can inspect and operate that same 1440×900 session through
a bounded API; a human can take over instantly, work with the real keyboard and
pointer, then hand the session back without reconnecting or losing application
state.

It is built for live demos of web, Linux, and Electron applications where the
audience needs to see what the agent sees—and step in when judgment matters.

## What works today

- A real Debian 12 + XFCE desktop rendered by Xvfb and streamed through noVNC.
- Shared viewing with explicit AI/human control leases and immediate human
  preemption.
- A real OS cursor baked into the stream, including while the browser is in
  observer mode.
- Human-like AI pointer motion with friction-style acceleration/deceleration and
  interruptible, character-paced text entry.
- Hybrid agent grounding: bounded AT-SPI accessibility snapshots plus PNG
  screenshots for visual or canvas-based interfaces.
- Validated XTEST mouse and keyboard input; no arbitrary shell endpoint.
- Chromium, Terminal, and Files included, with one command, `relay-install`, for
  languages, Debian packages, and local `.deb` files such as Electron apps.
- Headed Playwright MCP controlling the same visible Chromium profile, with
  browser DOM, console, and network debugging available to Coddy.
- A calm local `index.html` start page in Chromium, with the empty bookmarks bar
  hidden so the browser opens ready for work.
- A quiet stage with only centered **Take control**; the lease, tools, and
  activity live in a sidebar, while an automatic 200% showcase camera follows
  AI pointer movement, clicks, drags, and button actions, but not scrolling,
  without adding another agent tool.
- Screen recordings that need no editing: the camera is planned after the take, holds
  still on what matters, and pauses in which nothing happens are left out.
- A shared `~/workspace` the human can browse, with opt-in persistence for
  home, recorded installs, and Coddy conversations.
- A [plugin](plugin/README.md) for NusaShell, Claude Code, and Codex that brings the
  MCP connection and the `virtual-desktop` and `app-demo` skills, plus a `relayctl` client for scripts.
- A pinned [Coddy Agent](https://github.com/coddy-project/coddy-agent) Go binary,
  optional persistent conversations, and a first-party Go MCP computer server.
- A tablet/desktop Coddy flight-recorder panel with task streaming, tool
  activity, stop controls, and explicit permission decisions.

## Development tools

The desktop image includes Git, OpenSSH client, a C/C++ compiler toolchain,
Node.js 22 with npm and npx, Python 3 with venv and pip, ripgrep, jq, unzip,
and the Mousepad GUI editor. Create a Python virtual environment before
installing project packages. The Node runtime also runs the bundled Playwright
MCP service; changing its system files can break that service.

Anything else is one command away; see
[Installing languages and packages](#installing-languages-and-packages).

## Quick start

You need Docker Engine with Compose, an OpenAI-compatible API key, and roughly
3 GB of image space.

```bash
git clone https://github.com/jahrulnr/virtual-desktop.git
cd virtual-desktop
cp .env.example .env
# Edit OPENAI_API_KEY and, when needed, OPENAI_BASE_URL / OPENAI_MODEL.
docker compose up -d --build
```

Open <http://127.0.0.1:3000>, enter the local VNC password `testtest`, and click
**Open desktop**. The browser begins in observer mode; click **Take control** only
when you want keyboard and pointer events to enter the desktop.

Open the **C** button to give Coddy an outcome. Clicking **Run task** explicitly
releases your human lease, then Coddy observes and operates the same desktop. The
human can still preempt it at any moment with **Take control**.

OpenRouter is one supported example:

```dotenv
OPENAI_BASE_URL=https://openrouter.ai/api/v1
OPENAI_API_KEY=sk-or-v1-replace-me
OPENAI_MODEL=openai/gpt-4o
```

Any gateway that implements the OpenAI chat-completions contract can be used. A
multimodal model is strongly recommended because inaccessible canvas and Electron
surfaces require screenshots.

The included VNC, control, and Coddy credentials are predictable local fixtures.
The port is bound to loopback. Override them in `.env` when you want your own
values:

```bash
VNC_PASSWORD='replace-with-at-least-8-characters' \
CONTROL_TOKEN='replace-with-at-least-32-random-characters' \
CODDY_HTTP_TOKEN='replace-with-at-least-32-random-characters' \
docker compose up -d --build
```

Relay rejects a VNC password shorter than 8 characters and an operator token
shorter than 12. Neither value is printed in the container logs.

## Control handoff

Every viewer sees the same framebuffer, windows, and OS cursor. The control model
changes who may send input, not which desktop they are connected to.

1. The browser opens view-only behind a transparent input shield. Its ordinary
   browser cursor remains visible and cannot accidentally reach noVNC.
2. An AI claims a short lease and sends bounded input through the control API.
3. Clicking the centered **Take control** button (or pressing `Alt+Shift+C`)
   preempts that AI lease, stops an in-flight Coddy turn, removes the shield,
   and lets noVNC capture the human pointer, keyboard, and clipboard. Lease
   details and the rest of the session chrome stay in the sidebar.
4. Clicking **Release** or pressing `Alt+Shift+C` again returns the browser to
   observer mode. The AI can claim a fresh lease and continue from the exact same
   screen.

If you take control and then leave the page unused for five minutes, Relay warns you
and gives control back to the agent. Set `RELAY_CONTROL_IDLE_SECONDS` to change the
time, or to `0` to keep control until you release it.

Human claims always win. A preempted agent receives HTTP 409 on its next heartbeat
or input request, so a well-behaved operator stops immediately.

## Operating the desktop with Coddy or another AI

Coddy reaches the desktop through an internal Streamable HTTP MCP server. Its
`computer` tool exposes screenshot, smooth pointer movement, clicks and drag,
mouse down/up, cursor position, typing, key chords, hold-key, four-direction
scroll, wait, and release-control. Successful pointer moves, clicks, drags, and
button actions update the activity-driven 200% showcase camera; scrolling does
not move or activate it. Camera retargets ease for 240 ms from the currently
visible position. Saved recordings get their own calmer camera, planned after the take.
Click and scroll may
omit coordinates to act at the current pointer. Pointer paths use a friction-like
ease-in/ease-out curve. Text is sent as small blocking deltas of up to 12
Unicode characters, preferring word boundaries, with a 110 ms per-character
delay. MCP clicks and key chords leave a short blocking settle pause so window
and page transitions remain legible. `wait` holds the agent lease so a human
takeover can cancel it. `ui_inspect` returns a bounded AT-SPI tree.

For browser work, Coddy also has a `playwright` MCP server reached through the
lease-gated admission proxy on the computer-mcp listener. Use it for DOM
locators, browser console/network inspection, and browser-level debugging;
use `computer` for the shared OS surface. Playwright attaches to the headed
Chromium window visible in the same framebuffer — the same browser `open_url`
and `apps/open` drive — and keeps its profile in the desktop home directory.

Coddy handles model, session, and tool orchestration while the small Go MCP
process owns the stable computer-use contract. Both run in the desktop container,
so there is one lifecycle to operate while the code boundary remains replaceable.

The same MCP server also publishes a second, bearer-token listener at
`127.0.0.1:8091` so agents outside the container (an editor assistant, another
orchestrator, NusaShell) can operate the desktop with the same tools. Set
`MCP_AUTH_TOKEN` in `.env`; the external listener refuses to start without a
token of at least 16 characters. The token-free internal listener keeps the
pinned Coddy configuration unchanged. See [the API reference](docs/API.md).

The easiest way to connect an outside agent is the [plugin](plugin/README.md). It
brings both MCP servers and two skills. `virtual-desktop` teaches an agent to reuse the
project folder, keep caches and results in their places, and hand control back.
`app-demo` teaches it to plan, record, and check a demo video. The image carries the same
skills in `/home/desktop/.agents/skills`.

For scripts without MCP, `relayctl` wraps lease management, screenshots,
accessibility, input, and installs:

```bash
docker compose exec -T desktop sh -lc '
  export RELAY_OPERATOR_TOKEN="$(cat /run/ai-desktop/operator-token)"
  relayctl status
  relayctl accessibility
  relayctl claim --agent-id demo
  relayctl input --agent-id demo --actions '\''[
    {"type":"move","x":420,"y":260},
    {"type":"click","button":"left"}
  ]'\''
  relayctl release --agent-id demo
'
```

The intended operating loop is accessibility-first, vision as fallback, then a
small action batch followed by observation. Coordinates always refer to the
1440×900 framebuffer, not the browser-scaled canvas. The observer and saved MP4
apply the automatic camera around the current AI pointer without changing that
coordinate contract. The full wire contract is in [the API reference](docs/API.md).

## Installing languages and packages

Inside the desktop, the agent and the human use the same command. It needs no
`sudo` and waits for no approval:

```bash
relay-install go                              # newest Go, through mise
relay-install java@21 node@22                 # chosen versions
relay-install postgresql-client               # Debian package
relay-install ~/Downloads/demo.deb            # local package file
relay-install repo:postgresql postgresql-client-17   # extra signed repository
```

Languages come from [mise](https://mise.jdx.dev/) and live in the desktop user's
home. The Node.js version that ships with the image also runs the bundled
Playwright MCP service, so installing another one does not affect it. Extra
repositories come from Debian's [extrepo](https://extrepo-team.pages.debian.net/)
index, which supplies their signing keys. Its `contrib` and `non-free` entries are
enabled too, so check a package's licence before you redistribute it.

In a project, `relay-install --project go` also writes the exact version to
`mise.toml`. In a clean desktop, `mise install` in that folder brings it back.
Existing files such as `.nvmrc`, `.go-version`, and `.tool-versions` work too.

Every install appears in the activity stream and in
`/var/log/relay-install/installs.jsonl`. System packages are recorded under
`/var/lib/relay` and restored at startup when that state is persisted.

**What this trades away:** package scripts run as root in the container, so an
agent that can install any `.deb` can effectively become root there. Keep Relay on
loopback, and do not use it as a boundary against a hostile package. See
[the architecture notes](docs/ARCHITECTURE.md#runtime-installs).

## Persistence and reset

By default, Relay stores state in the container writable layer. `docker compose
restart` and stop/start keep it, but **container recreation loses it**, including
the workspace, Downloads, browser profile, installed apps, install manifest, and
Coddy conversations. Export anything you need before `down`, rebuild, or
`up --force-recreate`. Separately mounted paths retain their own data.

To opt in to named volumes, use the same Compose project name as your existing
installation and include the override in every lifecycle command:

```bash
docker compose -f compose.yaml -f compose.persist.yaml up -d --build
docker compose -f compose.yaml -f compose.persist.yaml down
```

This uses the existing `desktop-home`, `desktop-state`, and `coddy-state`
volume names within that Compose project. `down` preserves them. To **delete all
three volumes and their data**, explicitly run:

```bash
docker compose -f compose.yaml -f compose.persist.yaml down -v
```

This is irreversible. Switching to disposable mode does not delete old volumes.

## Mount one host project

To work on an existing host project without copying it into the container, set
`RELAY_PROJECT_PATH` to that project's existing directory and enable the project
override. The bind mount appears as `/home/desktop/workspace/host-project` (also
`/workspace/host-project`); edits affect the real host files immediately and
survive container recreation. Startup does not change ownership or permissions
inside this mount. Only mount a project you intend to give the agent access to.

On Linux Docker Engine, match the desktop identity to your host user so new files
have usable ownership:

```bash
export RELAY_PROJECT_PATH="/absolute/path/to/project"
export RELAY_DESKTOP_UID="$(id -u)"
export RELAY_DESKTOP_GID="$(id -g)"
docker compose -f compose.yaml -f compose.project.yaml up -d --build
```

Run these commands from the Relay repository (or use absolute `-f` paths). Use the same files for later Compose
commands. To combine the project mount with persistent desktop state, also add
`-f compose.persist.yaml` before `-f compose.project.yaml`. Without the project
override no host project is mounted.

The source must exist, be a directory, and be writable by the desktop identity;
Compose does not create a missing source. Linux UID/GID settings default to 1000
when omitted; zero, invalid IDs, or IDs already used by another container account
or group are rejected. The mount must already grant that identity access; Relay
does not change host permissions to make it writable. On Docker Desktop for
macOS and Windows, use an absolute host path supported by Docker Desktop and
allow file sharing if required; leave the identity defaults unless your Docker
setup requires otherwise. On WSL, use an absolute path visible to the Docker
engine and use the Linux UID/GID of the user editing the project. Docker Desktop
and Docker in WSL have not yet been tested for this mount. When a project is
shared across Linux and macOS or Windows, install platform-specific dependencies
such as `node_modules` separately for the container rather than assuming host
binaries are compatible.

## Architecture at a glance

```text
browser ── noVNC/WebSocket ──┐
browser ── task/SSE ────────┼── one desktop container
                             ├── Xvfb :0 + XFCE + apps
                             ├── noVNC + bounded control API
                             ├── Go computer MCP (+ Playwright proxy)
                             ├── headed Playwright MCP + shared Chromium
                             └── Coddy + sessions
```

Nginx exposes one loopback origin. x11vnc, the Go MCP process, Coddy, and the AI
input adapter all run under Supervisor and talk to the same X11 session. A
server-side lease arbitrates control. Read [the architecture](docs/ARCHITECTURE.md)
for the tradeoffs against KasmVNC and WebRTC/Selkies.

## Validate a change

```bash
make test       # unit and API behavior
make static     # syntax, Compose, skill, and container invariants
make smoke      # live framebuffer, AT-SPI, input, and handoff checks
```

The manual two-controller walkthrough is in [docs/TESTING.md](docs/TESTING.md).

## Documentation

- [Architecture and design decisions](docs/ARCHITECTURE.md)
- [Operator and handoff API](docs/API.md)
- [Running Coddy with OpenAI-compatible providers](docs/CODDY.md)
- [Testing and manual control handoff](docs/TESTING.md)
- [Implementation specification](docs/SPEC.md)
- [Contributing](CONTRIBUTING.md)

## Project scope

Relay is a community desktop for local experiments and demos. Compose publishes
only to `127.0.0.1`; read the source and adapt the defaults before using it in a
different environment.

This project is released under the [MIT License](LICENSE).
