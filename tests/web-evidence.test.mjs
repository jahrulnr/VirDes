import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import test from "node:test";

import { evidenceStatus, formatSize } from "../web/evidence.mjs";

const markup = await readFile(new URL("../web/index.html", import.meta.url), "utf8");
const source = await readFile(new URL("../web/evidence.mjs", import.meta.url), "utf8");

test("sizes read naturally", () => {
  assert.equal(formatSize(10), "1 KB");
  assert.equal(formatSize(300 * 1024), "300 KB");
  assert.equal(formatSize(2.5 * 1024 * 1024), "2.5 MB");
  assert.equal(formatSize(300 * 1024 * 1024), "300 MB");
  assert.equal(formatSize(3 * 1024 ** 3), "3.0 GB");
  assert.equal(formatSize(undefined), "unknown size");
});

test("the status line covers empty, long, rendering, and failed", () => {
  assert.equal(evidenceStatus({ files: [], total: 0 }), "Nothing saved yet.");
  assert.equal(evidenceStatus({ files: [{}], total: 1 }), "");
  assert.equal(evidenceStatus({ files: [{}], total: 9 }), "Newest 1 of 9 files.");
  assert.match(evidenceStatus({ files: [], total: 0, render: { status: "rendering" } }), /still being rendered.*Nothing saved yet/);
  assert.match(evidenceStatus({ files: [{}], total: 1, render: { status: "failed" } }), /could not be rendered/);
  assert.equal(evidenceStatus({ files: [{}], total: 1, render: { status: "saved" } }), "");
});

test("file names from the desktop never become markup", () => {
  assert.doesNotMatch(source, /innerHTML|insertAdjacentHTML/);
});

test("the panel and preview dialog have the parts the script needs", () => {
  for (const id of source.matchAll(/querySelector\("#([a-z-]+)"\)/g)) {
    assert.match(markup, new RegExp(`id="${id[1]}"`), id[1]);
  }
});
