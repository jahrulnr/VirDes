import Keyboard from "/novnc/core/input/keyboard.js";
import keysyms from "/novnc/core/input/keysymdef.js";
import RFB from "/novnc/core/rfb.js";
import { connectClipboard, copyToThisComputer } from "/clipboard.mjs";
import { connectDesktopKeyboard } from "/desktop-keyboard.mjs";
import { setupHandoff } from "/handoff.mjs";
import { setupEvidence } from "/evidence.mjs";
import { setupFiles } from "/files.mjs";
import { setupPreviews } from "/previews.mjs";
import { controlName, setupEmbed } from "/embed.mjs";
import { setupProfile } from "/profile.mjs";
import { setupTakeover } from "/takeover.mjs";
import { signInWithTicket } from "/ticket.mjs";
import { openSession } from "/session.mjs";
import {
  agentView,
  DEFAULT_IDLE_LIMIT_SECONDS,
  createPointerFilter,
  formatLimit,
  idleControl,
} from "/idle-control.mjs";
import {
  CAMERA_EASING,
  CAMERA_IDLE_TIMEOUT_MS,
  CAMERA_TRANSITION_MS,
  SHOWCASE_IDLE_ZOOM,
  normalizeZoom,
  pointerOrigin,
} from "/zoom.mjs";

const screen = document.querySelector("#desktop-screen");
const desktopViewport = document.querySelector("#desktop-viewport");
const desktopKeyboard = document.querySelector("#desktop-keyboard");
const placeholder = document.querySelector("#feed-placeholder");
const leaseOwner = document.querySelector("#lease-owner");
const leaseDetail = document.querySelector("#lease-detail");
const agentViewLine = document.querySelector("#agent-view");
const takeControl = document.querySelector("#take-control");
const releaseControl = document.querySelector("#release-control");
const credentialsDialog = document.querySelector("#credentials-dialog");
const credentialsForm = document.querySelector("#credentials-form");
const passwordInput = document.querySelector("#vnc-password");
const announcer = document.querySelector("#announcer");
const idleNotice = document.querySelector("#idle-notice");
const idleNoticeText = document.querySelector("#idle-notice-text");
const idleNoticeDismiss = document.querySelector("#idle-notice-dismiss");
const openSidebar = document.querySelector("#open-sidebar");
const collapseSidebar = document.querySelector("#collapse-sidebar");
const sidebarReopen = document.querySelector("#sidebar-reopen");
const feedPlaceholderLabel = document.querySelector("#feed-placeholder-label");
const feedPlaceholderSub = document.querySelector("#feed-placeholder-sub");
const openShortcuts = document.querySelector("#open-shortcuts");
const shortcutsDialog = document.querySelector("#shortcuts-dialog");
const fullscreenLabel = document.querySelector("#fullscreen-label");
const recordingToggle = document.querySelector("#recording-toggle");
const recordingLabel = document.querySelector("#recording-label");
const discardRecording = document.querySelector("#discard-recording");
const rotateButton = document.querySelector("#rotate");
const rotateLabel = document.querySelector("#rotate-label");
const activityLog = document.querySelector("#activity-log");
const storagePanel = document.querySelector("#storage-panel");
const storageStatus = document.querySelector("#storage-status");
const storageUsage = document.querySelector("#storage-usage");
const storagePreview = document.querySelector("#storage-preview");
const storageRun = document.querySelector("#storage-run");
const storageResult = document.querySelector("#storage-result");
// crypto.randomUUID is missing on plain HTTP pages, and in frames inside one.
const sessionId = Array.from(crypto.getRandomValues(new Uint8Array(16)),
  (byte) => byte.toString(16).padStart(2, "0")).join("");
const isEmbedView = document.documentElement.dataset.view === "embed";
// The application around /embed signs in. Opened on its own, /embed asks as usual.
const isEmbedded = isEmbedView && window.parent !== window;
let connection = "connecting";
let failedConnections = 0;
let rfb;
let reconnectTimer;
let passwordWanted = false;
let humanToken = "";
let recordingState = {};
let agentAsks = false;
let agentReason = "";
let ticketReason = "start";
let lastOwner = "";
let desktopZoom = SHOWCASE_IDLE_ZOOM;
let desktopDisplay = { width: 1280, height: 720 };
let desktopOrientation = "landscape";
let rotateBusy = false;
const cameraAnimations = new WeakMap();
let cameraIdleTimer;
let storageFetchAbort = null;
let storagePollTimer = null;
let storagePollErrors = 0;
let storageMutationBusy = false;
let storageJobId = null;
let storageActiveJob = null;
let storageAnnounced = null;
let storageSupersededNoted = false;
let storageJobSettled = false;
let storageNotice = null;
let lastStorageDoc = null;
let storageLoaded = false;
let idleLimitSeconds = DEFAULT_IDLE_LIMIT_SECONDS;
let lastActivityAt = performance.now();
let idleWarned = false;
let idleReleasing = false;

function modKey(event) {
  return event.metaKey || event.ctrlKey;
}

function isTypingContext(target) {
  if (!(target instanceof Element)) return false;
  return Boolean(target.closest("input, textarea, select, [contenteditable='true']"));
}

function updatePageTitle(owner) {
  if (agentAsks) {
    document.title = "VirDes · The agent asks for your help";
    return;
  }
  const suffix = ({
    "human-self": "You have control",
    agent: "Agent operating",
    human: "Another viewer",
    none: "Observer",
  })[owner] || "Observer";
  document.title = `VirDes · ${suffix}`;
}

function isSidebarOpen() {
  return document.body.dataset.sidebarOpen !== "false";
}

function toggleSidebar(open, { focus = true } = {}) {
  // /embed keeps its bar. Its storage may be off limits inside another page.
  if (isEmbedView) return;
  const next = Boolean(open);
  document.body.dataset.sidebarOpen = String(next);
  localStorage.setItem("virdes.sidebar", next ? "open" : "closed");
  openSidebar.setAttribute("aria-expanded", String(next));
  collapseSidebar.setAttribute("aria-expanded", String(next));
  if (sidebarReopen) sidebarReopen.hidden = next;
  if (!focus) return;
  if (next) collapseSidebar.focus();
  else openSidebar.focus();
}

function desktopSurfaces() {
  return [...desktopViewport.querySelectorAll("canvas")];
}

function prefersReducedCameraMotion() {
  return window.matchMedia?.("(prefers-reduced-motion: reduce)")?.matches === true;
}

function setCameraOrigin(pivot) {
  const origin = pointerOrigin(pivot, desktopDisplay, desktopZoom);
  const target = `${origin.x} ${origin.y}`;
  desktopViewport.style.setProperty("--desktop-zoom-origin-x", origin.x);
  desktopViewport.style.setProperty("--desktop-zoom-origin-y", origin.y);

  for (const surface of desktopSurfaces()) {
    const current = getComputedStyle(surface).transformOrigin;
    cameraAnimations.get(surface)?.cancel();
    surface.style.transformOrigin = target;
    if (prefersReducedCameraMotion() || typeof surface.animate !== "function") continue;
    const animation = surface.animate(
      [{ transformOrigin: current }, { transformOrigin: target }],
      { duration: CAMERA_TRANSITION_MS, easing: CAMERA_EASING },
    );
    cameraAnimations.set(surface, animation);
  }
}

function setDesktopZoom(
  value,
  { pivot = null, announce = true, instantZoom = false } = {},
) {
  desktopZoom = normalizeZoom(value);
  if (pivot) setCameraOrigin(pivot);

  const surfaces = desktopSurfaces();
  if (instantZoom) {
    for (const surface of surfaces) {
      cameraAnimations.get(surface)?.cancel();
      surface.style.transition = "none";
    }
  }
  desktopViewport.style.setProperty("--desktop-zoom", String(desktopZoom));
  if (instantZoom) {
    for (const surface of surfaces) getComputedStyle(surface).transform;
    for (const surface of surfaces) surface.style.removeProperty("transition");
  }
  const level = `${Math.round(desktopZoom * 100)}%`;
  if (announce) announcer.textContent = `Desktop zoom ${level}`;
}

function scheduleCameraIdle() {
  clearTimeout(cameraIdleTimer);
  cameraIdleTimer = setTimeout(() => {
    if (document.body.dataset.owner !== "human-self") {
      setDesktopZoom(SHOWCASE_IDLE_ZOOM, { announce: false });
    }
  }, CAMERA_IDLE_TIMEOUT_MS);
}

setDesktopZoom(desktopZoom, { announce: false });

function websocketUrl() {
  const protocol = location.protocol === "https:" ? "wss:" : "ws:";
  return `${protocol}//${location.host}/websockify`;
}

function disconnectStream() {
  if (rfb) {
    try { rfb.disconnect(); } catch { /* The transport is already gone. */ }
    rfb = undefined;
  }
}

function connect() {
  clearTimeout(reconnectTimer);
  disconnectStream();
  setFeedStatus("Connecting to desktop", "Opening WebSocket to VNC bridge");
  const stream = new RFB(desktopViewport, websocketUrl(), { shared: true });
  rfb = stream;
  passwordWanted = false;
  stream.scaleViewport = true;
  stream.resizeSession = false;
  // Control outlives a dropped connection.
  stream.viewOnly = document.body.dataset.owner !== "human-self";
  // noVNC calls this when the desktop is clicked and would focus its canvas,
  // which cannot receive text.
  stream.focus = () => desktopKeyboard.focus({ preventScroll: true });
  stream.qualityLevel = 7;
  stream.compressionLevel = 3;

  stream.addEventListener("connect", () => {
    placeholder.remove();
    failedConnections = 0;
    noteConnection("connected");
    announcer.textContent = "Remote desktop connected";
  });
  stream.addEventListener("credentialsrequired", () => {
    if (humanToken) {
      stream.sendCredentials({ password: humanToken });
      return;
    }
    passwordWanted = true;
    if (embed) {
      embed.askForTicket(ticketReason);
      return;
    }
    setFeedStatus("Authenticating", "Enter the VNC password to continue");
    if (!credentialsDialog.open) credentialsDialog.showModal();
    passwordInput.focus();
  });
  stream.addEventListener("securityfailure", () => {
    humanToken = "";
    syncRotateButton();
    if (embed) {
      ticketReason = "expired";
      return;
    }
    passwordInput.value = "";
    passwordInput.setAttribute("aria-invalid", "true");
    announcer.textContent = "VNC password rejected";
    if (!credentialsDialog.open) credentialsDialog.showModal();
  });
  stream.addEventListener("disconnect", () => {
    if (stream !== rfb) return; // replaced by a newer connection
    passwordWanted = false;
    // noVNC calls a restart of the VNC server a clean disconnect, so retry always.
    // Without a password this follows a rejected one, which was just announced.
    if (humanToken) announcer.textContent = "Remote desktop connection lost, reconnecting";
    desktopViewport.append(placeholder);
    failedConnections += 1;
    if (embed && failedConnections > 3) {
      setFeedStatus("The desktop does not answer", "It may have stopped. Trying again");
      noteConnection("unreachable");
    } else {
      setFeedStatus("Connection lost", "Reconnecting to desktop");
      noteConnection("disconnected");
    }
    clearTimeout(reconnectTimer);
    reconnectTimer = setTimeout(open, 2000);
  });
}

connectDesktopKeyboard(desktopKeyboard, {
  createKeyboard: (field) => new Keyboard(field),
  lookup: keysyms.lookup,
  sendKey: (keysym, code, down) => rfb?.sendKey(keysym, code, down),
  beforePaste: (text) => clipboard.beforePaste(text),
  afterCopy: () => clipboard.mayHaveCopied(),
  isMac: /mac/i.test(navigator.platform),
});

const callClipboard = (action, fields) => api(`/api/v1/clipboard/${action}`, {
  method: "POST",
  human: true,
  body: JSON.stringify({ sessionId, ...fields }),
});
const clipboard = connectClipboard({
  read: () => callClipboard("read"),
  write: (text) => callClipboard("write", { text }),
  copy: copyToThisComputer,
  report: showNotice,
});
window.addEventListener("focus", () => clipboard.thisComputerIsNewer());
document.addEventListener("copy", () => clipboard.thisComputerIsNewer());
// A menu in the desktop can copy too. noVNC stops the event before it bubbles.
desktopViewport.addEventListener("pointerup", () => clipboard.mayHaveCopied(), { capture: true });

function noteConnection(name) {
  connection = name;
  embed?.publish();
}

function setFeedStatus(label, sub = "") {
  if (feedPlaceholderLabel) feedPlaceholderLabel.textContent = label;
  if (feedPlaceholderSub) feedPlaceholderSub.textContent = sub;
}

credentialsForm.addEventListener("submit", (event) => {
  event.preventDefault();
  const password = passwordInput.value;
  if (!password) return;
  passwordInput.removeAttribute("aria-invalid");
  passwordInput.value = "";
  credentialsDialog.close();
  signIn(password);
});

function signIn(password) {
  humanToken = password;
  syncRotateButton();
  void handoff.refresh();
  // A connection that is still starting asks for it later and uses humanToken.
  if (passwordWanted) {
    passwordWanted = false;
    rfb.sendCredentials({ password });
  }
}

async function open() {
  const session = await openSession({ api });
  if (session.state === "refused") {
    setFeedStatus(
      "Cannot sign in from this address",
      "Open this page as http://localhost on the computer that runs the desktop, or set a password for it.",
    );
    return;
  }
  if (session.state === "open") {
    signIn(session.token);
    if (credentialsDialog.open) credentialsDialog.close();
  }
  connect();
}

async function api(path, options = {}) {
  const { human = false, headers = {}, ...request } = options;
  const response = await fetch(path, {
    ...request,
    headers: {
      "Content-Type": "application/json",
      ...(human && humanToken ? { "X-Human-Control-Token": humanToken } : {}),
      ...headers,
    },
  });
  const body = response.status === 204 ? null : await response.json();
  if (!response.ok) {
    const error = new Error(body?.error?.message || `Request failed (${response.status})`);
    error.httpStatus = response.status;
    throw error;
  }
  return body;
}

function renderLease(state) {
  const isOurs = state.owner === "human" && state.ownerId === sessionId;
  const owner = isOurs ? "human-self" : state.owner;
  document.body.dataset.owner = owner;
  takeControl.disabled = isOurs;
  releaseControl.disabled = !isOurs;
  takeControl.setAttribute("aria-pressed", String(isOurs));
  releaseControl.setAttribute("aria-pressed", String(isOurs));
  if (rfb) rfb.viewOnly = !isOurs;
  desktopKeyboard.disabled = !isOurs;
  updatePageTitle(owner);

  if (isOurs) {
    leaseOwner.textContent = "You";
    leaseDetail.textContent = "Keyboard and pointer are live";
  } else if (state.owner === "agent") {
    leaseOwner.textContent = "AI operator";
    leaseDetail.textContent = "Watching the agent work";
  } else if (state.owner === "human") {
    leaseOwner.textContent = "Another viewer";
    leaseDetail.textContent = "This feed is view-only";
  } else {
    leaseOwner.textContent = "Observer";
    leaseDetail.textContent = "No input is being sent";
  }
  renderAgentView();
  if (owner !== lastOwner) {
    lastOwner = owner;
    clipboard.setActive(isOurs);
    handoff.onOwner();
  }
  embed?.publish();
}

// Says whether the agent can see the screen, and what a recording does meanwhile.
function renderAgentView() {
  const { private: hidden, text } = agentView(document.body.dataset.owner, recordingState);
  agentViewLine.dataset.private = String(hidden);
  agentViewLine.textContent = text;
}

async function refreshDesktopHealth() {
  try {
    const health = await api("/api/v1/health", { method: "GET", headers: {} });
    if (health?.display) applyDisplay(health.display);
    const idleLimit = health?.handoff?.idleLimitSeconds;
    if (Number.isInteger(idleLimit) && idleLimit >= 0) idleLimitSeconds = idleLimit;
    if (health?.recording) syncRecordingControls(health.recording);
    if (health?.profile) profile.show(health.profile);
    if (health?.takeover) takeover.show(health.takeover);
    if (health?.showcase && document.body.dataset.owner !== "human-self") {
      setDesktopZoom(health.showcase.zoom, {
        pivot: health.showcase.pivot,
        announce: false,
      });
      if (health.showcase.zoom > SHOWCASE_IDLE_ZOOM) scheduleCameraIdle();
      else clearTimeout(cameraIdleTimer);
    }
  } catch {
    if (displayMeta) displayMeta.textContent = "Framebuffer unknown";
  }
}

const displayMeta = document.querySelector("#display-meta");

function syncRecordingControls(recording = {}) {
  if (!recordingToggle) return;
  recordingState = recording;
  renderAgentView();
  const active = Boolean(recording.active);
  recordingToggle.dataset.active = String(active);
  recordingToggle.setAttribute("aria-pressed", String(active));
  recordingToggle.setAttribute("aria-label", active ? "Stop and save recording" : "Start screen recording");
  recordingToggle.title = active ? "Stop and save recording" : "Start screen recording";
  if (recordingLabel) recordingLabel.textContent = active ? "Stop" : "Record";
  if (discardRecording) discardRecording.hidden = !active;
}

async function refreshLease() {
  try {
    renderLease(await api("/api/v1/control", { method: "GET", headers: {} }));
  } catch (error) {
    leaseDetail.textContent = error.message;
  }
}

async function claimControl() {
  if (document.body.dataset.takeover === "locked") {
    showNotice("Control is locked. Choose Unlock control first.");
    throw new Error("Control is locked");
  }
  takeControl.dataset.loading = "true";
  try {
    const state = await api("/api/v1/control/human/claim", {
      method: "POST",
      human: true,
      body: JSON.stringify({ sessionId }),
    });
    noteActivity();
    hideIdleNotice();
    renderLease(state);
    // Showcase zoom belongs to the AI observer. Return the visual surface to
    // 1:1 before human input reaches noVNC, whose coordinates are unzoomed.
    setDesktopZoom(1, { announce: false, instantZoom: true });
    screen.focus();
    announcer.textContent = "You now control the remote desktop";
  } catch (error) {
    announcer.textContent = error.message;
    throw error;
  } finally {
    takeControl.dataset.loading = "false";
  }
}

async function returnControl() {
  const note = handoff.takeNote();
  try {
    const state = await api("/api/v1/control/human/release", {
      method: "POST",
      human: true,
      body: JSON.stringify(note ? { sessionId, note } : { sessionId }),
    });
    renderLease(state);
    refreshDesktopHealth();
    announcer.textContent = "Control returned to observer mode";
    // The field or button that had the focus is gone; Tab goes on from here.
    if (document.activeElement === document.body) takeControl.focus();
  } catch (error) {
    handoff.restoreNote(note);
    announcer.textContent = error.message;
    throw error;
  }
}

// Both have already said what went wrong.
const shown = () => {};
takeControl.addEventListener("click", () => claimControl().catch(shown));
releaseControl.addEventListener("click", () => returnControl().catch(shown));

openSidebar.addEventListener("click", () => toggleSidebar(!isSidebarOpen()));
collapseSidebar.addEventListener("click", () => toggleSidebar(false));
openShortcuts?.addEventListener("click", () => shortcutsDialog?.showModal());

function hideIdleNotice() {
  idleWarned = false;
  idleNotice.hidden = true;
}

function showNotice(text) {
  idleWarned = false;
  idleNoticeText.textContent = text;
  idleNoticeDismiss.hidden = false;
  idleNotice.hidden = false;
  announcer.textContent = text;
}

function noteActivity() {
  lastActivityAt = performance.now();
  if (idleWarned) hideIdleNotice();
}

function currentIdleControl() {
  return idleControl(performance.now() - lastActivityAt, idleLimitSeconds);
}

async function releaseIdleControl() {
  if (idleReleasing) return;
  idleReleasing = true;
  try {
    const state = await api("/api/v1/control/human/release", {
      method: "POST",
      human: true,
      body: JSON.stringify({ sessionId }),
    });
    renderLease(state);
    refreshDesktopHealth();
  } catch {
    // The heartbeat has stopped, so the lease ends by itself within 30 seconds.
    await refreshLease();
  } finally {
    idleReleasing = false;
  }
  if (document.body.dataset.owner === "human-self") return;
  showNotice(`Control was released after ${formatLimit(idleLimitSeconds)} without input. The agent can use the desktop now.`);
}

function checkIdleControl() {
  if (document.body.dataset.owner !== "human-self") {
    if (idleWarned) hideIdleNotice();
    return;
  }
  const { phase, secondsLeft } = currentIdleControl();
  if (phase === "expired") {
    void releaseIdleControl();
  } else if (phase === "warning") {
    idleNoticeText.textContent = `No input for a while. Control will be released in ${secondsLeft} s. Move the pointer or press a key to keep it.`;
    if (!idleWarned) announcer.textContent = idleNoticeText.textContent;
    idleWarned = true;
    idleNoticeDismiss.hidden = true;
    idleNotice.hidden = false;
  }
}

// noVNC stops these events before they bubble, so listen in the capture phase.
// Text can arrive without a key press, so input counts as well.
const pointerMoved = createPointerFilter();
for (const type of ["keydown", "input", "pointerdown", "wheel"]) {
  window.addEventListener(type, noteActivity, { capture: true, passive: true });
}
window.addEventListener("pointermove", (event) => {
  if (pointerMoved(event)) noteActivity();
}, { capture: true, passive: true });
idleNoticeDismiss.addEventListener("click", hideIdleNotice);
setInterval(checkIdleControl, 1000);

async function claimHumanControl() {
  if (document.body.dataset.owner === "human-self") return;
  takeControl.click();
}

async function releaseHumanControl() {
  if (document.body.dataset.owner !== "human-self") return;
  releaseControl.click();
}

// While a person has control every key goes to the desktop, so this one has to be
// caught before noVNC sees it. Without it the keyboard could not leave the desktop.
window.addEventListener("keydown", (event) => {
  if (event.target !== desktopKeyboard || !modKey(event) || !event.shiftKey || event.key !== "Enter") return;
  event.preventDefault();
  event.stopImmediatePropagation();
  desktopKeyboard.blur(); // lets go of Ctrl and Shift inside the desktop
  releaseHumanControl();
}, { capture: true });

document.addEventListener("keydown", (event) => {
  if (event.key === "Escape") {
    if (shortcutsDialog?.open) {
      shortcutsDialog.close();
      return;
    }
  }
  if (isTypingContext(event.target)) return;
  if (event.key === "?" && !modKey(event)) {
    event.preventDefault();
    shortcutsDialog?.showModal();
    return;
  }
  if (modKey(event) && event.key === ".") {
    event.preventDefault();
    toggleSidebar(!isSidebarOpen());
    return;
  }
  if (modKey(event) && event.shiftKey && event.key.toLowerCase() === "f") {
    event.preventDefault();
    document.querySelector("#fullscreen")?.click();
    return;
  }
  if (modKey(event) && event.shiftKey && event.key === "Enter") {
    event.preventDefault();
    releaseHumanControl();
    return;
  }
  if (modKey(event) && event.key === "Enter") {
    event.preventDefault();
    claimHumanControl();
    return;
  }
  if (!modKey(event) && !event.altKey && event.key.toLowerCase() === "t") {
    event.preventDefault();
    claimHumanControl();
    return;
  }
  if (!modKey(event) && !event.altKey && event.key.toLowerCase() === "r") {
    event.preventDefault();
    releaseHumanControl();
  }
});

document.addEventListener("fullscreenchange", () => {
  if (fullscreenLabel) {
    fullscreenLabel.textContent = document.fullscreenElement ? "Exit fullscreen" : "Fullscreen";
  }
});

document.querySelector("#fullscreen").addEventListener("click", async () => {
  if (!document.fullscreenElement) await document.querySelector("#virdes-stage").requestFullscreen();
  else await document.exitFullscreen();
});

let eventSource;
let recordingTimer;

function applyShowcaseCameraEvent(event) {
  if (event.kind !== "showcase.camera") return;
  if (document.body.dataset.owner === "human-self") return;
  const detail = event.detail || {};
  const width = detail.display?.width;
  const height = detail.display?.height;
  if (width && height) desktopDisplay = { width, height };
  setDesktopZoom(detail.zoom, { pivot: detail.pivot, announce: false });
  if (detail.zoom > SHOWCASE_IDLE_ZOOM) scheduleCameraIdle();
  else clearTimeout(cameraIdleTimer);
}

function appendActivityLine(event) {
  if (!activityLog || ["heartbeat", "showcase.camera"].includes(event.kind)) return;
  const line = `[${event.kind}] ${event.title}`;
  activityLog.textContent = `${activityLog.textContent}${line}\n`.slice(-4000);
}

function connectActivityStream() {
  if (eventSource) eventSource.close();
  eventSource = new EventSource("/api/v1/events/stream");
  eventSource.onmessage = (message) => {
    try {
      const event = JSON.parse(message.data);
      applyShowcaseCameraEvent(event);
      appendActivityLine(event);
      evidence.onEvent(event);
      handoff.onEvent(event);
      profile.onEvent(event);
      takeover.onEvent(event);
      if (event.kind.startsWith("control.")) void refreshLease();
      if (event.kind === "display.changed") {
        applyDisplay(event.detail);
        void refreshDesktopHealth();
      }
      if (event.kind.startsWith("recording.")) {
        // The agent starts and stops recordings too. One look after a burst is enough.
        clearTimeout(recordingTimer);
        recordingTimer = setTimeout(refreshRecording, 150);
      }
    } catch {
      /* ignore malformed stream payloads */
    }
  };
}

async function refreshRecording() {
  try {
    const { recording } = await api("/api/v1/health", { method: "GET", headers: {} });
    syncRecordingControls(recording);
  } catch {
    // The next recording event or sign-in tries again.
  }
}

async function recordingAction(path, active) {
  if (!recordingToggle) return;
  recordingToggle.disabled = true;
  if (discardRecording) discardRecording.disabled = true;
  try {
    const result = await api(path, { method: "POST", human: true, body: "{}" });
    syncRecordingControls({ active });
    announcer.textContent = result?.path
      ? `Recording saved to ${result.path}`
      : `Recording ${result?.status || "updated"}`;
    await refreshDesktopHealth();
  } catch (error) {
    announcer.textContent = error.message;
  } finally {
    recordingToggle.disabled = false;
    if (discardRecording) discardRecording.disabled = false;
  }
}

recordingToggle?.addEventListener("click", () => {
  const active = recordingToggle.dataset.active === "true";
  recordingAction(active ? "/api/v1/recording/stop" : "/api/v1/recording/start", !active);
});
discardRecording?.addEventListener("click", () => recordingAction("/api/v1/recording/discard", false));

// applyDisplay takes the {width, height, orientation} a health read or a
// display.changed event reports and keeps the stage's size, caption, and the
// rotate button's target in step, without a reload.
function applyDisplay(display) {
  const width = display?.width;
  const height = display?.height;
  if (width && height) {
    desktopDisplay = { width, height };
    if (displayMeta) displayMeta.textContent = `${width}×${height} framebuffer`;
  }
  if (display?.orientation === "portrait" || display?.orientation === "landscape") {
    desktopOrientation = display.orientation;
  }
  syncRotateButton();
}

function syncRotateButton() {
  if (!rotateButton || !rotateLabel) return;
  const target = desktopOrientation === "portrait" ? "landscape" : "portrait";
  const label = target === "portrait" ? "Portrait" : "Landscape";
  const action = `Switch to a ${target} screen`;
  rotateLabel.textContent = label;
  rotateButton.title = action;
  rotateButton.setAttribute("aria-label", action);
  rotateButton.disabled = isEmbedView || rotateBusy || !humanToken;
}

async function rotateDisplay() {
  if (isEmbedView || !rotateButton || rotateButton.disabled) return;
  const orientation = desktopOrientation === "portrait" ? "landscape" : "portrait";
  rotateBusy = true;
  syncRotateButton();
  try {
    const state = await api("/api/v1/display", {
      method: "POST",
      human: true,
      body: JSON.stringify({ orientation, sessionId }),
    });
    applyDisplay(state);
    announcer.textContent = `Screen is now ${state.width}×${state.height}`;
    await refreshDesktopHealth();
  } catch (error) {
    showNotice(error.message);
  } finally {
    rotateBusy = false;
    syncRotateButton();
  }
}

rotateButton?.addEventListener("click", () => void rotateDisplay());
syncRotateButton();

const handoff = setupHandoff({
  api,
  isSignedIn: () => Boolean(humanToken),
  getOwner: () => document.body.dataset.owner,
  announce: (text) => { announcer.textContent = text; },
  onChange: ({ pending, working, reason }) => {
    agentAsks = pending;
    agentReason = pending || working ? reason : "";
    embed?.publish();
    updatePageTitle(document.body.dataset.owner);
    // The reason and the note are in the sidebar while the person works, and so is
    // the way out of a lock.
    const locked = pending && document.body.dataset.takeover === "locked";
    if ((working || locked) && !isSidebarOpen()) toggleSidebar(true, { focus: false });
  },
});

const embed = isEmbedded ? setupEmbed({
  api,
  getState: () => ({
    connection,
    control: controlName(document.body.dataset.owner),
    takeover: document.body.dataset.takeover ?? null,
    request: agentReason ? { reason: agentReason, pending: agentAsks } : null,
    display: desktopDisplay,
  }),
  signIn: (password) => {
    ticketReason = "expired";
    signIn(password);
  },
  setStatus: setFeedStatus,
  commands: {
    take_control: claimControl,
    release_control: (note) => {
      if (document.body.dataset.owner !== "human-self") throw new Error("This page does not have control");
      if (note) handoff.restoreNote(note);
      return returnControl();
    },
    focus: () => (document.body.dataset.owner === "human-self" ? desktopKeyboard : takeControl).focus(),
  },
}) : null;

const profile = setupProfile({
  api,
  isSignedIn: () => Boolean(humanToken),
  announce: (message) => { announcer.textContent = message; },
});

const takeover = setupTakeover({
  api,
  isSignedIn: () => Boolean(humanToken),
  announce: (message) => { announcer.textContent = message; },
  getOwner: () => document.body.dataset.owner,
  takeControl: claimControl,
  onShow: () => embed?.publish(),
});

const evidence = setupEvidence({
  panel: document.querySelector("#evidence-panel"),
  api,
  isSignedIn: () => Boolean(humanToken),
  announce: (text) => { announcer.textContent = text; },
});

setupFiles({
  panel: document.querySelector("#files-panel"),
  api,
  token: () => humanToken,
  announce: (text) => { announcer.textContent = text; },
});

setupPreviews({
  panel: document.querySelector("#previews-panel"),
  api,
  isSignedIn: () => Boolean(humanToken),
  announce: (text) => { announcer.textContent = text; },
});

const STORAGE_POLL_MS = 1500;
const STORAGE_GET_TIMEOUT_MS = 5000;
const STORAGE_POST_TIMEOUT_MS = 5000;
const STORAGE_MAX_POLL_ERRORS = 3;
const STORAGE_UNKNOWN_OUTCOME =
  "Cleanup submission outcome unknown; reopen Disk usage to check the latest job.";
const STORAGE_CATEGORY_LABELS = {
  scratch: "Scratch",
  temp: "Temp cache",
  cache: "Package caches",
  toolchains: "Toolchains",
  downloads: "Downloads",
  artifacts: "Artifacts",
  screenshots: "Screenshots",
  recordings: "Recordings",
  workspace: "Workspace",
};

function formatStorageBytes(value) {
  if (typeof value !== "number" || !Number.isFinite(value)) return "unknown";
  const units = ["B", "KiB", "MiB", "GiB", "TiB"];
  let size = value;
  let unit = 0;
  while (size >= 1024 && unit < units.length - 1) {
    size /= 1024;
    unit += 1;
  }
  const text = unit === 0 ? String(Math.round(size)) : size.toFixed(1);
  return `${text} ${units[unit]}`;
}

function storagePanelOpen() {
  return Boolean(storagePanel?.open && !document.hidden);
}

function storageButtonsLocked() {
  return storageMutationBusy
    || storageActiveJob?.state === "running"
    || Boolean(lastStorageDoc?.busy);
}

function setStorageButtonsDisabled(disabled) {
  if (storagePreview) storagePreview.disabled = disabled;
  if (storageRun) storageRun.disabled = disabled;
}

function renderStorageStatus(doc) {
  if (!storageStatus || !storageUsage || !doc) return;
  const free = formatStorageBytes(doc.freeBytes);
  const total = formatStorageBytes(doc.totalBytes);
  const auto = doc.autoEnabled ? "auto cleanup on" : "auto cleanup off";
  const notice = storageNotice ? ` · ${storageNotice}` : "";
  storageStatus.textContent = `${free} free of ${total} · ${auto}${notice}`;

  storageUsage.textContent = "";
  const categories = doc.categories && typeof doc.categories === "object"
    ? doc.categories
    : {};
  for (const [key, label] of Object.entries(STORAGE_CATEGORY_LABELS)) {
    const entry = categories[key];
    if (!entry || typeof entry !== "object") continue;
    const row = document.createElement("div");
    const name = document.createElement("dt");
    name.textContent = label;
    const value = document.createElement("dd");
    value.textContent = formatStorageBytes(entry.bytes)
      + (entry.complete === false ? " (partial scan)" : "");
    row.append(name, value);
    storageUsage.append(row);
  }

  const warnings = Array.isArray(doc.warnings) ? doc.warnings : [];
  for (const warning of warnings.slice(0, 4)) {
    const row = document.createElement("div");
    const name = document.createElement("dt");
    name.textContent = "Notice";
    const value = document.createElement("dd");
    value.textContent = String(warning);
    row.append(name, value);
    storageUsage.append(row);
  }

  const workspace = doc.workspace && typeof doc.workspace === "object"
    ? doc.workspace
    : {};
  const largest = Array.isArray(workspace.largest) ? workspace.largest : [];
  if (largest.length) {
    const row = document.createElement("div");
    const name = document.createElement("dt");
    name.textContent = "Workspace projects";
    const value = document.createElement("dd");
    value.textContent = largest
      .slice(0, 3)
      .map((item) => `${item.path}: ${formatStorageBytes(item.bytes)}`)
      .join("; ");
    row.append(name, value);
    storageUsage.append(row);
  }
  const duplicates = Array.isArray(workspace.duplicates) ? workspace.duplicates : [];
  if (duplicates.length) {
    const row = document.createElement("div");
    const name = document.createElement("dt");
    name.textContent = "Possible duplicate projects";
    const value = document.createElement("dd");
    value.textContent = duplicates
      .slice(0, 3)
      .map((group) => (Array.isArray(group) ? group.join(", ") : String(group)))
      .join(" · ");
    row.append(name, value);
    storageUsage.append(row);
  }
}

function renderStorageJob(job) {
  if (!storageResult) return;
  if (!job || typeof job !== "object") {
    // First read keeps the panel quiet; an empty read says so explicitly.
    storageResult.hidden = !storageLoaded;
    storageResult.textContent = storageLoaded ? "No cleanup jobs yet." : "";
    return;
  }
  const lines = [];
  const isRun = job.action === "run";
  if (job.state === "running") {
    lines.push(isRun ? "Cleanup running…" : "Cleanup preview running…");
  } else if (job.state === "completed") {
    if (typeof job.message === "string" && job.message) lines.push(job.message);
    if (isRun && typeof job.freedBytes === "number" && job.freedBytes > 0) {
      lines.push(`Freed ${formatStorageBytes(job.freedBytes)}.`);
    }
    const evictions = Array.isArray(job.evictions) ? job.evictions : [];
    for (const eviction of evictions.slice(0, 6)) {
      if (!eviction || typeof eviction !== "object") continue;
      const status = String(eviction.status || "unknown");
      const freed = typeof eviction.freedBytes === "number"
        ? `, ${formatStorageBytes(eviction.freedBytes)}`
        : "";
      lines.push(`Cache ${eviction.key || "store"}: ${status}${freed}`);
    }
    const candidates = Array.isArray(job.candidates) ? job.candidates : [];
    if (candidates.length) {
      lines.push("Candidates:");
      const shown = candidates.slice(0, 8);
      for (const candidate of shown) {
        if (!candidate || typeof candidate !== "object") continue;
        lines.push(
          `  ${candidate.path} — ${formatStorageBytes(candidate.bytes)}`
          + ` (${candidate.reason || "cleanup"})`,
        );
      }
      const total = Number(job.candidateCount) || candidates.length;
      if (total > shown.length) {
        lines.push(`  …and ${total - shown.length} more`);
      }
    } else if (!isRun) {
      lines.push("No cleanup candidates found.");
    }
    const skipped = job.skipped && typeof job.skipped === "object"
      ? job.skipped
      : {};
    const skipEntries = Object.entries(skipped).filter(([, count]) => count > 0);
    if (skipEntries.length) {
      lines.push(
        "Skipped: "
        + skipEntries.map(([reason, count]) => `${reason} ×${count}`).join(", "),
      );
    }
  } else {
    lines.push(
      `Cleanup ${isRun ? "run" : "preview"} ${String(job.state || "unknown")}.`,
    );
    if (typeof job.message === "string" && job.message) lines.push(job.message);
  }
  const jobWarnings = Array.isArray(job.warnings) ? job.warnings : [];
  for (const warning of jobWarnings.slice(0, 3)) {
    lines.push(`Warning: ${warning}`);
  }
  storageResult.textContent = lines.join("\n") || "Cleanup finished.";
  storageResult.hidden = false;
}

function scheduleStoragePoll(state) {
  clearTimeout(storagePollTimer);
  storagePollTimer = null;
  if (!storagePanelOpen()) return;
  const busy = Boolean(
    state && (state.busy || (state.job && state.job.state === "running")),
  );
  if (!busy) return;
  storagePollTimer = setTimeout(() => void refreshStorage(), STORAGE_POLL_MS);
}

function announceStorageJob(job, previousJob) {
  if (!job || typeof job !== "object") return;
  if (!job || typeof job.id !== "string") return;
  if (job.state !== "completed" && job.state !== "failed") return;
  const key = `${job.id}:${job.state}`;
  if (storageAnnounced === key) return;
  // Only announce jobs we watched run or submitted; a stale completed job
  // on first open stays quiet.
  const watched =
    storageJobId === job.id ||
    (previousJob && previousJob.id === job.id && previousJob.state === "running");
  if (!watched) return;
  storageAnnounced = key;
  const label = job.action === "run" ? "cleanup" : "cleanup preview";
  if (job.state === "failed") {
    announcer.textContent = `${label} failed.`;
    return;
  }
  if (job.action === "run") {
    const freed = typeof job.freedBytes === "number" && job.freedBytes > 0
      ? `, freed ${formatStorageBytes(job.freedBytes)}`
      : "";
    announcer.textContent = `Cleanup finished${freed}.`;
  } else {
    const count = Number(job.candidateCount) || 0;
    announcer.textContent = count > 0
      ? `Cleanup preview finished: ${count} candidate${count === 1 ? "" : "s"}.`
      : "Cleanup preview finished: no candidates.";
  }
}

async function refreshStorage() {
  if (!storagePanelOpen() || storageMutationBusy) return null;
  storageFetchAbort?.abort();
  const controller = new AbortController();
  storageFetchAbort = controller;
  const timeout = window.setTimeout(
    () => controller.abort(),
    STORAGE_GET_TIMEOUT_MS,
  );
  try {
    const doc = await api("/api/v1/storage", {
      method: "GET",
      human: true,
      signal: controller.signal,
    });
    if (storageFetchAbort !== controller || !storagePanelOpen()) return null;
    storagePollErrors = 0;
    lastStorageDoc = doc;
    storageLoaded = true;
    renderStorageStatus(doc);
    const previousJob = storageActiveJob;
    const job = doc && doc.job;
    storageActiveJob = job && typeof job === "object" ? job : null;
    renderStorageJob(storageActiveJob);
    announceStorageJob(storageActiveJob, previousJob);
    // A different or missing latest job means the one we submitted was
    // superseded or lost to a service restart before we saw it finish;
    // say so once. A job we already saw reach a terminal state is settled.
    if (
      storageJobId
      && !storageJobSettled
      && storageActiveJob
      && storageActiveJob.id === storageJobId
      && storageActiveJob.state !== "running"
    ) {
      storageJobSettled = true;
    }
    if (storageJobId && !storageJobSettled && !storageSupersededNoted) {
      if (!storageActiveJob || storageActiveJob.id !== storageJobId) {
        storageSupersededNoted = true;
        storageJobSettled = true;
        storageNotice = "earlier cleanup job outcome unknown";
        renderStorageStatus(doc);
      }
    }
    scheduleStoragePoll(doc);
    setStorageButtonsDisabled(storageButtonsLocked());
    return doc;
  } catch (error) {
    if (storageFetchAbort !== controller || !storagePanelOpen()) {
      return null;
    }
    const message = error.name === "AbortError"
      ? "request timed out"
      : error.message;
    // Retries are only for a submitted job still in flight; ordinary
    // refresh failures keep the last reading without a retry loop.
    const tracking = Boolean(
      storageJobId
      && storageActiveJob
      && storageActiveJob.id === storageJobId
      && storageActiveJob.state === "running",
    );
    if (tracking && storagePollErrors < STORAGE_MAX_POLL_ERRORS) {
      storagePollErrors += 1;
      storageStatus.textContent =
        `Disk usage refresh failed: ${message} — retrying.`;
      storagePollTimer = setTimeout(
        () => void refreshStorage(),
        Math.min(10000, STORAGE_POLL_MS * storagePollErrors),
      );
      return null;
    }
    storageStatus.textContent = lastStorageDoc
      ? `Disk usage refresh failed: ${message} — showing the last reading.`
      : `Disk usage unavailable: ${message}`;
    return null;
  } finally {
    window.clearTimeout(timeout);
    if (storageFetchAbort === controller) storageFetchAbort = null;
  }
}

function openStoragePanel() {
  return refreshStorage();
}

function closeStoragePanel() {
  storageFetchAbort?.abort();
  storageFetchAbort = null;
  clearTimeout(storagePollTimer);
  storagePollTimer = null;
}

async function storageAction(action) {
  if (storageMutationBusy || !storagePanelOpen()) return;
  // Stop any in-flight status GET so it cannot overwrite the submitting
  // state or race the job it may return.
  closeStoragePanel();
  storageMutationBusy = true;
  storageNotice = null;
  setStorageButtonsDisabled(true);
  if (storageResult) {
    storageResult.hidden = false;
    storageResult.textContent = `Submitting cleanup ${action}…`;
  }
  // accepted: the server returned a job; unknown: the write may have
  // landed. Both reconcile with one GET after the POST settles.
  let accepted = false;
  let unknownOutcome = false;
  try {
    const job = await api("/api/v1/storage", {
      method: "POST",
      human: true,
      body: JSON.stringify({ action }),
      signal: AbortSignal.timeout(STORAGE_POST_TIMEOUT_MS),
    });
    if (job && typeof job === "object") {
      accepted = true;
      if (typeof job.id === "string") storageJobId = job.id;
      storageActiveJob = job;
      storageSupersededNoted = false;
      storageJobSettled = false;
      if (storagePanelOpen()) {
        renderStorageJob(job);
        setStorageButtonsDisabled(storageButtonsLocked());
        scheduleStoragePoll({ job });
      }
    }
  } catch (error) {
    const status = error && typeof error.httpStatus === "number"
      ? error.httpStatus
      : 0;
    const rejected = status === 401 || status === 403
      || status === 409 || status === 422;
    if (!rejected) {
      // Timeout, network failure, or 5xx: the write may have landed, so
      // keep the unknown-outcome notice across the reconcile refresh.
      unknownOutcome = true;
      storageNotice = "cleanup submission outcome unknown";
    }
    if (storagePanelOpen()) {
      if (rejected) {
        // Explicit rejections mean nothing was submitted.
        storageStatus.textContent = `Cleanup ${action} rejected: ${error.message}`;
      } else {
        storageStatus.textContent = STORAGE_UNKNOWN_OUTCOME;
      }
      // Clear the submitting placeholder with the last known job state;
      // a stale job is never implied to be this write's outcome.
      renderStorageJob(storageActiveJob);
    }
  } finally {
    storageMutationBusy = false;
    setStorageButtonsDisabled(storageButtonsLocked());
    if ((accepted || unknownOutcome) && storagePanelOpen()) {
      void refreshStorage();
    }
  }
}

storagePanel?.addEventListener("toggle", () => {
  if (storagePanel.open) {
    void openStoragePanel();
  } else {
    closeStoragePanel();
  }
});
storagePreview?.addEventListener("click", () => void storageAction("preview"));
storageRun?.addEventListener("click", () => void storageAction("run"));

document.addEventListener("visibilitychange", () => {
  if (document.hidden) {
    closeStoragePanel();
  } else {
    void openStoragePanel();
  }
});

setInterval(async () => {
  const current = await api("/api/v1/control", { method: "GET", headers: {} }).catch(() => null);
  if (!current) return;
  const isOurs = current.owner === "human" && current.ownerId === sessionId;
  if (isOurs && currentIdleControl().phase !== "expired") {
    const renewed = await api("/api/v1/control/human/heartbeat", {
      method: "POST",
      human: true,
      body: JSON.stringify({ sessionId }),
    }).catch(() => current);
    renderLease(renewed);
  } else {
    renderLease(current);
  }
}, 5000);

// A visible page counts as use for the idle auto-stop.
setInterval(() => {
  if (document.visibilityState !== "visible" || !humanToken) return;
  void api("/api/v1/health", { method: "GET", human: true, headers: {} }).catch(() => {});
}, 60000);

if (isEmbedded) void open();
else void signInWithTicket({ api, location, history, signIn }).finally(open);
connectActivityStream();
refreshLease();
refreshDesktopHealth();
updatePageTitle("none");
if (!isEmbedView) toggleSidebar(localStorage.getItem("virdes.sidebar") !== "closed", { focus: false });
