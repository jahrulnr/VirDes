#!/usr/bin/env node
/**
 * Capture the two sides of one VirDes session for the README showcase.
 *
 * Requires the virdes-video Compose project on ports 3000/8091 and a matching
 * Playwright installation in VIRDES_VIDEO_DIR (default ~/.cache/virdes-video).
 * Run without arguments for a recorded take, or with --rehearse for the same
 * beats without screen recording.
 */

import fs from "node:fs/promises";
import os from "node:os";
import path from "node:path";
import { execFile } from "node:child_process";
import { promisify } from "node:util";
import { createRequire } from "node:module";

const execFileAsync = promisify(execFile);
const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

const VIDEO_DIR = path.resolve(
  process.env.VIRDES_VIDEO_DIR || path.join(os.homedir(), ".cache", "virdes-video"),
);
const require = createRequire(path.join(VIDEO_DIR, "package.json"));
const { chromium } = require("playwright");

const PAGE_URL = process.env.VIRDES_PAGE_URL || "http://127.0.0.1:3000/";
const MCP_URL = process.env.VIRDES_MCP_URL || "http://127.0.0.1:8091/mcp";
const MCP_TOKEN = process.env.MCP_AUTH_TOKEN || "test-mcp-auth-token-change-me";
const VNC_PASSWORD = process.env.VNC_PASSWORD || "testtest";
const REHEARSE = process.argv.includes("--rehearse");
const RECORD = !REHEARSE;

const EXCALIDRAW = "https://excalidraw.com";
const ASK_REASON = "Where should the cache go? Please add it to the diagram.";
const NOTE = "Added. Please connect it.";
const REST = { x: 1385, y: 775 };
const FRAMEBUFFER = { width: 1440, height: 900 };
const BEAT_ORDER = [
  "recordingStart",
  "box1",
  "box2",
  "box3",
  "arrow1",
  "arrow2",
  "ask",
  "takeControl",
  "cacheBox",
  "cacheYellow",
  "noteTyped",
  "release",
  "arrow3",
  "end",
];

function textOf(result) {
  return (result.content || [])
    .filter((item) => item?.type === "text")
    .map((item) => item.text || "")
    .join("");
}

function imageOf(result) {
  return (result.content || []).find((item) => item?.type === "image");
}

function embeddedJson(text) {
  const start = text.indexOf("{");
  if (start < 0) return null;
  try {
    return JSON.parse(text.slice(start));
  } catch {
    return null;
  }
}

class MCP {
  constructor(url, token) {
    this.url = url;
    this.token = token;
    this.id = 0;
  }

  async rpc(method, params = {}, timeoutMs = 45_000) {
    this.id += 1;
    const id = this.id;
    const controller = new AbortController();
    const timer = setTimeout(() => controller.abort(), timeoutMs);
    try {
      const response = await fetch(this.url, {
        method: "POST",
        headers: {
          "Content-Type": "application/json",
          Accept: "application/json, text/event-stream",
          Authorization: `Bearer ${this.token}`,
        },
        body: JSON.stringify({ jsonrpc: "2.0", id, method, params }),
        signal: controller.signal,
      });
      const body = await response.text();
      if (!response.ok) {
        throw new Error(`MCP HTTP ${response.status}: ${body.slice(0, 240)}`);
      }
      let message = null;
      for (const line of body.split(/\r?\n/)) {
        if (!line.startsWith("data:")) continue;
        const payload = line.slice(5).trim();
        if (!payload || payload === "[DONE]") continue;
        try {
          const candidate = JSON.parse(payload);
          if (candidate.id === id) message = candidate;
        } catch {
          // Keep looking for the response frame.
        }
      }
      if (!message) {
        try {
          const candidate = JSON.parse(body);
          if (candidate.id === id) message = candidate;
        } catch {
          throw new Error(`MCP returned neither JSON nor a matching SSE message: ${body.slice(0, 240)}`);
        }
      }
      if (message.error) throw new Error(`MCP ${method} failed: ${message.error.message || "unknown error"}`);
      return message.result || {};
    } finally {
      clearTimeout(timer);
    }
  }

  async tool(name, args = {}, timeoutMs = 45_000) {
    const result = await this.rpc("tools/call", { name, arguments: args }, timeoutMs);
    if (result.isError) throw new Error(textOf(result) || `${name} failed`);
    return result;
  }

  async computer(actions, settleMs = 500) {
    return this.tool(
      "computer",
      { actions, settle_ms: settleMs, screenshot: false },
      75_000,
    );
  }

  async wait(seconds) {
    return this.computer([{ action: "wait", duration: seconds }], Math.min(1000, seconds * 300));
  }
}

function jpegSize(buffer) {
  if (buffer.length < 4 || buffer[0] !== 0xff || buffer[1] !== 0xd8) return null;
  let offset = 2;
  while (offset + 9 < buffer.length) {
    if (buffer[offset] !== 0xff) {
      offset += 1;
      continue;
    }
    const marker = buffer[offset + 1];
    if ([0xc0, 0xc1, 0xc2, 0xc3, 0xc5, 0xc6, 0xc7, 0xc9, 0xca, 0xcb, 0xcd, 0xce, 0xcf].includes(marker)) {
      return { height: buffer.readUInt16BE(offset + 5), width: buffer.readUInt16BE(offset + 7) };
    }
    const length = buffer.readUInt16BE(offset + 2);
    if (length < 2) return null;
    offset += 2 + length;
  }
  return null;
}

class PersonCapture {
  constructor(page, directory) {
    this.page = page;
    this.directory = directory;
    this.frames = [];
    this.writes = [];
    this.sequence = 0;
    this.firstLocalMs = null;
    this.dimensionError = null;
  }

  async start() {
    await fs.rm(this.directory, { recursive: true, force: true });
    await fs.mkdir(this.directory, { recursive: true });
    this.cdp = await this.page.context().newCDPSession(this.page);
    const firstFrame = new Promise((resolve, reject) => {
      this.firstResolve = resolve;
      this.firstReject = reject;
    });
    this.cdp.on("Page.screencastFrame", (event) => {
      const receivedAt = performance.now();
      const data = Buffer.from(event.data, "base64");
      const mono = event.metadata?.monotonicTimestamp ?? event.metadata?.timestamp;
      const size = jpegSize(data);
      this.sequence += 1;
      const index = this.sequence;
      const file = path.join(this.directory, `${String(index).padStart(6, "0")}.jpg`);
      if (index === 1) {
        if (!size || size.width !== 2880 || size.height !== 1620) {
          this.dimensionError = new Error(
            `CDP screencast gives ${size ? `${size.width}x${size.height}` : "an unreadable frame"}, not 2880x1620`,
          );
          this.firstReject(this.dimensionError);
        } else {
          this.firstLocalMs = receivedAt;
          this.firstResolve();
        }
      }
      this.frames.push({
        file,
        mono: Number(mono),
        localMs: receivedAt,
        width: size?.width,
        height: size?.height,
        bytes: data.length,
      });
      this.writes.push(fs.writeFile(file, data));
      this.cdp.send("Page.screencastFrameAck", { sessionId: event.sessionId }).catch(() => {});
    });
    await this.cdp.send("Page.startScreencast", {
      format: "jpeg",
      quality: 92,
      maxWidth: 2880,
      maxHeight: 1620,
      everyNthFrame: 1,
    });
    await Promise.race([
      firstFrame,
      sleep(6000).then(() => {
        throw new Error("CDP screencast did not produce a first frame within 6 seconds");
      }),
    ]);
  }

  async stopAndEncode(output) {
    const stopLocalMs = performance.now();
    await this.cdp.send("Page.stopScreencast").catch(() => {});
    await sleep(450);
    await Promise.all(this.writes);
    if (!this.frames.length) throw new Error("CDP screencast produced no frames");
    const frames = this.frames.filter((frame) => Number.isFinite(frame.mono));
    if (!frames.length) throw new Error("CDP screencast frames had no timestamps");

    const last = frames[frames.length - 1];
    const endMono = last.mono + Math.max(0.25, (stopLocalMs - last.localMs) / 1000);
    const concatLines = ["ffconcat version 1.0"];
    for (let index = 0; index < frames.length; index += 1) {
      const frame = frames[index];
      const nextMono = index + 1 < frames.length ? frames[index + 1].mono : endMono;
      const duration = Math.max(1 / 30, nextMono - frame.mono);
      concatLines.push(`file '${frame.file}'`);
      concatLines.push(`duration ${duration.toFixed(6)}`);
    }
    concatLines.push(`file '${last.file}'`);
    const concatPath = path.join(this.directory, "frames.ffconcat");
    await fs.writeFile(concatPath, `${concatLines.join("\n")}\n`, "utf8");
    await fs.writeFile(
      path.join(this.directory, "frames.json"),
      JSON.stringify({ frames, endMono, stopLocalMs }, null, 2),
      "utf8",
    );
    await run("ffmpeg", [
      "-hide_banner", "-loglevel", "error", "-y",
      "-f", "concat", "-safe", "0", "-i", concatPath,
      "-vf", "fps=30",
      "-c:v", "libx264", "-preset", "veryfast", "-crf", "16", "-pix_fmt", "yuv420p",
      "-colorspace", "bt709", "-color_primaries", "bt709", "-color_trc", "bt709",
      output,
    ]);
  }
}

async function run(command, args) {
  try {
    return await execFileAsync(command, args, { maxBuffer: 16 * 1024 * 1024 });
  } catch (error) {
    const detail = error.stderr ? String(error.stderr).slice(0, 1000) : error.message;
    throw new Error(`${command} failed: ${detail}`);
  }
}

class Beats {
  constructor(zeroMs) {
    this.zeroMs = zeroMs;
    this.values = {};
  }

  mark(name) {
    this.values[name] = Number(((performance.now() - this.zeroMs) / 1000).toFixed(3));
    return this.values[name];
  }

  complete() {
    const missing = BEAT_ORDER.filter((name) => !(name in this.values));
    if (missing.length) throw new Error(`missing beat timestamps: ${missing.join(", ")}`);
    return Object.fromEntries(BEAT_ORDER.map((name) => [name, this.values[name]]));
  }
}

async function installPointerOverlay(page) {
  await page.evaluate(() => {
    if (document.querySelector("#virdes-capture-pointer")) return;
    // The page CSP allows no inline <style> element, but styles assigned to
    // elements at runtime do apply. The ring therefore uses the Web Animations
    // API instead of a stylesheet keyframe.
    const pointer = document.createElement("div");
    pointer.id = "virdes-capture-pointer";
    pointer.style.cssText = [
      "position:fixed", "left:0", "top:0", "width:24px", "height:24px",
      "z-index:2147483647", "pointer-events:none", "opacity:0",
      "transform:translate(-100px,-100px)", "transition:opacity 90ms linear",
    ].join(";");
    pointer.innerHTML = `<svg viewBox="0 0 24 24" aria-hidden="true" style="display:block;width:24px;height:24px;filter:drop-shadow(0 1px 1px rgb(0 0 0 / 35%))"><path d="M5 2.5 19 11.2l-6.2 1.2-3 6z" fill="#111" stroke="#fff" stroke-width="1.6" stroke-linejoin="round"/></svg>`;
    document.documentElement.append(pointer);

    function overDesktop(x, y) {
      const screen = document.querySelector("#desktop-screen");
      if (!screen) return false;
      const rect = screen.getBoundingClientRect();
      return x >= rect.left && x <= rect.right && y >= rect.top && y <= rect.bottom;
    }
    window.addEventListener("mousemove", (event) => {
      pointer.style.transform = `translate(${event.clientX}px, ${event.clientY}px)`;
      const humanDrawing = document.body.dataset.owner === "human-self" && overDesktop(event.clientX, event.clientY);
      pointer.style.opacity = humanDrawing ? "0" : "1";
    }, { capture: true, passive: true });
    window.addEventListener("mousedown", (event) => {
      const ring = document.createElement("span");
      ring.style.cssText = [
        "position:fixed", `left:${event.clientX}px`, `top:${event.clientY}px`,
        "width:26px", "height:26px", "margin:-13px 0 0 -13px",
        "border:2px solid rgb(20 20 20 / 75%)", "border-radius:50%",
        "z-index:2147483646", "pointer-events:none", "opacity:0.9",
      ].join(";");
      document.documentElement.append(ring);
      ring.animate([
        { transform: "scale(0.45)", opacity: 0.9 },
        { transform: "scale(1.35)", opacity: 0 },
      ], { duration: 250, easing: "ease-out", fill: "forwards" });
      setTimeout(() => ring.remove(), 270);
    }, { capture: true, passive: true });
    window.addEventListener("mouseleave", () => { pointer.style.opacity = "0"; }, { capture: true, passive: true });
  });
}

class PersonInput {
  constructor(page) {
    this.page = page;
    this.x = REST.x;
    this.y = REST.y;
  }

  async move(x, y, durationMs = 700) {
    const duration = Math.max(600, Math.min(900, durationMs));
    const startX = this.x;
    const startY = this.y;
    const steps = Math.max(12, Math.round(duration / 16));
    for (let index = 1; index <= steps; index += 1) {
      const t = index / steps;
      const eased = t < 0.5 ? 4 * t * t * t : 1 - ((-2 * t + 2) ** 3) / 2;
      await this.page.mouse.move(startX + (x - startX) * eased, startY + (y - startY) * eased);
      await sleep(duration / steps);
    }
    this.x = x;
    this.y = y;
  }

  async click(x, y, durationMs = 700) {
    await this.move(x, y, durationMs);
    await this.page.mouse.down();
    await sleep(80);
    await this.page.mouse.up();
  }

  async drag(x1, y1, x2, y2, moveMs = 700, dragMs = 760) {
    await this.move(x1, y1, moveMs);
    await this.page.mouse.down();
    await sleep(80);
    await this.move(x2, y2, dragMs);
    await this.page.mouse.up();
  }
}

async function desktopPoint(page, x, y) {
  const box = await page.locator("#desktop-viewport canvas").first().boundingBox();
  if (!box) throw new Error("the noVNC canvas has no bounding box");
  return [
    box.x + (x * box.width) / FRAMEBUFFER.width,
    box.y + (y * box.height) / FRAMEBUFFER.height,
  ];
}

async function clickDesktop(person, page, x, y, durationMs = 700) {
  const [px, py] = await desktopPoint(page, x, y);
  await person.click(px, py, durationMs);
}

async function dragDesktop(person, page, start, end, moveMs = 700, dragMs = 760) {
  const [x1, y1] = await desktopPoint(page, start[0], start[1]);
  const [x2, y2] = await desktopPoint(page, end[0], end[1]);
  await person.drag(x1, y1, x2, y2, moveMs, dragMs);
}

async function clearCanvas(mcp) {
  await mcp.computer([
    { action: "left_click", coordinate: [1300, 750] },
    { action: "key", key: "ctrl+a" },
    { action: "key", key: "Delete" },
    { action: "wait", duration: 0.5 },
    { action: "mouse_move", coordinate: [1300, 750] },
  ]);
}

async function prepareCanvas(mcp) {
  await mcp.tool("computer", { action: "open_url", url: EXCALIDRAW }, 45_000);
  await mcp.wait(4);

  // open_url adds a tab when the canonical browser already shows Excalidraw.
  // Keep exactly one tab; Ctrl+W would close the browser only if this count was one.
  const inspected = await mcp.tool("ui_inspect", { window: "active", screenshot: false }, 30_000);
  const tabCount = textOf(inspected).split("\n").filter((line) => line.includes("page tab ")).length;
  for (let count = tabCount; count > 1; count -= 1) {
    await mcp.computer([
      { action: "key", key: "ctrl+w" },
      { action: "wait", duration: 0.5 },
    ]);
  }
  await clearCanvas(mcp);
  // Excalidraw remembers the selected background for the next shapes. A dummy
  // selected shape is the only way to open the properties panel and choose it.
  await mcp.computer([
    { action: "key", key: "r" },
    { action: "left_click_drag", start_coordinate: [500, 500], coordinate: [620, 590] },
    { action: "wait", duration: 0.3 },
    { action: "scroll", coordinate: [150, 300], scroll_direction: "up", scroll_amount: 10 },
    { action: "left_click", coordinate: [156, 322] }, // light blue background swatch
    { action: "left_click", coordinate: [80, 453] }, // solid stroke/fill control row
    { action: "key", key: "ctrl+a" },
    { action: "key", key: "Delete" },
    { action: "wait", duration: 0.5 },
    { action: "mouse_move", coordinate: [1300, 750] },
  ]);
}

async function drawAgentBox(mcp, x1, y1, x2, y2, label) {
  await mcp.computer([
    { action: "key", key: "r" },
    { action: "left_click_drag", start_coordinate: [x1, y1], coordinate: [x2, y2] },
    { action: "key", key: "Enter" },
    { action: "type", text: label },
    { action: "key", key: "Escape" },
  ]);
}

async function drawAgentArrow(mcp, start, end, { toolbar = false } = {}) {
  const chooseTool = toolbar
    ? [{ action: "left_click", coordinate: [720, 175] }]
    : [{ action: "key", key: "a" }];
  await mcp.computer([
    ...chooseTool,
    { action: "left_click_drag", start_coordinate: start, coordinate: end },
    { action: "key", key: "Escape" },
  ]);
}

async function openPersonPage() {
  const browser = await chromium.launch({
    headless: true,
    args: ["--force-device-scale-factor=2"],
  });
  const context = await browser.newContext({
    viewport: { width: 1440, height: 810 },
    deviceScaleFactor: 2,
  });
  const page = await context.newPage();
  await page.goto(PAGE_URL, { waitUntil: "domcontentloaded" });
  // With no password set the page signs itself in and the dialog never opens.
  await page.waitForSelector("#desktop-viewport:not(:has(.feed-placeholder)) canvas, #credentials-dialog[open]", { timeout: 15_000 });
  if (await page.locator("#credentials-dialog[open]").count()) {
    await page.fill("#vnc-password", VNC_PASSWORD);
    await page.click("#credentials-dialog button.dialog-action");
    await page.waitForSelector("#desktop-viewport canvas", { timeout: 15_000 });
  }
  if ((await page.evaluate(() => document.body.dataset.sidebarOpen)) === "false") {
    await page.click("#open-sidebar");
  }
  await page.waitForTimeout(1500);
  await installPointerOverlay(page);
  return { browser, page };
}

async function renderPayload(mcp, initialText) {
  let payload = embeddedJson(initialText);
  if (payload?.render) payload = payload.render;
  for (let elapsed = 0; elapsed < 180_000; elapsed += 2000) {
    if (payload?.status === "saved") return payload;
    if (payload?.status === "failed") {
      throw new Error(`recording render failed: ${payload.error || "unknown error"}`);
    }
    await sleep(2000);
    const result = await mcp.tool("record_screen", { mode: "RENDER_STATUS" }, 30_000);
    payload = embeddedJson(textOf(result));
    if (payload?.render) payload = payload.render;
  }
  throw new Error("recording render did not finish within 180 seconds");
}

async function downloadRecording(downloadPath, output) {
  const origin = new URL(MCP_URL).origin;
  const response = await fetch(`${origin}${downloadPath}`, {
    headers: { Authorization: `Bearer ${MCP_TOKEN}` },
  });
  if (!response.ok) throw new Error(`recording download failed with HTTP ${response.status}`);
  await fs.writeFile(output, Buffer.from(await response.arrayBuffer()));
}

async function ffprobe(file) {
  const { stdout } = await run("ffprobe", [
    "-v", "error", "-select_streams", "v:0",
    "-show_entries", "stream=width,height,r_frame_rate,avg_frame_rate:format=duration",
    "-of", "json", file,
  ]);
  return JSON.parse(stdout);
}

async function contactSheet(input, output) {
  const probe = await ffprobe(input);
  const duration = Number(probe.format?.duration || 1);
  const frameCount = Math.max(1, Math.ceil(duration / 2));
  const rows = Math.max(1, Math.ceil(frameCount / 4));
  await run("ffmpeg", [
    "-hide_banner", "-loglevel", "error", "-y",
    "-i", input,
    "-vf", `fps=1/2,scale=720:-2,tile=4x${rows}:margin=6:padding=6`,
    "-frames:v", "1",
    output,
  ]);
}

async function healthCheck() {
  const response = await fetch(new URL("/api/v1/health", PAGE_URL));
  if (!response.ok) throw new Error(`VirDes health check failed with HTTP ${response.status}`);
  const health = await response.json();
  if (!health.display?.ready) throw new Error("VirDes display is not ready");
  if (health.display.width !== 1440 || health.display.height !== 900) {
    throw new Error(`VirDes display is ${health.display.width}x${health.display.height}, not 1440x900`);
  }
  return health;
}

async function main() {
  const rawDir = path.join(VIDEO_DIR, "raw");
  const rehearsalDir = path.join(VIDEO_DIR, "rehearsal");
  const framesDir = path.join(VIDEO_DIR, "frames-person");
  await fs.mkdir(rawDir, { recursive: true });
  await fs.mkdir(rehearsalDir, { recursive: true });

  await healthCheck();
  const mcp = new MCP(MCP_URL, MCP_TOKEN);
  const infoResult = await mcp.tool("desktop_info", {}, 30_000);
  const info = JSON.parse(textOf(infoResult));
  if (info.recording?.active) throw new Error("a desktop recording is already active; refusing to overwrite the take");

  await prepareCanvas(mcp);
  const { browser, page } = await openPersonPage();
  const person = new PersonInput(page);
  await page.mouse.move(REST.x, REST.y);
  await sleep(250);

  let capture = null;
  let beats = new Beats(performance.now());
  let recordingStarted = false;
  let recordingFinished = false;
  let shotIndex = 0;
  const beat = async (name) => {
    const at = beats.mark(name);
    shotIndex += 1;
    console.log(`beat ${name}: ${at}s`);
    if (REHEARSE) {
      await page.screenshot({
        path: path.join(rehearsalDir, `${String(shotIndex).padStart(2, "0")}-${name}.png`),
      });
    }
  };

  try {
    if (RECORD) {
      capture = new PersonCapture(page, framesDir);
      await capture.start();
      beats = new Beats(capture.firstLocalMs);
      await mcp.tool("record_screen", { mode: "START_RECORDING" }, 30_000);
      recordingStarted = true;
    }
    await beat("recordingStart");
    await mcp.wait(2);

    // The API box is right of the centre: the Take control button must not cover it.
    await drawAgentBox(mcp, 490, 250, 650, 360, "Browser");
    await beat("box1");
    await mcp.wait(1);
    await drawAgentBox(mcp, 820, 250, 980, 360, "API");
    await beat("box2");
    await mcp.wait(1);
    await drawAgentBox(mcp, 1150, 250, 1310, 360, "Database");
    await beat("box3");
    await mcp.wait(1);
    await drawAgentArrow(mcp, [650, 305], [820, 305]);
    await beat("arrow1");
    await mcp.wait(1);
    await drawAgentArrow(mcp, [980, 305], [1150, 305]);
    await beat("arrow2");
    await mcp.wait(1);

    const askPromise = mcp.tool(
      "ask_human",
      { reason: ASK_REASON, wait_seconds: 90 },
      110_000,
    );
    await page.waitForSelector("#handoff-card:not([hidden])", { timeout: 10_000 });
    await beat("ask");
    await sleep(2500);

    const takeBox = await page.locator("#take-control").boundingBox();
    if (!takeBox) throw new Error("Take control is not visible");
    await person.click(takeBox.x + takeBox.width / 2, takeBox.y + takeBox.height / 2, 720);
    await page.waitForFunction(() => document.body.dataset.owner === "human-self", null, { timeout: 7000 });
    await beat("takeControl");
    await sleep(1000);

    // The letter R is the page's release shortcut, so the person uses
    // Excalidraw's rectangle toolbar button instead of the keyboard shortcut.
    await clickDesktop(person, page, 600, 175, 700);
    await dragDesktop(person, page, [820, 570], [980, 680], 680, 780);
    await page.keyboard.press("Enter");
    await sleep(160);
    await page.keyboard.type("Cache", { delay: 65 });
    await page.keyboard.press("Escape");
    await beat("cacheBox");

    await clickDesktop(person, page, 183, 322, 700); // light yellow background swatch
    await beat("cacheYellow");
    await sleep(1000);
    await page.keyboard.press("Escape");

    const noteBox = await page.locator("#handoff-note").boundingBox();
    if (!noteBox) throw new Error("the handoff note field is not visible");
    await person.click(noteBox.x + noteBox.width / 2, noteBox.y + noteBox.height / 2, 700);
    await page.keyboard.type(NOTE, { delay: 45 });
    if ((await page.locator("#handoff-note").inputValue()) !== NOTE) {
      throw new Error("the handoff note field does not contain the exact note");
    }
    await beat("noteTyped");

    const releaseBox = await page.locator("#release-control").boundingBox();
    if (!releaseBox) throw new Error("Release control is not visible");
    await person.click(releaseBox.x + releaseBox.width / 2, releaseBox.y + releaseBox.height / 2, 700);
    await page.waitForFunction(() => document.body.dataset.owner !== "human-self", null, { timeout: 7000 });
    await beat("release");
    await person.move(REST.x, REST.y, 760);

    const askResult = await askPromise;
    const askText = textOf(askResult);
    if (!askText.includes(NOTE)) throw new Error(`ask_human did not return the exact note: ${askText}`);

    // After the yellow swatch, keyboard focus stays on that panel button and
    // the letter A never reaches Excalidraw as a tool shortcut. Use the arrow
    // toolbar button here; the first two arrows still use the specified A key.
    await drawAgentArrow(mcp, [900, 360], [900, 570], { toolbar: true });
    await beat("arrow3");
    await mcp.wait(3);
    await beat("end");

    if (RECORD) {
      const savePromise = mcp.tool("record_screen", { mode: "SAVE_RECORDING" }, 100_000);
      await capture.stopAndEncode(path.join(rawDir, "person.mp4"));
      const saveResult = await savePromise;
      recordingFinished = true;
      const render = await renderPayload(mcp, textOf(saveResult));
      if (!render.downloadPath) throw new Error("saved recording did not report a downloadPath");

      const review = await mcp.tool("record_screen", { mode: "REVIEW" }, 45_000);
      const reviewImage = imageOf(review);
      if (reviewImage?.data) {
        await fs.writeFile(path.join(VIDEO_DIR, "agent-review.jpg"), Buffer.from(reviewImage.data, "base64"));
      }
      await downloadRecording(render.downloadPath, path.join(rawDir, "agent.mp4"));
      await contactSheet(path.join(rawDir, "person.mp4"), path.join(rawDir, "person-sheet.png"));
      await contactSheet(path.join(rawDir, "agent.mp4"), path.join(rawDir, "agent-sheet.png"));
      await fs.rm(framesDir, { recursive: true, force: true });
    }

    const completeBeats = beats.complete();
    await fs.writeFile(
      RECORD ? path.join(rawDir, "beats.json") : path.join(rehearsalDir, "beats.json"),
      `${JSON.stringify(completeBeats, null, 2)}\n`,
      "utf8",
    );
    console.log(`${REHEARSE ? "rehearsal" : "capture"} complete`);
  } catch (error) {
    if (RECORD && recordingStarted && !recordingFinished) {
      await mcp.tool("record_screen", { mode: "DISCARD_RECORDING" }, 30_000).catch(() => {});
    }
    throw error;
  } finally {
    if (REHEARSE) await clearCanvas(mcp).catch(() => {});
    await browser.close().catch(() => {});
  }
}

main().catch((error) => {
  console.error(error?.stack || error?.message || String(error));
  process.exitCode = 1;
});
