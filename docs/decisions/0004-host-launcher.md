# ADR 0004: A launcher on the host gives each agent a desktop

- Status: accepted
- Date: 2026-12-25

## Context

One desktop with fixed ports serves one agent at a time. An owner who works in several rooms
needs one for each, without keeping them all running. Each user has a different Docker:
Engine, Desktop, inside WSL, with or without sudo.

## Decision

1. **A stdio MCP server on the host.** MCP clients start one process per agent session, so a
   session maps to a desktop without any registration.
2. **It runs the `docker` program**, not the Docker API. Contexts, Docker Desktop, WSL, and
   registry logins then work the way the user set them up, and there is no new dependency.
3. **The tools are listed before a desktop exists.** The desktop tools come from the same Go
   code that runs in the container. The browser tools are a stored answer of the pinned
   Playwright version, which the smoke test compares. We do not depend on
   `tools/list_changed`, which some clients ignore.
4. **The desktop stops itself.** It knows what "in use" means: control, recordings, viewers.
   A second container that watches connections, like Ryuk of Testcontainers, needs the
   Docker socket and does not work rootless. Stopping when the MCP connection closes would
   be wrong: host applications restart idle agent processes in the middle of a conversation.
5. **Stop, never delete.** Only a person deletes a desktop.

## Consequences

- Stopped desktops use disk space until the user removes them. `virdes list` shows them.
- Without a session id from the client, a resumed session has to choose its desktop.
- The project folder of the host is not in the desktop yet.
