# The launcher: one desktop for each agent

`virdes` is a small program for the user's computer, outside Docker. An agent
application starts it as an MCP server. It finds Docker, starts a desktop when the agent
needs one, and passes the tool calls on. Several agents can work at the same time, each on
its own screen.

Use `compose.yaml` instead when you want one desktop with fixed ports that you start
yourself.

## Set it up

In NusaShell, Claude Code, and Codex, install the [plugin](../plugin/README.md): it starts the
launcher and brings the skills. The rest of this section is for other applications, and for
your own [settings](#settings).

You need Docker, and Node.js 18 or later, or uv. Add the launcher to the agent application as
a stdio MCP server:

```bash
URL=https://github.com/jahrulnr/virdes/releases/download/v0.2.0/virdes-0.2.0.tgz
claude mcp add virdes -- npx -y "$URL"     # Claude Code
codex mcp add virdes -- npx -y "$URL"      # Codex
nusashell mcp add virdes -- npx -y "$URL"  # NusaShell
```

In an application with a settings file:

```json
{ "mcpServers": { "virdes": { "command": "npx", "args": ["-y", "https://github.com/jahrulnr/virdes/releases/download/v0.2.0/virdes-0.2.0.tgz"] } } }
```

The launcher starts the desktop image of its own version. The first tool call downloads
it, about 770 MB. To do that before, run `npx -y "$URL" setup`; it also checks Docker.

Everything is on the [releases page](https://github.com/jahrulnr/virdes/releases); nothing is
on npm or PyPI. **Do not shorten the command to `npx virdes` or `uvx virdes`:** a package with
that name there is not from this project.

| You have | Command |
| --- | --- |
| Node.js on Windows, when the application cannot start `npx` | The same with `cmd /c` before it |
| uv | `uvx --no-index --find-links https://github.com/jahrulnr/virdes/releases/expanded_assets/v0.2.0 virdes` |
| Neither | The full path of the program for your system from the releases page. Compare it with `SHA256SUMS` |
| This repository and Go 1.25 | `docker compose build && make launcher`, then the full path of `dist/virdes` |

On Linux and macOS, make a downloaded program executable with `chmod +x`. The programs are
not signed. macOS and Windows can warn about one that you downloaded
with a browser.

Do not add it when the plugin is on, or the agent sees two desktops.

## What happens

```mermaid
sequenceDiagram
    participant A as Agent
    participant L as virdes
    participant D as Docker
    participant V as Desktop
    actor U as User
    A->>L: list the tools
    L-->>A: tools, without starting anything
    A->>L: first tool call
    L->>D: which Docker? a desktop of this session?
    L->>D: start the old one, or create a new one
    D->>V: run
    L->>V: tool call
    V-->>A: result
    A->>L: desktop_manage show
    L->>U: open the page, signed in
    Note over V: nobody uses it for 15 minutes
    V->>V: stops itself, files stay
    A->>L: next tool call
    L->>D: start it again
```

- **Which desktop.** A session that is resumed gets its own desktop back. The launcher
  recognizes it by `VIRDES_SESSION`, or by the session id that Claude Code provides. Other
  applications give no id. When there are already desktops from the same folder, the
  launcher then asks the agent to choose one or to start a new one. It never takes one by
  itself, because two agents can work in the same folder.
- **Automatic stop.** The desktop counts the time since its last use and stops itself. In
  use means: a tool call, an agent or a person in control, a visible desktop page, an open
  request for a person, a previewed web app, and a recording that runs or renders. A
  command that only runs in a terminal does not count. It also works when the agent or the
  launcher was killed.
- **Files stay** in a stopped desktop. Only `virdes remove` deletes one. Nothing is mounted
  from the host, unless you set `VIRDES_PROJECT`.
- **First start.** The image is downloaded in the background. Tool calls answer with the
  progress meanwhile. `virdes setup` does it in advance.
- **Only its own containers.** They have the label `virdes.desktop`. All others are never
  listed, stopped, or removed.

## Commands

| Command | |
| --- | --- |
| `virdes setup` | Check Docker and download the image |
| `virdes list` | Show the desktops |
| `virdes view [NAME]` | Open a desktop in the browser. Starts it when necessary |
| `virdes stop NAME` | Stop it and keep its files |
| `virdes remove NAME` | Delete it with everything in it, after a question |

## Settings

Environment variables of the MCP server:

| Setting | Default | |
| --- | --- | --- |
| `VIRDES_IDLE_STOP_SECONDS` | `900` | Stop an unused desktop after this time |
| `VIRDES_MAX_DESKTOPS` | `3` | How many may run at once. Each needs about 600 MB of memory with a browser open |
| `VIRDES_DOCKER` | search | How to run Docker, see below |
| `VIRDES_APPARMOR` | chosen | AppArmor profile of a new desktop. On Ubuntu 23.10 and later `runc`, elsewhere `unconfined` |
| `VIRDES_IMAGE` | the launcher's own version | Another image |
| `VIRDES_PROJECT` | `off` | `read` or `write` shows the project folder in new desktops, see below |
| `VIRDES_CONTAINERS` | `false` | `true` gives new desktops their own Docker. Read [Docker inside the desktop](../README.md#docker-inside-the-desktop) first |
| `VIRDES_SESSION` | | For host applications: a fixed id for each conversation |
| `VIRDES_PASSWORD` | none | Ask for this password on the desktop page, 8 characters or more |

`VIRDES_WIDTH`, `VIRDES_HEIGHT`, `VIRDES_PROFILE`, `VIRDES_TAKEOVER`,
`VIRDES_CONTROL_IDLE_SECONDS`, `VIRDES_EMBED_ORIGINS`, `VIRDES_UPLOAD_MAX_MB`, and
`VIRDES_EVIDENCE_MAX_MB` go to every new desktop with the meaning they have in
`compose.yaml`.

## The project folder in the desktop

By default a desktop sees no folder of your computer. With `VIRDES_PROJECT`, a new desktop
shows the folder in which the agent application started the launcher, normally the open
project, as `~/workspace/host-project`:

- `read`: the desktop can read it and not change it.
- `write`: it is the same folder. **Everything that runs in the desktop can change and
  delete your files there.** Use it for projects under version control.

The home folder, folders of the system, and personal folders such as `~/Downloads` or
`~/.config` are never mounted, also not through a symbolic link. The desktop then starts
without the folder and tells the agent why. Docker cannot add a folder to a desktop that
exists: after a change of the setting, ask the agent for a new desktop.

On Linux, files that the desktop writes belong to you. On the other systems, this and the
sharing of folders are up to Docker Desktop, and it is not tested there.

## Finding Docker

The launcher runs the `docker` program, so contexts and registry logins work as usual. It
looks in `PATH` and in the usual folders of Docker Desktop. On Windows it also tries
`docker` in the default WSL distribution. When Docker cannot be used, the first tool call
tells the agent what the user can do.

| Situation | Setting |
| --- | --- |
| Docker needs `sudo` | `VIRDES_DOCKER="sudo -n docker"`. Works only when sudo asks for no password. Membership in the `docker` group is simpler |
| Docker in another WSL distribution | `VIRDES_DOCKER="wsl.exe -d Ubuntu docker"` |

Docker on another computer does not work: the desktops listen on that computer's loopback
address only.

| Platform | Tested |
| --- | --- |
| Docker Engine on Linux: Debian 13 (amd64), Ubuntu 24.04 (amd64, arm64) | Yes |
| Windows, macOS (Intel, Apple) | Only that the program starts, lists its tools, and says what is wrong with Docker. No desktop |
| Docker Desktop, Docker in WSL | No |

## Who may do what

The desktop page has no password. Its port listens on this computer only, so **any user
or program on this computer can open it and take control**, an agent with a shell
included. Websites in your browser, programs inside the desktop, and other
containers cannot. This is tested on Docker Engine on Linux; on Docker Desktop
a program inside the desktop may reach the page through `host.docker.internal`,
so set a password there if that matters to you. Set
`VIRDES_PASSWORD` to make the page ask for a password; `desktop_manage show` and
`virdes view` then open it with a ticket that works once, and never show it to the agent.

Every desktop has its own random tokens for the API and the tools. The launcher keeps no
copy; it reads them from Docker. A desktop that an earlier version made keeps the random
password it got: open it with `virdes view` or `desktop_manage show`, or remove it.
