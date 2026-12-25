import assert from "node:assert/strict";
import test from "node:test";

import { agentView, createPointerFilter, formatLimit, idleControl } from "../web/idle-control.mjs";

test("control stays active, warns for the last minute, then expires", () => {
  assert.equal(idleControl(0, 300).phase, "active");
  assert.equal(idleControl(239_000, 300).phase, "active");
  assert.deepEqual(idleControl(240_000, 300), { phase: "warning", secondsLeft: 60 });
  assert.deepEqual(idleControl(299_500, 300), { phase: "warning", secondsLeft: 1 });
  assert.deepEqual(idleControl(300_000, 300), { phase: "expired", secondsLeft: 0 });
  assert.equal(idleControl(3_600_000, 300).phase, "expired");
});

test("a short limit still starts without a warning", () => {
  assert.equal(idleControl(0, 20).phase, "active");
  assert.equal(idleControl(10_000, 20).phase, "warning");
});

test("a limit of zero never takes control away", () => {
  assert.equal(idleControl(86_400_000, 0).phase, "active");
});

test("a still pointer over a changing desktop is not activity", () => {
  const moved = createPointerFilter();
  assert.equal(moved({ clientX: 10, clientY: 10 }), false);
  assert.equal(moved({ clientX: 10, clientY: 10 }), false);
  assert.equal(moved({ clientX: 11, clientY: 10 }), true);
  assert.equal(moved({ clientX: 11, clientY: 10 }), false);
});

test("the limit reads naturally", () => {
  assert.equal(formatLimit(300), "5 minutes");
  assert.equal(formatLimit(60), "1 minute");
  assert.equal(formatLimit(90), "90 seconds");
});

test("the lease card says whether the agent can see the screen", () => {
  assert.deepEqual(agentView("none"), { private: false, text: "The agent can see the screen" });
  assert.equal(agentView("agent", { active: true }).private, false);
  assert.deepEqual(agentView("human-self"), { private: true, text: "The agent cannot see the screen" });
  assert.match(agentView("human", { active: true, paused: true }).text, /Recording is paused$/);
  assert.match(agentView("human-self", { active: true }).text, /The recording goes on$/);
});
