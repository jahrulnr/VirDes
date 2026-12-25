# Agent guide

VirDes is a single-container Linux desktop for human–agent collaboration: noVNC
streaming, lease-based control handoff, bounded X11 input, AT-SPI grounding, and
a Go MCP computer server that external agents drive.

## Layout

- `desktop/control/` — control API, leases, validated input (`xdotool`), recording, tmux bridge, metrics/SSE
- `desktop/broker/` — root install broker and the `virdes-install` command (apt, `.deb`, extrepo, mise)
- `computer-mcp/` — Go MCP `computer`, `ui_inspect`, `ask_human`, `record_screen`, and `terminal` tools;
  `cmd/virdes` + `internal/launcher` run on the host and start a desktop per agent (`docs/LAUNCHER.md`)
- `web/` — browser shell (noVNC embed, sidebar with desktop controls, handoff UI)
- `plugin/` — installable plugin: MCP connection and the `virtual-desktop` and `app-demo` skills
- `tests/` — Python unit tests, static invariants, container smoke

## Conventions

- Python 3 standard library in control services; no extra runtime deps there.
- Agent input is typed JSON actions, never shell strings.
- Human control always preempts agent control (HTTP 409 on conflict).
- Community defaults bind Compose to `127.0.0.1`; treat tokens as secrets when
  exposing beyond loopback.
- One skill source: `plugin/skills`. The image build copies it into
  `~/.agents/skills`; never add a second copy to the repository.

## Validate changes

```bash
make test      # unit + Go + web tests
make static    # syntax, compose, skill, and layout invariants
make smoke     # live container framebuffer, input, and handoff (needs Docker)
make native-smoke  # Docker-less Xvfb :99 stack for host environments
```

Manual handoff checklist: `docs/TESTING.md`.

## Operating loop for agents

1. Start with MCP `desktop_info` (or `runtime_status` + `GET /api/v1/health`) for
   display size, lease, uptime, recording, and streaming backend.
2. `ui_inspect` MCP tool (or `GET /api/v1/accessibility`) for structure; fall
   back to a screenshot when canvas / Electron surfaces lack AT-SPI detail.
3. Screenshot with MCP `computer action=screenshot`; the image content block is
   the raw, unzoomed 1440×900 framebuffer (the camera only affects the
   observer view and saved recordings). Pass `save_path` (absolute `.png` or
   bare filename → `~/Downloads/screenshots/` in the desktop) to persist a
   frame — saves under that dir return a `downloadPath`, fetchable via
   `GET /api/v1/screenshots/{name}` (also proxied on the MCP listeners).
4. `claim` agent lease, small action batch, observe again.
5. `heartbeat` every ~8s during long turns; `release` when handing back. Use MCP
   `computer action=wait_for_idle` (default 30s, max 110s) to wait until no
   agent or human holds the lease (e.g. after triggering another agent's turn).
6. `GET /api/v1/events` or `/api/v1/events/stream` for handoff and control activity when debugging.
7. Use MCP `terminal` for bounded tmux shell work. Shells run as the desktop
   user and can open GUI applications in the desktop session. Prefer `computer
   action=open_url url=...` for browser windows to preserve the canonical
   window placement. Use `record_screen` only after human confirmation. `SAVE_RECORDING` stops capture
   immediately and renders
   in the background for long takes: when it answers with a `rendering` status,
   poll `record_screen RENDER_STATUS` (or `GET /api/v1/recording`, field
   `render`) until it reports `saved` or `failed`. On `failed` (or a
   `recording failed`/`SAVE_RECORDING` error), call `record_screen RECOVERY`
   (or `GET /api/v1/recording/recovery`) for the retained raw `.source.mp4`,
   fetch it via `GET /api/v1/recordings/<raw name>` with the MCP or operator token,
   and render or trim it manually. The camera of a saved recording is planned after
   the take and long pauses are left out; do not crop, zoom, or speed up the video.

Coordinates are always framebuffer pixels (default 1440×900), not browser scale.
