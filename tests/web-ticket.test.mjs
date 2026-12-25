import assert from "node:assert/strict";
import test from "node:test";

import { signInWithTicket } from "../web/ticket.mjs";

function harness(hash, answer) {
  const calls = [];
  const location = { hash, pathname: "/", search: "?from=test" };
  const history = { replaceState: (...args) => calls.push(["replaceState", ...args]) };
  const api = async (path, options) => {
    calls.push(["api", path, options]);
    if (answer instanceof Error) throw answer;
    return answer;
  };
  const signIn = (token) => calls.push(["signIn", token]);
  return { calls, location, history, api, signIn };
}

const names = (calls) => calls.map((call) => call[0]);

// Case 35: no ticket in the address means no request at all.
test("no ticket in the address sends nothing", async () => {
  for (const hash of ["", "#section", "#other=1"]) {
    const { calls, location, history, api, signIn } = harness(hash, { humanToken: "HUMAN" });
    assert.equal(await signInWithTicket({ api, location, history, signIn }), false, hash);
    assert.deepEqual(calls, [], hash);
  }
});

// Case 36: a ticket is exchanged once, and the address is cleaned first.
test("a ticket signs in and leaves the address bar", async () => {
  const { calls, location, history, api, signIn } = harness("#ticket=TICKET-1", { humanToken: "HUMAN-TOKEN" });
  assert.equal(await signInWithTicket({ api, location, history, signIn }), true);
  assert.deepEqual(names(calls), ["replaceState", "api", "signIn"]);
  assert.deepEqual(calls[0].slice(1), [null, "", "/?from=test"]);
  assert.equal(calls[1][1], "/api/v1/embed/session");
  assert.equal(calls[1][2].method, "POST");
  assert.deepEqual(JSON.parse(calls[1][2].body), { ticket: "TICKET-1" });
  assert.deepEqual(calls[2], ["signIn", "HUMAN-TOKEN"]);
});

// Case 37: a refused ticket or no answer falls back to the password, quietly.
test("a refused ticket or no answer returns false", async () => {
  for (const failure of [new Error("401"), new Error("network down")]) {
    const { calls, location, history, api, signIn } = harness("#ticket=OLD", failure);
    assert.equal(await signInWithTicket({ api, location, history, signIn }), false);
    assert.deepEqual(names(calls), ["replaceState", "api"], failure.message);
  }
});
