import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import test from "node:test";

import { PROFILE_HINTS } from "../web/profile.mjs";
import { TAKEOVER_HINTS, clickTakesControl } from "../web/takeover.mjs";

const markup = await readFile(new URL("../web/index.html", import.meta.url), "utf8");
const source = await readFile(new URL("../web/profile.mjs", import.meta.url), "utf8");
const takeover = await readFile(new URL("../web/takeover.mjs", import.meta.url), "utf8");
const modes = await readFile(new URL("../desktop/control/handoff.py", import.meta.url), "utf8");
const values = await readFile(new URL("../desktop/control/profiles.py", import.meta.url), "utf8");

test("the page offers exactly the profiles of the desktop", () => {
  const offered = [...markup.matchAll(/name="profile" value="([a-z]+)"/g)].map((match) => match[1]);
  const known = [...values.matchAll(/^ {12}name="([a-z]+)"/gm)].map((match) => match[1]);
  assert.deepEqual(offered, known);
  assert.deepEqual(Object.keys(PROFILE_HINTS), known);
});

test("the page has the parts the script needs", () => {
  for (const id of `${source}${takeover}`.matchAll(/querySelector\("#([a-z-]+)"\)/g)) {
    assert.match(markup, new RegExp(`id="${id[1]}"`), id[1]);
  }
});

test("the page offers exactly the ways to take control of the desktop", () => {
  const offered = [...markup.matchAll(/name="takeover" value="([a-z]+)"/g)].map((match) => match[1]);
  const known = modes.match(/TAKEOVER_MODES = \((.*)\)/)[1].match(/[a-z]+/g);
  assert.deepEqual(offered, known);
  assert.deepEqual(Object.keys(TAKEOVER_HINTS), known);
});

test("a click on the screen takes control only in click mode, and never from another person", () => {
  assert.equal(clickTakesControl("click", "none"), true);
  assert.equal(clickTakesControl("click", "agent"), true);
  assert.equal(clickTakesControl("click", "human"), false);
  assert.equal(clickTakesControl("click", "human-self"), false);
  assert.equal(clickTakesControl("button", "none"), false);
  assert.equal(clickTakesControl("locked", "none"), false);
});
