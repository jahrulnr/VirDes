# Work with windows, pointer, and keyboard

## The loop

1. Observe. `ui_inspect` lists labelled controls with their bounds. When it shows
   too little, as with canvas and Electron apps, take a `computer` `screenshot`.
2. Act once: one click, one field, one shortcut.
3. Observe again and check that it did what you expected.

Coordinates are pixels on the 1440×900 screen, exactly as in the screenshot. Find
them again after a window, menu, dialog, or scroll position changes. If a click
misses, stop and take a screenshot instead of clicking around.

## `computer` actions

- Pointer: `mouse_move`, click variants, `left_click_drag`, button down and up,
  `scroll`, `cursor_position`. `coordinate` is a plain array, `[x, y]`; leave it out
  to act where the pointer already is.
- Keyboard: `type` takes any text. `key` and `hold_key` take names joined with plus
  signs, such as `ctrl+l` or `ctrl+shift+t`. For a shifted letter write
  `ctrl+shift+l`; `ctrl+L` means `ctrl+l`.
- `open_url` opens a page in the desktop browser and puts the window in its usual
  place, so earlier coordinates stay valid.
- `screenshot` with `save_path: "name.png"` also keeps the picture and returns a
  `downloadPath`. Fetch it from the same address with the same token when your client
  cannot show images.
- `wait` pauses while keeping control. `wait_for_idle` waits until nobody has
  control. `release_control` hands it back.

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
