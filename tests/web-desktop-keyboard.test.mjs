import assert from "node:assert/strict";
import test from "node:test";

import { connectDesktopKeyboard, textToKeysyms } from "../web/desktop-keyboard.mjs";

const lookup = (codepoint) => codepoint;
const CTRL = 0xffe3;
const SHIFT = 0xffe1;

// Stands in for the noVNC Keyboard: forwards each key and cancels its text.
class FakeKeyboard {
  constructor(field) {
    this.field = field;
    this.down = new Map();
    this.onDown = (event) => {
      event.preventDefault();
      const keysym = { Control: CTRL, Shift: SHIFT }[event.key] ?? event.key;
      this.down.set(event.code, keysym);
      this.onkeyevent(keysym, event.code, true);
    };
    this.onUp = (event) => this.release(event.code);
  }

  release(code) {
    if (!this.down.has(code)) return;
    this.onkeyevent(this.down.get(code), code, false);
    this.down.delete(code);
  }

  grab() {
    this.field.addEventListener("keydown", this.onDown);
    this.field.addEventListener("keyup", this.onUp);
  }

  ungrab() {
    this.field.removeEventListener("keydown", this.onDown);
    this.field.removeEventListener("keyup", this.onUp);
    for (const code of [...this.down.keys()]) this.release(code);
  }
}

function setup() {
  const field = Object.assign(new EventTarget(), { value: "" });
  const sent = [];
  connectDesktopKeyboard(field, {
    createKeyboard: (target) => new FakeKeyboard(target),
    lookup,
    sendKey: (keysym, _code, down) => sent.push(`${down ? "+" : "-"}${keysym}`),
  });
  const fire = (type, detail = {}) => {
    const event = Object.assign(new Event(type, { cancelable: true }), {
      getModifierState: (name) => Boolean(detail.altGraph && name === "AltGraph"),
      ...detail,
    });
    field.dispatchEvent(event);
    return event;
  };
  const insert = (text, detail) => {
    field.value += text;
    fire("input", detail);
  };
  return { field, sent, fire, insert };
}

test("text without a key press becomes key presses", () => {
  const { field, sent, insert } = setup();
  insert("aB");
  assert.deepEqual(sent, ["+97", "-97", "+66", "-66"]);
  assert.equal(field.value, "");
});

test("line breaks, tabs, and characters outside the basic plane map to one key each", () => {
  assert.deepEqual(textToKeysyms("a\r\nb\n\t😀", lookup), [97, 0xff0d, 98, 0xff0d, 0xff09, 0x1f600]);
});

test("a normal key press is sent once and its text is cancelled", () => {
  const { sent, fire } = setup();
  const event = fire("keydown", { key: "a", code: "KeyA" });
  fire("keyup", { key: "a", code: "KeyA" });
  assert.equal(event.defaultPrevented, true);
  assert.deepEqual(sent, ["+a", "-a"]);
});

test("a shortcut that only carries flags presses and releases its modifiers", () => {
  const { sent, fire } = setup();
  fire("keydown", { key: "T", code: "KeyT", ctrlKey: true, shiftKey: true });
  fire("keyup", { key: "T", code: "KeyT", ctrlKey: true, shiftKey: true });
  assert.deepEqual(sent.slice(0, 3), [`+${CTRL}`, `+${SHIFT}`, "+T"]);
  assert.deepEqual([...sent.slice(3)].sort(), [`-${CTRL}`, `-${SHIFT}`, "-T"].sort());
});

test("a modifier the user really holds is not pressed or released twice", () => {
  const { sent, fire } = setup();
  fire("keydown", { key: "Control", code: "ControlLeft", ctrlKey: true });
  for (const key of ["a", "c"]) {
    fire("keydown", { key, code: key, ctrlKey: true });
    fire("keyup", { key, code: key, ctrlKey: true });
  }
  fire("keyup", { key: "Control", code: "ControlLeft", ctrlKey: false });
  assert.deepEqual(sent, [`+${CTRL}`, "+a", "-a", "+c", "-c", `-${CTRL}`]);
});

test("releasing one of two held Shift keys keeps Shift held", () => {
  const { sent, fire } = setup();
  fire("keydown", { key: "Shift", code: "ShiftLeft", shiftKey: true });
  fire("keydown", { key: "Shift", code: "ShiftRight", shiftKey: true });
  fire("keyup", { key: "Shift", code: "ShiftRight", shiftKey: true });
  sent.length = 0;
  fire("keydown", { key: "A", code: "KeyA", shiftKey: true });
  assert.deepEqual(sent, ["+A"]);
});

test("AltGr characters are not turned into shortcuts", () => {
  const { sent, fire } = setup();
  fire("keydown", { key: "@", code: "KeyQ", ctrlKey: true, altKey: true, altGraph: true });
  assert.deepEqual(sent, ["+@"]);
});

test("an input method sends only the finished text", () => {
  const { sent, fire, insert } = setup();
  insert("n", { isComposing: true });
  assert.deepEqual(sent, []);
  fire("compositionend");
  insert("");
  assert.deepEqual(sent, ["+110", "-110"]);
});

test("losing the focus lets go of every key, and typing works afterwards", () => {
  const { sent, fire } = setup();
  fire("keydown", { key: "a", code: "KeyA", ctrlKey: true });
  fire("blur");
  assert.deepEqual([...sent].sort(), [`+${CTRL}`, "+a", `-${CTRL}`, "-a"].sort());
  sent.length = 0;
  fire("keydown", { key: "b", code: "KeyB" });
  assert.deepEqual(sent, ["+b"]);
});

test("a browser paste is ignored because the desktop has its own clipboard", () => {
  const { fire } = setup();
  assert.equal(fire("paste").defaultPrevented, true);
});
