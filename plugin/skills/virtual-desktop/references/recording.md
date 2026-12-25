# Record the screen

Use `record_screen`, and only when the user asked for a recording or agreed to one. For a
video that shows an app to other people, follow the `app-demo` skill.

1. Prepare the scene first: the app is running, the window is in place, and nothing
   private is visible.
2. `START_RECORDING`, then do the task as usual with `computer`. Click a field before you
   type in it, so the video shows where the text goes.
3. `SAVE_RECORDING` ends the capture and renders the video. When it answers with
   `rendering`, poll `RENDER_STATUS` until it says `saved` or `failed`.
   `DISCARD_RECORDING` throws the take away.
4. `REVIEW` returns one picture with frames of the video. Look at it before you hand the
   video over.
5. Hand it over. The user cannot open a path inside the desktop, so download the file.
   With the launcher: `desktop_manage` with `download`, the `downloadPath`, and `save_to`. Otherwise:
   `GET <address of the MCP server><downloadPath>` with the same bearer token, for example
   `curl -H "Authorization: Bearer $TOKEN" -o demo.mp4 http://127.0.0.1:8091/api/v1/recordings/<name>`.
   Without a way to download, tell the user to open **Recordings and screenshots** in the
   sidebar of the desktop page.

While a recording runs, `computer` types and moves at a pace that a viewer can follow, so
the same steps take longer than before it. One long `type` can take up to a minute.

`LIST` shows the saved recordings and screenshots with their `downloadPath`. The oldest
are removed when all of them together pass a size limit, so download what matters.

The video needs no editing. The camera is planned after the take: it zooms in where you
work and holds still. Pauses while you think are left out, so do not rush. Time in which
the app works stays in real time. Do not crop, zoom, cut, or speed up the video yourself.

`skippedMs` tells how much waiting was left out. When the user wants the real pace, use
`RENDER_AGAIN` with `keep_pauses: true`. It works for the last few takes, for one day.

If rendering failed, `RECOVERY` reports the raw capture, which is kept.
