import assert from "node:assert/strict";
import { readFile } from "node:fs/promises";
import test from "node:test";

const styles = await readFile(new URL("../web/styles.css", import.meta.url), "utf8");
const markup = await readFile(new URL("../web/index.html", import.meta.url), "utf8");
const app = await readFile(new URL("../web/app.js", import.meta.url), "utf8");

function ruleBody(selector) {
  const match = styles.match(new RegExp(`\\${selector}\\s*\\{([^}]*)\\}`));
  assert.ok(match, `missing CSS rule ${selector}`);
  return match[1];
}

test("lease expiry warning is not rendered", () => {
  assert.doesNotMatch(markup, /lease-warning|renew-lease/);
  assert.doesNotMatch(styles, /lease-warning|renew-lease/);
});

test("session chrome lives in the sidebar while take-control stays centered", () => {
  const stage = markup.match(/<main\b[\s\S]*?<\/main>/)?.[0] || "";
  const sidebar = markup.match(/<aside\b[\s\S]*?class="sidebar"[\s\S]*?<\/aside>/)?.[0] || "";

  assert.match(stage, /class="control-pill take-control"/);
  assert.doesNotMatch(stage, /mode-banner|lease-card|showcase-zoom-status|control-drawer/);
  assert.match(markup, /class="sidebar-session-heading"/);
  assert.match(markup, /class="lease-card"/);
  assert.match(markup, /class="sidebar-reopen"/);
  assert.match(sidebar, /id="control-drawer"/);
  assert.doesNotMatch(markup, /id="agent-canvas-badge"|id="operator-chip"/);
  assert.doesNotMatch(markup, /class="stage-status-stack"|class="stage-header"/);
  assert.match(ruleBody(".take-control"), /inset:\s*50% auto auto 50%/);
  assert.match(ruleBody(".take-control"), /transform:\s*translate\(-50%,\s*-50%\)/);
});

test("the agent panel is gone and tools are always visible", () => {
  for (const gone of [
    "agent-drawer", "agent-form", "agent-prompt", "agent-transcript",
    "agent-status", "permission-card", "agent-composer", "new-agent-session",
    "open-tools", "close-tools", "data-agent-open",
  ]) {
    assert.doesNotMatch(markup, new RegExp(gone));
    assert.doesNotMatch(app, new RegExp(gone));
  }
  assert.doesNotMatch(styles, /\.agent-|\.permission-|\.composer-footer/);
  assert.match(markup, /id="sidebar"/);
  assert.match(markup, /data-sidebar-open="true"/);
  assert.doesNotMatch(markup, /hidden[^>]*id="control-drawer"|id="control-drawer"[^>]*hidden/);
});

test("sidebar stays quiet and keeps only actionable session chrome", () => {
  assert.doesNotMatch(markup, /connection-chip|mode-banner|lease-countdown|showcase-zoom-status/);
  assert.doesNotMatch(styles, /\.connection-chip|\.mode-banner|\.sidebar-zoom-status/);
  assert.doesNotMatch(app, /connection-(dot|label|chip)|mode-banner|lease-countdown|showcaseZoomLevel|syncModeBanner|setConnection/);
  assert.match(ruleBody(".control-drawer"), /position:\s*static/);
  assert.match(ruleBody(".release-control"), /position:\s*static/);
  assert.match(ruleBody(".sidebar-reopen"), /display:\s*flex/);
  assert.match(styles, /@media\s*\(max-width:\s*860px\)[\s\S]*\.sidebar\s*\{[^}]*max-height:\s*42dvh/);
  assert.match(styles, /@media\s*\(max-width:\s*860px\)[\s\S]*overflow-y:\s*auto/);
  assert.doesNotMatch(ruleBody(".control-drawer"), /z-index\s*:/);
  assert.doesNotMatch(styles, /\.take-control\s*\{[^}]*bottom:/);
});

test("sidebar exposes matching collapse and expand controls", () => {
  assert.match(markup, /id="collapse-sidebar"[\s\S]*aria-controls="sidebar"[\s\S]*aria-expanded="true"[\s\S]*aria-label="Hide sidebar"/);
  assert.match(markup, /id="open-sidebar"[\s\S]*aria-label="Show sidebar"/);
  assert.doesNotMatch(markup, /id="close-sidebar"/);
  assert.match(app, /collapseSidebar\.addEventListener\("click", \(\) => toggleSidebar\(false\)\)/);
  assert.match(app, /collapseSidebar\.setAttribute\("aria-expanded", String\(next\)\)/);
  assert.match(app, /localStorage\.setItem\("virdes\.sidebar"/);
});

test("desktop controls use one recording switch and hide discard until recording starts", () => {
  assert.match(markup, /id="recording-toggle"[\s\S]*aria-pressed="false"/);
  assert.match(markup, /id="discard-recording"[^>]*hidden/);
  assert.doesNotMatch(markup, /id="start-recording"|id="stop-recording"|id="reconnect"|id="copy-session-id"|id="disconnect"/);
  assert.doesNotMatch(markup, /id="session-meta"/);
  assert.match(app, /recordingToggle\.dataset\.active/);
  assert.match(app, /recordingToggle\.setAttribute\("aria-pressed"/);
  assert.match(app, /\/api\/v1\/recording\/start/);
  assert.match(app, /\/api\/v1\/recording\/stop/);
  assert.match(app, /discardRecording\.hidden = !active/);
  assert.doesNotMatch(app, /copySessionId|disconnectButton|startRecording|stopRecording/);
  assert.match(styles, /\.tool-actions\s*\{[^}]*display:\s*grid/);
  assert.match(styles, /\.recording-switch\s*\{[^}]*justify-content:\s*flex-start/);
  assert.match(styles, /\.recording-switch\[data-active="true"\]/);
  assert.match(styles, /\.switch-track\s*\{[^}]*transition:/);
  assert.doesNotMatch(styles, /\.tool-grid\s*\{/);
});

test("showcase camera follows AI events without a user or agent zoom control", () => {
  assert.doesNotMatch(markup, /showcase-zoom-status|showcase-zoom-level/);
  assert.match(app, /setDesktopZoom/);
  assert.match(app, /event\.kind !== "showcase\.camera"/);
  assert.match(app, /document\.body\.dataset\.owner === "human-self"/);
  assert.match(app, /let desktopZoom = SHOWCASE_IDLE_ZOOM/);
  assert.match(app, /CAMERA_IDLE_TIMEOUT_MS/);
  assert.match(app, /surface\.animate\(/);
  assert.match(app, /CAMERA_TRANSITION_MS/);
  assert.match(app, /instantZoom: true/);
  assert.doesNotMatch(app, /showcase_zoom|event\.kind !== "showcase\.zoom"/);
  assert.doesNotMatch(markup, /id="zoom-(out|reset|in)"/);
  assert.match(styles, /\[hidden\]\s*\{[^}]*display:\s*none\s*!important/);
  assert.match(styles, /\.desktop-viewport canvas\s*\{[^}]*transform:\s*scale\(var\(--desktop-zoom,\s*1\)\)/s);
  assert.match(styles, /transform-origin:\s*var\(--desktop-zoom-origin-x,\s*50%\)\s+var\(--desktop-zoom-origin-y,\s*50%\)/);
  assert.doesNotMatch(styles, /transform-origin\s+240ms/);
  assert.match(styles, /\.desktop-viewport canvas\s*\{[^}]*transition:\s*transform\s+240ms\s+cubic-bezier\(\.3333,\s*1,\s*\.6667,\s*1\)/s);
  assert.match(styles, /prefers-reduced-motion:\s*reduce/);
  assert.match(app, /prefers-reduced-motion:\s*reduce/);
});

test("responsive scope targets tablet and desktop", () => {
  assert.match(styles, /@media\s*\(max-width:\s*860px\)/);
  assert.doesNotMatch(styles, /max-width:\s*620px/);
});

test("the keyboard field exists, starts disabled, and counts as activity", () => {
  const field = markup.match(/<textarea[^>]*id="desktop-keyboard"[^>]*>/)?.[0] || "";
  assert.match(field, /\bdisabled\b/);
  assert.match(field, /inputmode="none"/);
  assert.match(field, /aria-label="[^"]+"/);
  assert.match(app, /desktopKeyboard\.disabled = !isOurs/);
  assert.match(app, /stream\.focus = \(\) => desktopKeyboard\.focus/);
  assert.match(app, /\["keydown", "input", "pointerdown", "wheel"\]/);
});

test("a dropped stream reconnects by itself and keeps control and sign-in", () => {
  const body = app.match(/function connect\(\) \{[\s\S]*?\n\}\n/)?.[0] || "";
  assert.match(body, /if \(stream !== rfb\) return;/);
  assert.match(body, /reconnectTimer = setTimeout\(connect, 2000\)/);
  assert.doesNotMatch(body, /detail\.clean/);
  assert.match(body, /sendCredentials\(\{ password: humanToken \}\)/);
  assert.match(body, /viewOnly = document\.body\.dataset\.owner !== "human-self"/);
});
