import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import test from "node:test";

import { handoffView } from "../web/handoff.mjs";

const markup = await readFile(new URL("../web/index.html", import.meta.url), "utf8");
const source = await readFile(new URL("../web/handoff.mjs", import.meta.url), "utf8");
const reason = "Please sign in";

test("a pending request shows next to Take control, for observers only", () => {
  const request = { status: "pending", reason };
  for (const owner of ["none", "agent"]) assert.equal(handoffView(request, owner).pending, true, owner);
  assert.equal(handoffView(request, "human").pending, false);
  assert.deepEqual(handoffView(request, "human-self"), { pending: false, working: true, reason });
});

test("the reason and note stay while this viewer works on it, and clear afterwards", () => {
  assert.equal(handoffView({ status: "taken", reason }, "human-self").working, true);
  assert.equal(handoffView({ status: "taken", reason }, "human").working, false);
  for (const status of ["none", "handed_back", "declined", "expired"]) {
    const view = handoffView({ status, reason }, "human-self");
    assert.equal(view.pending || view.working, false, status);
  }
  assert.equal(handoffView(undefined, undefined).pending, false);
});

test("text from the agent never becomes markup", () => {
  assert.doesNotMatch(source, /innerHTML|insertAdjacentHTML/);
});

test("the page has the parts the script needs", () => {
  for (const id of source.matchAll(/querySelector\("#([a-z-]+)"\)/g)) {
    assert.match(markup, new RegExp(`id="${id[1]}"`), id[1]);
  }
});
