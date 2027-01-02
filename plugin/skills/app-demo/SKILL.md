---
name: app-demo
description: Make a demo, showcase, or walkthrough video of an app by recording it in the VirDes virtual desktop. Use when the user asks for a video, screen recording, or visual demo of an app, website, or feature, or wants to show finished work to someone. Covers the story, the demo data, the take, and the check before delivery. Not for a single screenshot, and not for editing a video that already exists.
---

# App demo

Make a video that a stranger understands without sound. The recorder does the camera
work: it zooms in where you act and leaves out the pauses while you think. You choose
the story, prepare the screen, and check the result.

Read the `virtual-desktop` skill first when it is available. It explains the tools and
where files go.

## 1. Plan

Write down one viewer, one message, and 3 to 5 beats. A beat is one thing the viewer sees
happen, and what it proves:

> Add a task, and it appears in the list: adding works.

Start with the app already showing something useful, not with a login, an empty page, or
a terminal. Give the most important feature the middle, and end on a visible outcome.
Aim for 30 to 90 seconds. Cut a beat rather than rush it.

## 2. Prepare

- Run the real app, with every page you need already loaded once.
- Add realistic data: believable names and numbers, no `test123` or lorem ipsum. Use
  made-up people, never the user's own data.
- Leave one window open, with one tab. Close dialogs, side panels, and terminals.
- `desktop_info` tells the `profile`. In `dev` the browser fills the screen. For a smaller
  window with the desktop around it, the user can choose **Demo** under **Agent speed** in
  the sidebar of the desktop page. Do this before the rehearsal, because it moves the window.
- Make sure no password, token, private address, or notification can appear.

## 3. Rehearse

Do every beat once without recording, using the same `computer` actions. Take a
screenshot after each one and note where to click. Fix what breaks, then put the data
back to its starting state. Most bad takes come from skipping this step.

## 4. Record

A request for a video is permission to record. Otherwise ask first.

For a vertical (9:16) video, set the orientation to portrait before you start the recording and arrange the app for that shape. Never crop a landscape take.

1. `record_screen` with `START_RECORDING`.
2. Do the beats with `computer`, typing included. Never use the `browser` tools or
   `xdotool` in a terminal for them: the camera cannot follow those, and they ignore the
   user taking control. Click a field before you type in it.
3. Do one thing at a time, and give the viewer 1 second to see each result: send one
   action and `wait` 1 second, or put a `wait` of 1 second after every step in an
   `actions` list. Drawing a box and naming it within a second looks rushed, and the
   recorder never slows a take down.
4. When the last result is on screen, wait 3 seconds, then `SAVE_RECORDING`.

Taking time to think is fine while the screen is still. While something moves, such as a
video or a spinner, the pause stays in the film, so know your next step.

If a beat goes wrong, use `DISCARD_RECORDING`, reset the data, and start again. Do not
repair a mistake on camera.

## 5. Check

Call `record_screen` with `REVIEW`. It returns one picture with frames of the whole video.
Look for:

- a beat that is missing, cut off, or too small to read
- two results that first appear in the same frame: too fast
- the same picture several times in a row: dead time
- an error, a wrong click, a stray window, or anything private
- a last frame that does not show the outcome

Record again when a beat fails. After three takes, deliver the best one and say what is
wrong with it.

Do not crop, zoom, cut, or speed up the video, and do not install a video editor. If the
framing is wrong, a calmer take fixes it: fewer clicks, closer together.

## 6. Deliver

Copy the video to `~/artifacts/<project>/<name>.mp4`. If you work from outside the
desktop, also download it from its `downloadPath`: with `desktop_manage` and `download` when
you have that tool, otherwise from the address of the MCP server with the same bearer token. Give the user the file, its length, one line for each beat, and
anything that was staged or does not work yet.

When the user wants a title, captions, an intro, or a series of videos from data, read
[references/polish.md](references/polish.md) first. It is done outside the desktop.

Show only what really works. Never present a mockup, a hard-coded result, or a faked
response as a working feature. If something breaks during the demo, tell the user instead
of filming around it.
