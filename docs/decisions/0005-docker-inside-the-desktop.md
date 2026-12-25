# ADR 0005: Rootless Docker inside the desktop, off by default

- Status: accepted
- Date: 2026-12-25

## Context

Agents work on projects that need `docker compose`. The desktop must not get the host's
Docker socket or `--privileged`.

## Decision

`compose.containers.yaml`, or `VIRDES_CONTAINERS=true` for the launcher, turns on a rootless
Docker that runs as the desktop user. It is installed at the first start and is not in the
image. Its data is in a volume, because Docker cannot stack its layers on those of the
desktop.

Podman was tested too and is smaller. But without systemd its health checks never run, and
the `podman-compose` of Debian 12 ignores `depends_on: condition: service_healthy`. A
project's own `compose.yaml` has to work unchanged.

## Consequences

- A container needs its own `/proc`, which the kernel allows only with
  `systempaths=unconfined`. Root in the desktop can then write kernel settings of the host
  and take it over. The default therefore stays without it.
- In this mode `virdes-install` refuses local `.deb` files, whose scripts run as root. This
  prevents accidents. It is not a wall against an attacker.
- About 400 MB of disk and 250 MB of memory for each desktop that uses it.
- No limits for memory and CPU, and no privileged containers inside.
