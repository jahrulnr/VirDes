# Connect to the desktop

Read this when the desktop tools are missing, refuse the token, or do not answer.
Run these commands on the user's computer.

1. Check whether it is running. The default address is `http://127.0.0.1:8091`; use
   the one from the plugin settings if it differs.

   ```bash
   curl -sS -o /dev/null -w '%{http_code}\n' http://127.0.0.1:8091/healthz
   ```

   - `401` or `200`: it is running. If the tools still fail, the plugin's token does
     not match the desktop's `MCP_AUTH_TOKEN`. Ask the user to correct the setting;
     do not search for the token yourself.
   - Connection refused: it is not running. Continue with step 2.

2. Find the Relay repository, the folder whose `compose.yaml` has a `desktop` service
   with the image `relay-ai-desktop:local`, or a released image in `RELAY_IMAGE`. Ask the user if it is not obvious.

3. See whether the image exists:

   ```bash
   docker image inspect "${RELAY_IMAGE:-relay-ai-desktop:local}" --format '{{.Created}}'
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
