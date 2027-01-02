import assert from "node:assert/strict";
import test from "node:test";

import { openSession } from "../web/session.mjs";

function harness(answer) {
  const calls = [];
  const api = async (path, options) => {
    calls.push([path, options]);
    if (answer instanceof Error) throw answer;
    return answer;
  };
  return { calls, api };
}

const failure = (httpStatus) => Object.assign(new Error(`HTTP ${httpStatus}`), { httpStatus });

// A desktop without a password answers with the token to sign in with.
test("a 200 opens the session with its token", async () => {
  const { calls, api } = harness({ humanToken: "SESSION-TOKEN" });
  assert.deepEqual(await openSession({ api }), { state: "open", token: "SESSION-TOKEN" });
  assert.equal(calls[0][0], "/api/v1/session");
  assert.ok(calls[0][1].signal instanceof AbortSignal);
});

// A desktop with a password answers 404 and the page asks for it.
test("a 404 means the page asks for the password", async () => {
  const { api } = harness(failure(404));
  assert.deepEqual(await openSession({ api }), { state: "password" });
});

// A request that is not a person at this computer is refused.
test("a 403 means this address may not sign in", async () => {
  const { api } = harness(failure(403));
  assert.deepEqual(await openSession({ api }), { state: "refused" });
});

// Anything else — no answer, a proxy error, a body without a token — retries.
test("anything else retries", async () => {
  for (const answer of [
    new Error("network down"),
    failure(502),
    failure(500),
    {},
    { humanToken: "" },
    { humanToken: 5 },
  ]) {
    const { api } = harness(answer);
    assert.deepEqual(await openSession({ api }), { state: "retry" }, String(answer));
  }
});
