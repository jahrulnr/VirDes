// X11 key codes for what a text field delivers as characters or flags.
const RETURN = 0xff0d;
const TAB = 0xff09;
const MODIFIERS = {
  Control: { flag: "ctrlKey", keysym: 0xffe3, code: "ControlLeft" },
  Alt: { flag: "altKey", keysym: 0xffe9, code: "AltLeft" },
  Shift: { flag: "shiftKey", keysym: 0xffe1, code: "ShiftLeft" },
};

// A paste event follows its key press at once, or from the menu on a Mac.
const PASTE_WAIT_MS = 300;

// The key code also finds the key on keyboards with other letters.
const isKey = (event, letter) =>
  event.key.toLowerCase() === letter || event.keyCode === letter.toUpperCase().charCodeAt(0);

export function textToKeysyms(text, lookup) {
  return [...text.replace(/\r\n?/g, "\n")].map((character) => {
    if (character === "\n") return RETURN;
    if (character === "\t") return TAB;
    return lookup(character.codePointAt(0));
  });
}

// Reads the keyboard through a hidden text field instead of the noVNC canvas.
// Input methods, and hosts that stream this page, deliver finished text rather
// than key presses, and a browser drops text when no text field has the focus.
// Such hosts also send a shortcut as one key with a flag and never press Ctrl.
// `createKeyboard` returns a noVNC Keyboard for the field. `beforePaste` gets the
// text of a paste and resolves when the desktop has it; `afterCopy` is called for
// every copy shortcut.
export function connectDesktopKeyboard(field, {
  createKeyboard,
  lookup,
  sendKey: sendToDesktop,
  beforePaste = async () => {},
  afterCopy = () => {},
  isMac = false,
}) {
  let queue; // what comes after a paste that is still on its way
  let pasted; // takes the text of the next paste event

  const sendKey = (...key) => {
    if (queue) queue.push(() => sendKey(...key));
    else sendToDesktop(...key);
  };

  const pressShortcut = (letter, shift) => {
    // For a small letter the VNC server would let go of Shift.
    const character = shift ? letter.toUpperCase() : letter;
    const keys = [MODIFIERS.Control, ...(shift ? [MODIFIERS.Shift] : []),
      { keysym: lookup(character.charCodeAt(0)), code: `Key${letter.toUpperCase()}` }];
    for (const { keysym, code } of keys) sendKey(keysym, code, true);
    for (const { keysym, code } of keys.reverse()) sendKey(keysym, code, false);
  };

  const paste = async (text, shift) => {
    if (queue) {
      queue.push(() => paste(text, shift));
      return;
    }
    queue = [];
    let ready = true;
    try {
      await beforePaste(await text);
    } catch {
      ready = false; // the desktop would paste something else
    }
    const later = queue;
    queue = undefined;
    if (ready) pressShortcut("v", shift);
    for (const step of later) step();
  };

  const held = new Set(); // modifiers with a key press of their own
  const lent = new Set(); // modifiers pressed here because only the flag came

  const returnLent = () => {
    for (const name of [...lent].reverse()) {
      sendKey(MODIFIERS[name].keysym, MODIFIERS[name].code, false);
    }
    lent.clear();
  };
  const releaseAll = () => {
    held.clear();
    returnLent();
    keyboard.ungrab();
    keyboard.grab();
  };

  // noVNC would cancel the key press, and with it the paste event that carries the text.
  field.addEventListener("keydown", (event) => {
    if (event.isComposing || event.altKey) return;
    const macKey = isMac && event.metaKey && !event.ctrlKey;
    if (!macKey && (!event.ctrlKey || event.metaKey)) return;
    if (isKey(event, "v")) {
      event.stopImmediatePropagation();
      releaseAll();
      const text = new Promise((resolve) => {
        pasted = resolve;
        setTimeout(resolve, PASTE_WAIT_MS, "");
      });
      void paste(text, event.shiftKey);
      return;
    }
    const letter = ["c", "x"].find((name) => isKey(event, name));
    if (!letter) return;
    if (macKey) {
      event.stopImmediatePropagation();
      event.preventDefault();
      releaseAll();
      pressShortcut(letter, event.shiftKey);
    }
    afterCopy();
  });

  // Registered before noVNC, so a lent modifier goes down before its key.
  field.addEventListener("keydown", (event) => {
    if (event.key in MODIFIERS) {
      held.add(event.key);
      return;
    }
    // AltGr reports Ctrl and Alt flags on Windows, but only selects a character.
    if (event.isComposing || event.getModifierState("AltGraph")) return;
    for (const [name, { flag, keysym, code }] of Object.entries(MODIFIERS)) {
      if (!event[flag] || held.has(name) || lent.has(name)) continue;
      lent.add(name);
      sendKey(keysym, code, true);
    }
  });

  const keyboard = createKeyboard(field);
  keyboard.onkeyevent = sendKey;
  keyboard.grab();

  field.addEventListener("keyup", (event) => {
    const modifier = MODIFIERS[event.key];
    // The other Shift, Ctrl, or Alt may still be down.
    if (modifier && !event[modifier.flag]) held.delete(event.key);
    returnLent();
  });
  // The key releases go elsewhere from here on, so let go of everything now.
  field.addEventListener("blur", releaseAll);

  // noVNC cancels every key press it handles, so only text without one gets here.
  const sendText = () => {
    const text = field.value;
    field.value = "";
    for (const keysym of textToKeysyms(text, lookup)) {
      sendKey(keysym, undefined, true);
      sendKey(keysym, undefined, false);
    }
  };
  field.addEventListener("input", (event) => {
    if (!event.isComposing) sendText();
  });
  field.addEventListener("compositionend", sendText);
  // Some browsers paste into the focused field on a middle click. That click
  // already pastes inside the desktop.
  field.addEventListener("paste", (event) => {
    event.preventDefault();
    pasted?.(event.clipboardData?.getData("text/plain") ?? "");
    pasted = undefined;
  });
}
