# README showcase

Makes `docs/assets/virdes-showcase.gif`. It is not part of VirDes itself.

`capture.mjs` plays one real session and records it from both sides at once: the web page,
as a person sees it, and the agent's own recording. A script stands in for the agent and the
person, but nothing is staged on screen: the agent's input goes through the MCP server, and
the takeover through the page. `render.sh` puts both clips together with
[Remotion](https://www.remotion.dev). Clips are cut, never sped up.

You need Docker, Node.js, and ffmpeg. Clips and packages (about 300 MB) go to
`~/.cache/virdes-video`; set `VIRDES_VIDEO_DIR` to change that. Remotion downloads a browser of
its own, unless `VIRDES_VIDEO_BROWSER` names a headless Chromium.

```bash
export VIRDES_VIDEO_DIR="$HOME/.cache/virdes-video"
mkdir -p "$VIRDES_VIDEO_DIR" && cp tools/readme-video/package.json "$VIRDES_VIDEO_DIR/"
(cd "$VIRDES_VIDEO_DIR" && npm install && npx playwright install chromium)

docker compose up -d --build
node tools/readme-video/capture.mjs --rehearse   # the same steps, without recording
node tools/readme-video/capture.mjs
sh tools/readme-video/render.sh
cp "$VIRDES_VIDEO_DIR/out/virdes-showcase.gif" docs/assets/
```

The capture closes other tabs and clears the Excalidraw canvas in that desktop.
After a new capture, check `SYNC_PERSON`, `SYNC_AGENT`, and `REPLAY_FROM` in
`src/Showcase.jsx`: they belong to one take.

Remotion is free for a person, a non-profit, and a company of up to 3 people. A larger
company needs a [licence](https://www.remotion.dev/docs/license) to run `render.sh`.
