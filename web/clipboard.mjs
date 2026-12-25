// When a copy shows up depends on the program, so look more than once.
const LOOK_AFTER_MS = [150, 500, 1200];
// The server measures bytes and answers 413; this only avoids sending far too much.
const MAX_LENGTH = 64 * 1024;

// Shares clipboard text both ways while this page has control.
// `read` and `write` reach the desktop clipboard, `copy` the one of this computer.
export function connectClipboard({ read, write, copy, report, delays = LOOK_AFTER_MS }) {
  let active = false;
  let known; // version of the desktop clipboard that this page has seen
  let desktopIsNewer = false;
  let timers = [];

  const stopLooking = () => {
    timers.forEach(clearTimeout);
    timers = [];
  };

  async function look() {
    const seen = await read();
    if (!active || seen.version === known) return;
    stopLooking();
    const first = known === undefined;
    known = seen.version;
    if (first) return; // copied before this page took control
    desktopIsNewer = true;
    if (seen.tooLong) report("That is too long to copy to your computer. It stays in the desktop.");
    if (!seen.text) return; // for example an image
    try {
      await copy(seen.text);
    } catch {
      report("Your browser did not allow the copy to your computer. It stays in the desktop.");
    }
  }
  const quietLook = () => look().catch(() => {}); // the next one may work

  return {
    // Call on every change of control.
    setActive(value) {
      active = value;
      stopLooking();
      known = undefined;
      desktopIsNewer = false;
      if (active) void quietLook();
    },
    // Something in the desktop may have been copied just now.
    mayHaveCopied() {
      if (!active) return;
      stopLooking();
      timers = delays.map((delay) => setTimeout(quietLook, delay));
    },
    // The person was in another window, or copied something from this page.
    thisComputerIsNewer() {
      desktopIsNewer = false;
    },
    // Puts the text of a paste into the desktop, unless the last copy was made there.
    async beforePaste(text) {
      if (timers.length) {
        stopLooking();
        await quietLook();
      }
      if (!text || desktopIsNewer) return;
      try {
        if (text.length > MAX_LENGTH) throw Object.assign(new Error("too long"), { httpStatus: 413 });
        known = (await write(text)).version;
      } catch (error) {
        report([413, 422].includes(error.httpStatus)
          ? "That is too long to paste. The limit is 64 KB."
          : "The text could not be pasted into the desktop.");
        throw error;
      }
    },
  };
}

// The clipboard API needs HTTPS, or permission from the host page inside a frame.
// The older command needs neither, only a recent click or key press.
export async function copyToThisComputer(text, { clipboard = navigator.clipboard, page = document } = {}) {
  try {
    await clipboard.writeText(text);
    return;
  } catch { /* Not available here. */ }
  let copied = false;
  const fill = (event) => {
    event.stopImmediatePropagation();
    event.preventDefault();
    event.clipboardData.setData("text/plain", text);
    copied = true;
  };
  page.addEventListener("copy", fill, { capture: true });
  try {
    page.execCommand("copy");
  } finally {
    page.removeEventListener("copy", fill, { capture: true });
  }
  if (!copied) throw new Error("copy refused");
}
