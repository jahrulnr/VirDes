// "Recordings and screenshots" in the sidebar: list, preview, download.

const LIST_TIMEOUT_MS = 8000;
const LINK_TIMEOUT_MS = 5000;

export function formatSize(bytes) {
  if (!Number.isFinite(bytes) || bytes < 0) return "unknown size";
  if (bytes < 1024 * 1024) return `${Math.max(1, Math.round(bytes / 1024))} KB`;
  const megabytes = bytes / (1024 * 1024);
  return megabytes < 1024
    ? `${megabytes.toFixed(megabytes < 10 ? 1 : 0)} MB`
    : `${(megabytes / 1024).toFixed(1)} GB`;
}

/** The one line above the list. */
export function evidenceStatus(listing) {
  const files = Array.isArray(listing?.files) ? listing.files : [];
  const lines = [];
  if (listing?.render?.status === "rendering") lines.push("The last recording is still being rendered.");
  if (listing?.render?.status === "failed") {
    lines.push("The last recording could not be rendered. Its raw capture is kept.");
  }
  if (!files.length) lines.push("Nothing saved yet.");
  else if (listing.total > files.length) lines.push(`Newest ${files.length} of ${listing.total} files.`);
  return lines.join(" ");
}

export function setupEvidence({ panel, api, isSignedIn, announce }) {
  const status = panel.querySelector("#evidence-status");
  const list = panel.querySelector("#evidence-list");
  const retry = panel.querySelector("#evidence-retry");
  const dialog = document.querySelector("#evidence-dialog");
  const title = dialog.querySelector("#evidence-title");
  const stage = dialog.querySelector("#evidence-stage");
  const note = dialog.querySelector("#evidence-note");
  let request = null;
  let opening = 0;

  async function link(name) {
    const { url } = await api("/api/v1/evidence/link", {
      method: "POST",
      human: true,
      body: JSON.stringify({ name }),
      signal: AbortSignal.timeout(LINK_TIMEOUT_MS),
    });
    return url;
  }

  async function download(name) {
    const anchor = document.createElement("a");
    anchor.href = await link(name);
    anchor.download = name;
    anchor.click();
  }

  async function preview(file) {
    const turn = ++opening;
    title.textContent = file.name;
    note.textContent = "Loading…";
    stage.replaceChildren();
    dialog.showModal();
    try {
      const url = await link(file.name);
      if (turn !== opening || !dialog.open) return;
      const video = file.type.startsWith("video/");
      const media = document.createElement(video ? "video" : "img");
      if (video) {
        media.controls = true;
        media.preload = "metadata";
      } else {
        media.alt = file.name;
      }
      const ready = () => { note.textContent = ""; };
      media.addEventListener(video ? "loadedmetadata" : "load", ready);
      media.addEventListener("error", () => {
        note.textContent = "This file cannot be shown here. Download it instead.";
      });
      media.src = url;
      stage.append(media);
    } catch (error) {
      if (turn === opening) note.textContent = message(error, "The file could not be opened");
    }
  }

  function message(error, lead) {
    const reason = error?.name === "TimeoutError" || error?.name === "AbortError"
      ? "the desktop did not answer in time"
      : error?.message || "unknown error";
    return `${lead}: ${reason}.`;
  }

  function button(label, name, run) {
    const element = document.createElement("button");
    element.type = "button";
    element.className = "evidence-action";
    element.textContent = label;
    element.setAttribute("aria-label", `${label} ${name}`);
    element.addEventListener("click", async () => {
      element.disabled = true;
      try {
        await run();
      } catch (error) {
        status.textContent = message(error, `${label} failed`);
        announce(status.textContent);
      } finally {
        element.disabled = false;
      }
    });
    return element;
  }

  function row(file) {
    const item = document.createElement("li");
    const text = document.createElement("div");
    const name = document.createElement("strong");
    name.textContent = file.name;
    name.title = file.name;
    const detail = document.createElement("span");
    detail.textContent = `${formatSize(file.sizeBytes)} · ${new Date(file.createdAt).toLocaleString([], {
      month: "short", day: "numeric", hour: "2-digit", minute: "2-digit",
    })}`;
    text.append(name, detail);
    item.append(
      text,
      button("Preview", file.name, () => preview(file)),
      button("Download", file.name, () => download(file.name)),
    );
    return item;
  }

  async function refresh() {
    if (!panel.open || document.hidden) return;
    if (!isSignedIn()) {
      status.textContent = "Sign in to the desktop to see saved files.";
      return;
    }
    request?.abort();
    const controller = new AbortController();
    request = controller;
    const timer = setTimeout(() => controller.abort(), LIST_TIMEOUT_MS);
    if (!list.childElementCount) status.textContent = "Loading…";
    retry.hidden = true;
    try {
      const listing = await api("/api/v1/evidence", {
        method: "GET",
        human: true,
        signal: controller.signal,
      });
      if (request !== controller) return;
      status.textContent = evidenceStatus(listing);
      list.replaceChildren(...listing.files.map(row));
    } catch (error) {
      if (request !== controller) return;
      // An older list stays visible; its links are made on demand.
      status.textContent = message(error, "Saved files could not be loaded");
      retry.hidden = false;
    } finally {
      clearTimeout(timer);
      if (request === controller) request = null;
    }
  }

  panel.addEventListener("toggle", refresh);
  retry.addEventListener("click", refresh);
  document.addEventListener("visibilitychange", refresh);
  dialog.addEventListener("close", () => {
    opening += 1;
    // Removing the element alone may keep the download running.
    const video = stage.querySelector("video");
    if (video) {
      video.pause();
      video.removeAttribute("src");
      video.load();
    }
    stage.replaceChildren();
  });

  return {
    onEvent(event) {
      if (/^(recording|screenshot)\./.test(event?.kind || "")) void refresh();
    },
  };
}
