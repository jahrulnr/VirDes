# Connect to the desktop

Read this when the desktop tools are missing, refuse the token, or do not answer.
Run these commands on the user's computer.

**The desktop tools include `desktop_manage`:** they come from the launcher. Do not follow the
steps below. Its error messages say what is wrong with Docker and what the user can do;
`desktop_manage` with `status` shows the rest. Tell the user, and do not change their Docker
yourself.

**There are no desktop tools at all, and the user has the VirDes plugin:** the launcher did not
start. It needs Node.js 18 or later and, the first time, the internet. This shows the reason:

```bash
npx -y https://github.com/jahrulnr/virdes/releases/download/v0.2.0/virdes-0.2.0.tgz setup
```

It also checks Docker and downloads the desktop image, about 770 MB, so tell the user before
you run it. Afterwards, the user reconnects the plugin or starts a new session.

**The user runs one desktop with fixed ports, from the VirDes repository:**

1. Check whether it is running. The default address is `http://127.0.0.1:8091`; use
   the one from the user's MCP settings if it differs.

   ```bash
   curl -sS -o /dev/null -w '%{http_code}\n' http://127.0.0.1:8091/healthz
   ```

   - `401` or `200`: it is running. If the tools still fail, the token in the
     MCP settings does not match the desktop's `MCP_AUTH_TOKEN`. Ask the user to correct the setting;
     do not search for the token yourself.
   - Connection refused: it is not running. Continue with step 2.

2. Find the VirDes repository, the folder whose `compose.yaml` has a `desktop` service
   with the image `virdes:local`, or a released image in `VIRDES_IMAGE`. Ask the user if it is not obvious.

3. See whether the image exists:

   ```bash
   docker image inspect "${VIRDES_IMAGE:-virdes:local}" --format '{{.Created}}'
   ```

   - It exists: start the desktop with `docker compose up -d` in that repository. If
     the user works on a mounted project, use the command in the README section
     "Mount one host project" instead, or the project will not be there.
   - It does not exist: the first build downloads a lot and needs several gigabytes
     of disk. Tell the user, and start it only after they agree.

4. Wait until `docker compose ps` shows the service as healthy, then call
   `desktop_info`. Some clients connect to MCP servers only at the start of a session,
   so the tools may need a reconnect or a new session.

If the tools still do not work, stop and tell the user what you found. Do not work in
the desktop through `docker exec` or its folders on the host instead: that skips the
control handoff, so the user can no longer stop you by taking over, and it leaves
files the desktop user cannot change.

Never recreate or remove a running desktop to fix a connection. That deletes
everything in it that is not mounted.
