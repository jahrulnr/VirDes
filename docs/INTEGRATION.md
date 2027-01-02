# Host integration contract

For an application that installs, starts, shows, and stops the desktop for its user. It
needs this document and a published image, not the source of VirDes. The commands use the
`docker` program; the Docker API works the same way.

`tests/integration-check.py` runs every `bash` block below in order, in one shell, on a
real Docker.

The [launcher](LAUNCHER.md) already does most of this for agents that can start a stdio MCP
server: it finds Docker, starts one desktop for each session, and stops unused ones. Give it
a fixed id for each conversation in `VIRDES_SESSION`. Follow this document when your
application shows the screen itself or needs its own rules.

## 1. Is Docker usable?

```bash
docker version --format '{{.Server.Version}} {{.Server.Os}}/{{.Server.Arch}}'
```

| Result | Meaning | What to tell the user |
| --- | --- | --- |
| The program does not exist | Not installed | Install Docker Desktop, or Docker Engine on Linux |
| Error with `permission denied` | Installed, but this user may not use it | On Linux, add the user to the `docker` group and log in again |
| Any other error, such as `Cannot connect to the Docker daemon` | Installed, not running | Start Docker |
| `linux/amd64` or `linux/arm64` | Ready | |
| `windows/…` | Docker runs Windows containers | Switch Docker Desktop to Linux containers |

| | |
| --- | --- |
| Memory | About 0.7 GB with one browser page open; plan 2 GB or more for work |
| Download | About 770 MB for amd64, 740 MB for arm64 |
| Disk | About 2.1 GB for the image, plus what the user installs and records |
| Tested | Docker Engine 26.1 on Debian 13 (amd64), 28.0 on Ubuntu 24.04 (amd64 and arm64) |
| Not tested | Docker Desktop on macOS and Windows, Docker in WSL, other versions |

In WSL, run `docker` inside the distribution that has it.

## 2. Install

Choose one exact version and keep it in your settings. Never use a floating tag. `NAME` is
how you find your container again, so make it your own.

```bash
IMAGE=${VIRDES_IMAGE:-ghcr.io/jahrulnr/virdes:0.2.0}
NAME=${VIRDES_NAME:-myapp-virdes}
docker pull "$IMAGE"
```

Make three different random secrets once per install, and keep them where your application
keeps passwords. Never use the examples from `compose.yaml` or `.env.example`; they are
public.

```bash
SECRETS=${VIRDES_SECRETS:-$HOME/.config/myapp/virdes.env}
mkdir -p "$(dirname "$SECRETS")"
if [ ! -e "$SECRETS" ]; then
  (umask 077; for key in VNC_PASSWORD CONTROL_TOKEN VIRDES_MCP_TOKEN; do
    echo "$key=$(od -An -N24 -tx1 /dev/urandom | tr -d ' \n')"
  done > "$SECRETS")
fi
. "$SECRETS"
```

| Secret | Who uses it | For |
| --- | --- | --- |
| `VNC_PASSWORD` | Your server only | Tickets for the embedded screen, and everything that needs a person |
| `CONTROL_TOKEN` | Your server only | `/api/v1` as an operator |
| `VIRDES_MCP_TOKEN` | The agent's MCP client | The tools |

The page needs no password unless `VNC_PASSWORD` is set. An application that embeds the screen sets it, as above: tickets need it.

VNC itself only compares the first eight characters of its password. The port is on
loopback, so this matters only when you forward it.

## 3. Create and start

This block is safe to run again. It starts the container that exists, or creates it.

```bash
if docker container inspect "$NAME" >/dev/null 2>&1; then
  docker start "$NAME"
else
  docker run --detach --name "$NAME" --init --restart unless-stopped \
    --publish 127.0.0.1::8080 --publish 127.0.0.1::8091 \
    --env-file "$SECRETS" \
    --env VIRDES_EMBED_ORIGINS="${VIRDES_EMBED_ORIGINS:-}" \
    --volume "$NAME-home:/home/desktop" --volume "$NAME-state:/var/lib/virdes" \
    --shm-size 1g \
    --security-opt seccomp=unconfined --security-opt "apparmor=${VIRDES_APPARMOR:-unconfined}" \
    --cap-drop AUDIT_WRITE --cap-drop MKNOD --cap-drop NET_RAW \
    "$IMAGE"
fi
```

- **Ports.** `127.0.0.1::8080` lets Docker pick a free port, so nothing collides with 3000
  or 8091. The ports can change on every start; read them each time, as in step 4.
  Always keep `127.0.0.1`: the desktop is not made for an open network.
- **Two volumes** keep the home folder and the installed programs through an update.
  Leave both out for a disposable desktop; then removing the container deletes everything.
- **`seccomp` and `apparmor`** are needed for Chromium's own sandbox. See
  [container isolation](ARCHITECTURE.md#container-isolation) for what this gives up.
  On a Linux host where `/proc/sys/kernel/apparmor_restrict_unprivileged_userns` is `1`, such
  as Ubuntu 23.10 and later, set `VIRDES_APPARMOR=runc`. Otherwise the browser does not start.
- **`VIRDES_EMBED_ORIGINS`** lists the origins of your own pages that show the screen.
- Other settings, such as the screen size and `VIRDES_PROFILE`, are in `compose.yaml`.
  All settings are fixed when the container is created. To change one, remove the container
  and create it again; the volumes keep the data.
- A project folder is an extra mount, with its own rules; see
  [Mount one host project](../README.md#mount-one-host-project).

## 4. Wait until it is ready

```bash
SCREEN=http://$(docker port "$NAME" 8080/tcp)
TOOLS=http://$(docker port "$NAME" 8091/tcp)
for attempt in $(seq "${VIRDES_WAIT_SECONDS:-120}"); do
  [ "$(docker inspect --format '{{.State.Health.Status}}' "$NAME")" = healthy ] && break
  sleep 1
done
curl --fail --silent "$SCREEN/api/v1/health"
```

`healthy` means that both the screen and the tools answer. It took 5 to 10 seconds here,
and takes longer when a new container first installs the user's programs again. When it
does not come, show the end of `docker logs`; it contains none of the secrets. A container
that keeps `restarting` with exit code 64 has a wrong setting, and the log says which one.

`version` in the answer is the version that really runs. Compatibility rules:

- Before 1.0, a new middle number (`0.2` → `0.3`) may break this contract. A new last
  number does not. From 1.0 on, only a new first number may.
- New fields, events, tools, and error codes can appear at any time; ignore what you do
  not know.
- The messages of the embedded screen have their own number, `virdes`, in
  [`GET /api/v1/embed`](API.md#embedding-the-screen).

## 5. Connect the agent

Two Streamable HTTP servers with the header `Authorization: Bearer <VIRDES_MCP_TOKEN>`:

| Server | URL |
| --- | --- |
| Desktop: screen, input, recording, terminal, `ask_human` | `$TOOLS/mcp` |
| Browser: Playwright tools in the same visible Chromium | `$TOOLS/playwright/mcp` |

```bash
curl --fail --silent "$TOOLS/mcp" \
  --header "Authorization: Bearer $VIRDES_MCP_TOKEN" \
  --header 'Content-Type: application/json' \
  --header 'Accept: application/json, text/event-stream' \
  --data '{"jsonrpc":"2.0","id":1,"method":"tools/call","params":{"name":"desktop_info","arguments":{}}}'
```

- A single tool call can take up to two minutes; set your client's timeout above that.
- Give the agent the [`virtual-desktop` skill](../plugin/skills/virtual-desktop/SKILL.md).
  Clients without skills get its short form in `desktop_info`.
- The [plugin](../plugin/README.md) starts other desktops through the launcher. Use the plugin
  or your own registration, not both.

## 6. Show the screen and the results

Your server calls these with `$SCREEN`. *Operator* is `Authorization: Bearer
<CONTROL_TOKEN>`, *person* is `X-Human-Control-Token: <VNC_PASSWORD>`.

| For | Route | Needs | Details |
| --- | --- | --- | --- |
| Screen in your own page | `/embed` with `POST /api/v1/embed/tickets` | person | [Embedding](API.md#embedding-the-screen) |
| Who has control | `GET /api/v1/control`, `GET /api/v1/events/stream` | nothing | [Health and lease](API.md#health-and-lease) |
| The agent asks for a person | event `handoff.requested`, then `GET /api/v1/handoff` | operator | [Ask a person](API.md#ask-a-person-to-take-over) |
| Put a file into Downloads | `POST /api/v1/files/upload` | person | [Files](API.md#files) |
| Open a dev server of the desktop in the browser | `GET /api/v1/previews`, `POST /api/v1/previews/open` | person | [Web apps](API.md#web-apps) |
| Recordings and screenshots | `GET /api/v1/evidence` | operator | [Evidence](API.md#evidence) |
| Disk usage and cleanup | `GET` and `POST /api/v1/storage` | operator | [Disk cleanup](API.md#disk-cleanup) |

```bash
curl --fail --silent --request POST "$SCREEN/api/v1/embed/tickets" \
  --header "X-Human-Control-Token: $VNC_PASSWORD" \
  --header 'Content-Type: application/json' --data '{}' >/dev/null
curl --fail --silent "$SCREEN/api/v1/evidence" --header "Authorization: Bearer $CONTROL_TOKEN"
curl --fail --silent "$SCREEN/api/v1/storage" --header "Authorization: Bearer $CONTROL_TOKEN" >/dev/null
```

Errors look like `{"error": {"code", "message"}}`. Decide by `code`; `message` is for
people and can change.

| Code | Status | What to do |
| --- | --- | --- |
| `UNAUTHORIZED`, `HUMAN_AUTH_REQUIRED` | 401, 403 | Wrong secret. Do not repeat |
| `TICKET_REFUSED` | 403 | Get a new ticket |
| `CONTROL_CONFLICT`, `OBSERVATION_PAUSED` | 409 | A person or another agent has control. Wait |
| `CONTROL_LOCKED` | 409 | A person locked control. Show them how to unlock it |
| `STORAGE_BUSY` | 409 | A cleanup runs. Read its state instead |
| `OBSERVE_AGAIN` | 410 | An element reference is old. Look at the screen again |
| `NOT_FOUND`, `BAD_REQUEST`, `BAD_JSON`, `PAYLOAD_TOO_LARGE`, `VALIDATION_ERROR` | 404, 400, 413, 422 | Correct the request |
| `UPLOAD_INCOMPLETE` | 400 | The connection broke. Send the file again |
| `DISK_FULL` | 507 | Tell the user; offer the cleanup |
| `DEPENDENCY_UNAVAILABLE` | 503 | A part of the desktop does not answer. Try again shortly |
| `INTERNAL_ERROR` | 500 | Report it |

## 7. Stop, update, remove

| Step | Files, logins, installed programs | Open windows and running programs |
| --- | --- | --- |
| Stop and start | Kept | Gone |
| Update, with the two volumes | Kept; programs are installed again at the next start | Gone |
| Update, without volumes | **Gone** | Gone |
| Remove, with the volumes | **Gone** | Gone |

Stop. `--restart unless-stopped` keeps it stopped, also after a reboot:

```bash
docker stop "$NAME"
```

To stop an unused desktop automatically, create it with
`--env VIRDES_IDLE_STOP_SECONDS=900` and with `--restart no`. Your own polling must read
`/api/v1/health` without a token, because every request with a token counts as use.

Update: pull the new version, remove the old container, and run step 3 again with the new
`IMAGE`. Do this only when no one has control and no recording runs (`control.owner` and
`recording.active` in the health answer).

```bash
docker rm --force "$NAME"
```

Remove for good. This deletes the user's files in the desktop, so ask first:

```bash
docker rm --force "$NAME" 2>/dev/null || true
docker volume rm "$NAME-home" "$NAME-state"
docker image rm "$IMAGE"
rm "$SECRETS"
```

## Who may use it

This is an isolated desktop, not the user's own screen. Still, it can hold accounts that
the user logged in to, and a mounted project. Decide on purpose who gets the tools:

- The user's own threads and automations: allowed.
- Messages from outside contacts, and agents that act on them: refused.
- Leave `ask_human` on for runs without a person. The request waits up to 15 minutes, and
  you can forward it as a notification.
- Never give an agent `VNC_PASSWORD`. With it, an agent could act as the person.
