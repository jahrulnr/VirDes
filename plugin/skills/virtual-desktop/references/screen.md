# Work with windows, pointer, and keyboard

## The loop

1. Observe. `ui_inspect` lists the windows with their buttons, fields, and menus, and
   returns a screenshot with it. `window: "active"` keeps the list to the window in front.
2. Act: one step, or a short list of steps whose targets you can already see.
3. Check that it did what you expected. A list returns a screenshot; after a single
   action, observe again.

Aim with the `ref` of an element, such as `s412e7`, whenever the target has one. VirDes
looks up where it is at that moment and refuses when it is gone, hidden, disabled, or
covered. The answer then says what to do; do not fall back to a coordinate to get around
it. Refs work until the next `ui_inspect`.

Use `coordinate` for what has no ref: canvas, images, and most Electron apps. Coordinates
are pixels on the screen, in the size `desktop_info` reports, exactly as in the screenshot. Find them again after a
window, menu, dialog, or scroll position changes. If a click misses, stop and take a
screenshot instead of clicking around.

The screen is landscape or portrait. Turn it with `computer` `action=set_orientation` only when the user asks for that shape, for example a vertical video, and before you record. After a turn, take a new screenshot: coordinates from before are refused. If it is refused because a person has control or a recording runs, wait; do not work around it.

## `computer` actions

- Pointer: `mouse_move`, click variants, `left_click_drag`, button down and up,
  `scroll`, `cursor_position`. Give a `ref` or a `coordinate`, a plain array
  `[x, y]`; leave both out to act where the pointer already is.
- Keyboard: `type` takes any text; with a `ref` it clicks that field first. `key` and `hold_key` take names joined with plus
  signs, such as `ctrl+l` or `ctrl+shift+t`. For a shifted letter write
  `ctrl+shift+l`; `ctrl+L` means `ctrl+l`.
- `open_url` opens a page in the desktop browser and puts the window in its usual
  place, so earlier coordinates stay valid.
- `screenshot` with `save_path: "name.png"` also keeps the picture and returns a
  `downloadPath`. When your client cannot show images, fetch it as in
  [recording.md](recording.md), step 5.
- `wait` pauses while keeping control. `wait_for_idle` waits until nobody has
  control. `release_control` hands it back.

## Several steps in one call

Pass `actions` instead of `action` to fill a form or use a field you can see:

```json
{"actions": [
  {"action": "type", "ref": "s412e7", "text": "Ada Lovelace"},
  {"action": "key", "key": "Tab"},
  {"action": "type", "text": "ada@example.com"}
]}
```

- The steps run in order and stop at the first failure. The result says which steps ran
  and shows the screen, so do not ask for another screenshot.
- End the list at a step that opens a page, menu, or dialog. You cannot know yet where
  the next target is.
- Go to the next field with `Tab`. In the browser, a list of suggestions can cover the
  field below, and a click there lands on the list.
- If the result comes before a page has settled, pass `settle_ms`, up to 5000.
- `screenshot`, `open_url`, and `release_control` need their own call.
- Text takes about 0.1 second per character and a list may take 90 seconds in total.
  Write long text to a file through `terminal` instead.

The pointer moves and text appears at human speed on purpose, so that the user can
follow. The zoom they see follows your pointer by itself; do not try to steer it.

## Browser

Prefer the `browser` tools for web pages: they read the page structure, the console,
and network requests. They drive the window that is already on screen, so do not
start a second browser. They are refused while the user has control.

## Terminal

- `create` a session, `send` a command, then `capture` the output. Long-running
  servers get their own session. `list` shows what exists; `destroy` ends one.
- `send` takes up to 4096 bytes and `capture` returns up to 200 lines. Write larger
  files in parts, and send long output to a file that you then read in pieces.
- A command that opens a window shows it on the shared screen.
