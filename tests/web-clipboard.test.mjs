import assert from "node:assert/strict";
import test from "node:test";

import { connectClipboard, copyToThisComputer } from "../web/clipboard.mjs";

const settle = (ms = 0) => new Promise((resolve) => setTimeout(resolve, ms));

async function setup({ copyFails = false } = {}) {
  const desktop = { text: "old", version: "1", tooLong: false };
  const copied = [];
  const reports = [];
  const clipboard = connectClipboard({
    read: async () => ({ ...desktop }),
    write: async (text) => {
      if (text === "refused") throw Object.assign(new Error("x"), { httpStatus: 409 });
      desktop.text = text;
      desktop.version += "w";
      return { version: desktop.version };
    },
    copy: async (text) => {
      if (copyFails) throw new Error("no");
      copied.push(text);
    },
    report: (text) => reports.push(text),
    delays: [5, 30],
  });
  clipboard.setActive(true);
  await settle();
  const copyInDesktop = (text, more = {}) =>
    Object.assign(desktop, { text, version: `${desktop.version}c`, ...more });
  return { clipboard, desktop, copied, reports, copyInDesktop };
}

test("text of a paste reaches the desktop and is not copied back", async () => {
  const { clipboard, desktop, copied } = await setup();
  await clipboard.beforePaste("from here");
  assert.equal(desktop.text, "from here");
  clipboard.mayHaveCopied();
  await settle(50);
  assert.deepEqual(copied, []);
});

test("a copy in the desktop is found, also when it is late", async () => {
  const { clipboard, copied, copyInDesktop } = await setup();
  clipboard.mayHaveCopied();
  await settle(15);
  copyInDesktop("late");
  await settle(40);
  assert.deepEqual(copied, ["late"]);
});

test("nothing copied means nothing changes on this computer", async () => {
  const { clipboard, copied } = await setup();
  clipboard.mayHaveCopied(); // for example Ctrl+C in a terminal
  await settle(50);
  assert.deepEqual(copied, []);
});

test("a paste takes the newer of the two clipboards", async () => {
  const { clipboard, desktop, copyInDesktop } = await setup();
  copyInDesktop(null); // an image, and the paste comes right after
  clipboard.mayHaveCopied();
  await clipboard.beforePaste("older text here");
  assert.equal(desktop.text, null);
  clipboard.thisComputerIsNewer();
  await clipboard.beforePaste("newer text here");
  assert.equal(desktop.text, "newer text here");
});

test("problems are said, and a failed paste stops", async () => {
  const { clipboard, reports, copyInDesktop } = await setup({ copyFails: true });
  await assert.rejects(clipboard.beforePaste("refused"));
  await assert.rejects(clipboard.beforePaste("a".repeat(70_000)));
  copyInDesktop("x");
  clipboard.mayHaveCopied();
  await settle(50);
  copyInDesktop(null, { tooLong: true });
  clipboard.mayHaveCopied();
  await settle(50);
  assert.match(reports.join("|"), /could not be pasted.*too long to paste.*did not allow.*too long to copy/);
  assert.equal(reports.length, 4);
});

test("without control the desktop clipboard is left alone", async () => {
  const { clipboard, copied, copyInDesktop } = await setup();
  clipboard.mayHaveCopied();
  clipboard.setActive(false);
  copyInDesktop("theirs");
  clipboard.mayHaveCopied();
  await settle(50);
  assert.deepEqual(copied, []);
});

test("the copy command is the way out when the clipboard API is refused", async () => {
  const page = new EventTarget();
  let data;
  page.execCommand = () => {
    const event = new Event("copy", { cancelable: true });
    event.clipboardData = { setData: (_type, text) => { data = text; } };
    page.dispatchEvent(event);
  };
  await copyToThisComputer("text", { clipboard: undefined, page });
  assert.equal(data, "text");
  page.execCommand = () => false;
  await assert.rejects(copyToThisComputer("text", { clipboard: undefined, page }));
});
