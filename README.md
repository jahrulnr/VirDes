# VirDes

A virtual desktop where AI agents work and humans can take over anytime, in one Docker
container. Bring your own agent: anything that speaks MCP can drive it.

<p align="center">
  <img src="docs/assets/virdes-showcase.gif" alt="An agent draws a diagram in VirDes and asks for help. A person takes control, adds a box, and hands back. The agent finishes, and its recording shows the same moment.">
</p>

*One session, two views: the page that you watch, and the recording that the agent makes.*

VirDes packages a complete XFCE desktop into one Docker container and streams it
to the browser. An AI can inspect and operate that same session through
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
- Hybrid agent grounding: a short list of on-screen controls that the agent can aim at by
  reference, plus PNG screenshots for visual or canvas-based interfaces.
- Validated XTEST mouse and keyboard input; no arbitrary shell endpoint.
- Chromium, Terminal, and Files included, with one command, `virdes-install`, for
  languages, Debian packages, and local `.deb` files such as Electron apps.
- Headed Playwright MCP controlling the same visible Chromium profile, with
  browser DOM, console, and network debugging available to the agent.
- A calm local `index.html` start page in Chromium, with the empty bookmarks bar
  hidden so the browser opens ready for work.
- Drop files on the page to put them in the desktop's Downloads, and download files from it.
- Open a dev server that runs in the desktop in your own browser, with hot reload.
- A quiet stage with only centered **Take control**; the lease, tools, and
  activity live in a sidebar.
- Two profiles in one image: `dev` for fast daily work, and `demo` for people who watch,
  with slower input and a live view that zooms in on the agent's pointer.
- Screen recordings that need no editing: the camera is planned after the take, holds
  still on what matters, and pauses in which nothing happens are left out.
- A shared `~/workspace` the human can browse, with opt-in persistence for
  home and recorded installs.
- A [plugin](plugin/README.md) for NusaShell, Claude Code, and Codex that brings each agent
  a desktop of its own and the `virtual-desktop` and `app-demo` skills, plus a `virdesctl`
  client for scripts.
- A first-party Go MCP computer server. VirDes itself needs no model or API key.

## Development tools

The desktop image includes Git, OpenSSH client, a C/C++ compiler toolchain,
Node.js 22 with npm and npx, Python 3 with venv and pip, ripgrep, jq, unzip,
and the Mousepad GUI editor. Create a Python virtual environment before
installing project packages. The Node runtime also runs the bundled Playwright
MCP service; changing its system files can break that service.

Anything else is one command away; see
[Installing languages and packages](#installing-languages-and-packages).

## Quick start

You need Docker and Node.js. Install the [plugin](plugin/README.md) in NusaShell, Claude Code,
or Codex. There is nothing to set: each agent gets a desktop of its own at its first call, and
it stops when nobody uses it. For any other MCP client, the [launcher](docs/LAUNCHER.md) does
the same with one command.

Then give your agent a task, for example: "In the VirDes desktop, open example.com and show me
the desktop."

## One desktop with fixed ports

Use this to build from source, or when several agents should share one desktop.

You need Docker Engine with Compose, roughly 3 GB of disk space, and an agent that
supports MCP, such as NusaShell, Claude Code, or Codex.

**1. Start the desktop**

On Ubuntu 23.10 or later, run `export VIRDES_APPARMOR=runc` first, or put it in `.env`.
Otherwise the browser does not start; see
[container isolation](docs/ARCHITECTURE.md#container-isolation).

```bash
git clone https://github.com/jahrulnr/virdes.git
cd virdes
docker compose up -d --build
```

Open <http://127.0.0.1:3000>. It connects by itself: there is no password unless you set
`VNC_PASSWORD`. You start as an observer. Click **Take control** only when you want
your keyboard and pointer to enter the desktop.

**2. Connect your agent**

Add both servers to your MCP client:

| | |
| --- | --- |
| Desktop tools | `http://127.0.0.1:8091/mcp` |
| Browser tools | `http://127.0.0.1:8091/playwright/mcp` |
| Transport | Streamable HTTP |
| Header | `Authorization: Bearer <MCP_AUTH_TOKEN>` |

The local default for `MCP_AUTH_TOKEN` is in [`.env.example`](.env.example). Use a
model that can read images: canvas and many Electron surfaces only show in screenshots.

**3. Give it a task**

For example: "In the VirDes desktop, open example.com and take a screenshot." Watch it
work in the browser page, and press **Take control** at any moment to stop it.

The included tokens are predictable, the page has no password, and the ports are bound to loopback. Anyone who uses this computer, or any program on it, can open the page and take control. Set your own values in `.env` before you publish a port beyond 127.0.0.1:

```bash
cp .env.example .env
# Set VNC_PASSWORD, CONTROL_TOKEN, and MCP_AUTH_TOKEN.
docker compose up -d
```

VirDes rejects a VNC password shorter than 8 characters and an operator token
shorter than 12, and the MCP listener needs a token of at least 16. None is printed in
the container logs.

## Control handoff

Every viewer sees the same framebuffer, windows, and OS cursor. The control model
changes who may send input, not which desktop they are connected to.

1. The browser opens view-only behind a transparent input shield. Its ordinary
   browser cursor remains visible and cannot accidentally reach noVNC.
2. An AI claims a short lease and sends bounded input through the control API.
3. Clicking the centered **Take control** button (or pressing `T`) preempts that AI
   lease, removes the shield, and lets noVNC capture the human pointer, keyboard, and
   clipboard. Lease details and tools stay in the sidebar.
   **Taking control** in the sidebar changes this: *Click* takes control with a click
   anywhere on the screen, and *Locked* keeps everybody out of a demo until you unlock it.
4. Clicking **Release control** (or pressing `Ctrl+Shift+Enter`, also while the
   desktop has the keyboard) returns the browser to observer mode. The AI can claim a fresh lease and
   continue from the exact same screen.

The agent can also ask you to take over, for example to sign in. The page then shows what it
needs below **Take control**. Take control, do that step, and release control, with a note
if you like; or choose **Decline**.

If you take control and then leave the page unused for five minutes, VirDes warns you
and gives control back to the agent. Set `VIRDES_CONTROL_IDLE_SECONDS` to change the
time, or to `0` to keep control until you release it.

Saved recordings and screenshots are listed under **Recordings and screenshots** in the
sidebar, to view or download. All of them together may take 4 GB; after that the oldest
are removed. Set `VIRDES_EVIDENCE_MAX_MB` to change the limit, or to `0` to keep them all.

Human claims always win. A preempted agent receives HTTP 409 on its next heartbeat
or input request, so a well-behaved operator stops immediately.

## What the agent gets

The agent reaches the desktop through a Streamable HTTP MCP server. Its
`computer` tool exposes screenshot, smooth pointer movement, clicks and drag,
mouse down/up, cursor position, typing, key chords, hold-key, four-direction
scroll, wait, and release-control. One call can also carry a list of steps, which
stops at the first failure and returns the resulting screenshot. Click and scroll may
omit coordinates to act at the current pointer. Pointer paths use a friction-like
ease-in/ease-out curve. A click or key chord is followed by a short pause, so the window
or page can react. `wait` holds the agent lease so a human
takeover can cancel it. `ui_inspect` lists the visible windows and
their controls with references that `computer` accepts instead of coordinates.

### Dev and demo

| | `dev` (default) | `demo` |
| --- | --- | --- |
| Typing 1,000 characters | about 7 seconds | about 1 minute |
| Pause after a click or key | 50 ms | 180 ms |
| Live view | the whole screen, always | zooms in 200% on the agent's pointer |
| Browser window | fills the screen | 1100×760, centered |

Set `VIRDES_PROFILE=demo` to start in `demo`, or switch at any time under **Agent speed**
in the sidebar. The agent cannot switch. While a recording runs, the agent always works at
the `demo` pace, so a video made in `dev` is easy to follow too. Saved recordings get
their own camera, planned after the take, in both profiles.

The screen is 1280×720. **Portrait** in the sidebar turns it to 720×1280 and **Landscape** turns it back, without a restart, for example for a vertical video; the agent can do the same when you ask. Set `VIRDES_WIDTH` and `VIRDES_HEIGHT` for another size; a desktop starts in portrait when the height is larger.

### Inside another application

`/embed` shows only the screen and the takeover controls, for a panel in another web
application. Set `VIRDES_EMBED_ORIGINS` to the origins that may show it. With a password set, the application signs the person in with a single-use ticket; without one, the page signs itself in. See
[Embedding the screen](docs/API.md#embedding-the-screen).

For browser work there is a second MCP server, Playwright, reached through a
lease-gated proxy on the same port. Use it for DOM
locators, browser console/network inspection, and browser-level debugging;
use `computer` for the shared OS surface. Playwright attaches to the headed
Chromium window visible in the same framebuffer — the same browser `open_url`
and `apps/open` drive — and keeps its profile in the desktop home directory.

Every request needs the bearer token. The server refuses to start with a token shorter
than 16 characters. See [the API reference](docs/API.md).

The [plugin](plugin/README.md) brings an agent a desktop of its own and two
skills. `virtual-desktop` teaches an agent to reuse the project folder, keep caches and results in their places, and hand control back.
`app-demo` teaches it to plan, record, and check a demo video. The image carries the same
skills in `/home/desktop/.agents/skills`.

For scripts without MCP, `virdesctl` wraps lease management, screenshots,
accessibility, input, and installs:

```bash
docker compose exec -T desktop sh -lc '
  export VIRDES_OPERATOR_TOKEN="$(cat /run/ai-desktop/operator-token)"
  virdesctl status
  virdesctl accessibility
  virdesctl claim --agent-id demo
  virdesctl input --agent-id demo --actions '\''[
    {"type":"move","x":420,"y":260},
    {"type":"click","button":"left"}
  ]'\''
  virdesctl release --agent-id demo
'
```

The intended operating loop is accessibility-first, vision as fallback, then a
small action batch followed by observation. Coordinates always refer to the
framebuffer (1280×720 by default), not the browser-scaled canvas. The observer and saved MP4
apply the automatic camera around the current AI pointer without changing that
coordinate contract. The full wire contract is in [the API reference](docs/API.md).

## Installing languages and packages

Inside the desktop, the agent and the human use the same command. It needs no
`sudo` and waits for no approval:

```bash
virdes-install go                              # newest Go, through mise
virdes-install java@21 node@22                 # chosen versions
virdes-install postgresql-client               # Debian package
virdes-install ~/Downloads/demo.deb            # local package file
virdes-install repo:postgresql postgresql-client-17   # extra signed repository
```

Languages come from [mise](https://mise.jdx.dev/) and live in the desktop user's
home. The Node.js version that ships with the image also runs the bundled
Playwright MCP service, so installing another one does not affect it. Extra
repositories come from Debian's [extrepo](https://extrepo-team.pages.debian.net/)
index, which supplies their signing keys. Its `contrib` and `non-free` entries are
enabled too, so check a package's licence before you redistribute it.

In a project, `virdes-install --project go` also writes the exact version to
`mise.toml`. In a clean desktop, `mise install` in that folder brings it back.
Existing files such as `.nvmrc`, `.go-version`, and `.tool-versions` work too.

Every install appears in the activity stream and in
`/var/log/virdes-install/installs.jsonl`. System packages are recorded under
`/var/lib/virdes` and restored at startup when that state is persisted.

**What this trades away:** package scripts run as root in the container, so an
agent that can install any `.deb` can effectively become root there. Keep VirDes on
loopback, and do not use it as a boundary against a hostile package. See
[the architecture notes](docs/ARCHITECTURE.md#runtime-installs).

## Persistence and reset

By default, VirDes stores state in the container writable layer. `docker compose
restart` and stop/start keep it, but **container recreation loses it**, including
the workspace, Downloads, browser profile, installed apps, and install manifest. Export anything you need before `down`, rebuild, or
`up --force-recreate`. Separately mounted paths retain their own data.

To opt in to named volumes, use the same Compose project name as your existing
installation and include the override in every lifecycle command:

```bash
docker compose -f compose.yaml -f compose.persist.yaml up -d --build
docker compose -f compose.yaml -f compose.persist.yaml down
```

This uses the existing `desktop-home` and `desktop-state` volume names within that
Compose project. `down` preserves them. To **delete both volumes and their data**,
explicitly run:

```bash
docker compose -f compose.yaml -f compose.persist.yaml down -v
```

This is irreversible. Switching to disposable mode does not delete old volumes.

Older versions shipped an agent named Coddy and kept its conversations in a third
volume, `coddy-state`. VirDes no longer uses or deletes it. If you do not need those
conversations, find it with `docker volume ls` and remove it yourself.

## Mount one host project

To work on an existing host project without copying it into the container, set
`VIRDES_PROJECT_PATH` to that project's existing directory and enable the project
override. The bind mount appears as `/home/desktop/workspace/host-project` (also
`/workspace/host-project`); edits affect the real host files immediately and
survive container recreation. Startup does not change ownership or permissions
inside this mount. Only mount a project you intend to give the agent access to.

On Linux Docker Engine, match the desktop identity to your host user so new files
have usable ownership:

```bash
export VIRDES_PROJECT_PATH="/absolute/path/to/project"
export VIRDES_DESKTOP_UID="$(id -u)"
export VIRDES_DESKTOP_GID="$(id -g)"
docker compose -f compose.yaml -f compose.project.yaml up -d --build
```

Run these commands from the VirDes repository (or use absolute `-f` paths). Use the same files for later Compose
commands. To combine the project mount with persistent desktop state, also add
`-f compose.persist.yaml` before `-f compose.project.yaml`. Without the project
override no host project is mounted.

The source must exist, be a directory, and be writable by the desktop identity;
Compose does not create a missing source. Linux UID/GID settings default to 1000
when omitted; zero, invalid IDs, or IDs already used by another container account
or group are rejected. The mount must already grant that identity access; VirDes
does not change host permissions to make it writable. On Docker Desktop for
macOS and Windows, use an absolute host path supported by Docker Desktop and
allow file sharing if required; leave the identity defaults unless your Docker
setup requires otherwise. On WSL, use an absolute path visible to the Docker
engine and use the Linux UID/GID of the user editing the project. Docker Desktop
and Docker in WSL have not yet been tested for this mount. When a project is
shared across Linux and macOS or Windows, install platform-specific dependencies
such as `node_modules` separately for the container rather than assuming host
binaries are compatible.

## Docker inside the desktop

Off by default. Turn it on when an agent should build and run projects that need `docker`
or `docker compose`:

```bash
docker compose -f compose.yaml -f compose.containers.yaml up -d
```

Add the other `compose.*.yaml` files as usual. With the [launcher](docs/LAUNCHER.md), set
`VIRDES_CONTAINERS=true` instead; it applies to new desktops.

The desktop then installs its own rootless Docker at the first start. This takes about half
a minute and 400 MB of disk, and Docker needs about 250 MB of memory while the desktop runs.
Your computer's Docker is not reachable from the desktop. Ports that a project publishes
appear in the desktop like those of any other server. Limits for memory and CPU in a
`compose.yaml` have no effect there, and containers with `--privileged` do not start. The images live in the volume `desktop-docker`;
`docker compose down -v` with the same files deletes it.

> [!WARNING]
> This weakens the wall between the desktop and your computer. Inner containers need the
> desktop's `/proc` without Docker's protection (`systempaths=unconfined`). A program that
> becomes **root in the desktop** could then become root on the computer that runs Docker.
> On Docker Desktop, that is Docker's virtual machine. The agent works without root, and
> `virdes-install` refuses local `.deb` files in this mode, because their scripts run as
> root. This stops mistakes, not a determined attacker. Use it only for projects that you
> would also run directly on your computer.

Tested with Docker Engine on Debian 13 (amd64) and Ubuntu 24.04 (amd64 and arm64). Not
tested with Docker Desktop or WSL.

## Architecture at a glance

```text
browser ── noVNC/WebSocket ──┐
your agent ── MCP + token ──┼── one desktop container
                             ├── Xvfb :0 + XFCE + apps
                             ├── noVNC + bounded control API
                             ├── Go computer MCP (+ Playwright proxy)
                             └── headed Playwright MCP + shared Chromium
```

Two loopback ports are published: nginx for the browser page and the token-protected MCP
server for agents. x11vnc, the Go MCP process, and the input adapter run under Supervisor and talk to the same X11 session. A
server-side lease arbitrates control. Read [the architecture](docs/ARCHITECTURE.md)
for the tradeoffs against KasmVNC and WebRTC streaming.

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
- [Plugin for NusaShell, Claude Code, and Codex](plugin/README.md)
- [The launcher: one desktop for each agent](docs/LAUNCHER.md)
- [Host integration contract, for applications that install and start VirDes](docs/INTEGRATION.md)
- [Testing and manual control handoff](docs/TESTING.md)
- [Releasing the image, and running a released version](docs/RELEASING.md)
- [Implementation specification](docs/SPEC.md)
- [Contributing](CONTRIBUTING.md)

## Project scope

VirDes is a community desktop for local experiments and demos. Compose publishes
only to `127.0.0.1`; read the source and adapt the defaults before using it in a
different environment.

This project is released under the [MIT License](LICENSE).
