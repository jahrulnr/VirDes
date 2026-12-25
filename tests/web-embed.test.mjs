import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import test from "node:test";

import { controlName, hostMessage, setupEmbed } from "../web/embed.mjs";

const HOST = "https://app.example.com";
const markup = await readFile(new URL("../web/index.html", import.meta.url), "utf8");
const app = await readFile(new URL("../web/app.js", import.meta.url), "utf8");
const settle = () => new Promise((resolve) => setTimeout(resolve, 5));

test("only the parent window at a listed origin is heard", () => {
  const parent = {};
  const allowed = { parent, origins: [HOST] };
  const data = { virdes: 1, type: "take_control" };
  assert.equal(hostMessage({ source: parent, origin: HOST, data }, allowed), data);
  for (const event of [
    { source: {}, origin: HOST, data },
    { source: parent, origin: "https://evil.example.com", data },
    { source: parent, origin: "null", data },
    { source: parent, origin: HOST, data: { ...data, virdes: 2 } },
    { source: parent, origin: HOST, data: { virdes: 1, type: "constructor" } },
    { source: parent, origin: HOST, data: "take_control" },
    { source: parent, origin: HOST, data: null },
  ]) assert.equal(hostMessage(event, allowed), null);
});

test("control is named for the host", () => {
  assert.deepEqual(
    ["human-self", "human", "agent", "none", undefined].map(controlName),
    ["self", "other", "agent", "none", "none"],
  );
});

function frame({ session = async () => ({ humanToken: "secret" }) } = {}) {
  const sent = [];
  let listener;
  const parent = { postMessage: (message, origin) => sent.push({ ...message, origin }) };
  globalThis.window = { parent, addEventListener: (_, handler) => { listener = handler; } };
  globalThis.location = { origin: "https://virdes.example.com" };
  const signedIn = [];
  const ran = [];
  const embed = setupEmbed({
    api: async (path) => (path === "/api/v1/embed" ? { version: 1, origins: [HOST] } : session()),
    getState: () => ({ connection: "connecting", control: "none" }),
    signIn: (token) => signedIn.push(token),
    setStatus: () => {},
    commands: {
      take_control: async () => { ran.push("take"); },
      release_control: async (note) => { throw new Error(`no control ${note.length}`); },
      focus: () => { ran.push("focus"); },
    },
  });
  const say = async (data, origin = HOST) => { listener({ source: parent, origin, data }); await settle(); };
  return { embed, sent, signedIn, ran, say };
}

test("a ticket signs in once, and commands wait for it", async () => {
  const page = frame();
  page.embed.askForTicket("start");
  await settle();
  assert.deepEqual(
    page.sent.filter((message) => message.type === "ready").map((message) => message.origin),
    ["https://virdes.example.com", HOST],
  );
  await page.say({ virdes: 1, type: "take_control" });
  assert.match(page.sent.at(-1).message, /Not signed in/);
  await page.say({ virdes: 1, type: "ticket", ticket: "t" }, "https://evil.example.com");
  assert.deepEqual(page.signedIn, []);
  await page.say({ virdes: 1, type: "ticket", ticket: "t" });
  await page.say({ virdes: 1, type: "ticket", ticket: "t" });
  assert.deepEqual(page.signedIn, ["secret"]);
  assert.equal(page.sent.at(-1).signedIn, true);
  assert.equal(page.sent.at(-1).origin, HOST);
  await page.say({ virdes: 1, type: "take_control" });
  await page.say({ virdes: 1, type: "focus" });
  assert.deepEqual(page.ran, ["take", "focus"]);
  await page.say({ virdes: 1, type: "release_control", note: "x".repeat(900) });
  assert.deepEqual([page.sent.at(-1).command, page.sent.at(-1).message], ["release_control", "no control 500"]);
  assert.ok(!JSON.stringify(page.sent).includes("secret"));
});

test("a refused ticket is reported and does not sign in", async () => {
  const page = frame({ session: async () => { throw Object.assign(new Error("no"), { httpStatus: 403 }); } });
  page.embed.askForTicket("start");
  await settle();
  await page.say({ virdes: 1, type: "ticket", ticket: "old" });
  const error = page.sent.find((message) => message.type === "error");
  assert.match(error.message, /used before or has expired/);
  assert.deepEqual(page.signedIn, []);
});

test("the full page is what every other address shows", () => {
  assert.match(markup, /<script src="\/view\.js"><\/script>\s*<link rel="stylesheet"/);
  assert.match(app, /const isEmbedded = isEmbedView && window\.parent !== window/);
});
