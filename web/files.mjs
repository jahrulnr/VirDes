// Files between this computer and the desktop: drop or pick to send, and a list to
// download from.

import { formatSize } from "./evidence.mjs";

const LIST_TIMEOUT_MS = 8000;

export const carriesFiles = (event) => [...(event.dataTransfer?.types ?? [])].includes("Files");

/** What went wrong, in words for a person. */
export function uploadProblem({ status = 0, message = "" }) {
  if (!status) return "The connection was lost. Nothing was saved.";
  if (status === 413) return message ? `Too large: ${message}.` : "Too large.";
  if (status === 507) return "The desktop does not have enough free disk space.";
  if (status === 403) return "Sign in to the desktop first.";
  if (status === 503) return "The desktop does not answer. Nothing was saved.";
  return message ? `Not saved: ${message}.` : "Not saved.";
}

/** Splits a drop into files and folders; a browser gives a folder as an unreadable file. */
export function readDrop(transfer) {
  const files = [...(transfer.files ?? [])];
  const folders = [...(transfer.items ?? [])]
    .map((item) => item.webkitGetAsEntry?.())
    .filter((entry) => entry?.isDirectory)
    .map((entry) => entry.name);
  return { files: files.filter((file) => !folders.includes(file.name)), folders };
}

// fetch cannot report upload progress, so this uses XMLHttpRequest.
export function sendFile(file, { token, onProgress, request = new XMLHttpRequest() }) {
  const done = new Promise((resolve, reject) => {
    const fail = (status = 0, message = "") => reject(Object.assign(new Error(message), { status }));
    request.open("POST", "/api/v1/files/upload");
    request.setRequestHeader("X-Human-Control-Token", token);
    request.setRequestHeader("X-File-Name", encodeURIComponent(file.name));
    request.upload.onprogress = (event) => onProgress(event.loaded, file.size);
    request.onload = () => {
      let body;
      try { body = JSON.parse(request.responseText); } catch { /* A proxy answered. */ }
      if (request.status === 201 && body) resolve(body);
      else fail(request.status, body?.error?.message);
    };
    request.onerror = () => fail();
    request.onabort = () => reject(Object.assign(new Error("canceled"), { canceled: true }));
    request.send(file);
  });
  return { done, cancel: () => request.abort() };
}

export function setupFiles({ panel, api, token, announce }) {
  const drop = document.querySelector("#file-drop");
  const card = document.querySelector("#file-transfers");
  const transfers = document.querySelector("#file-transfer-list");
  const picker = document.querySelector("#file-picker");
  const pick = document.querySelector("#file-pick");
  const where = document.querySelector("#file-folder");
  const status = document.querySelector("#file-status");
  const list = document.querySelector("#file-list");
  let folder = "Downloads";
  let limit = Infinity;
  let request = null;
  const queue = [];
  let sending = false;

  function button(label, name, run) {
    const element = document.createElement("button");
    element.type = "button";
    element.className = "evidence-action";
    element.textContent = label;
    element.setAttribute("aria-label", `${label} ${name}`);
    element.addEventListener("click", run);
    return element;
  }

  function addTransfer(name) {
    const item = document.createElement("li");
    const title = document.createElement("strong");
    const state = document.createElement("span");
    const progress = document.createElement("progress");
    title.textContent = name;
    title.title = name;
    state.textContent = "Waiting";
    progress.max = 1;
    progress.value = 0;
    progress.setAttribute("aria-label", `Sending ${name}`);
    const cancel = button("Cancel", name, () => transfer.cancel());
    item.append(title, state, progress, cancel);
    transfers.prepend(item);
    card.hidden = false;
    const transfer = {
      canceled: false,
      cancel() { transfer.canceled = true; transfer.finish("Canceled. Nothing was saved."); },
      progress(sent, size) {
        progress.value = size ? sent / size : 1;
        state.textContent = sent < size ? `${formatSize(sent)} of ${formatSize(size)}` : "Saving";
      },
      finish(text, problem = false) {
        state.textContent = text;
        item.dataset.problem = String(problem);
        progress.remove();
        const close = button("Close", name, () => {
          item.remove();
          card.hidden = !transfers.childElementCount;
        });
        const focused = document.activeElement === cancel;
        cancel.replaceWith(close);
        if (focused) close.focus();
        announce(`${name}: ${text}`);
      },
    };
    return transfer;
  }

  async function next() {
    if (sending) return;
    sending = true;
    while (queue.length) {
      const { file, transfer } = queue.shift();
      if (transfer.canceled) continue;
      const upload = sendFile(file, { token: token(), onProgress: transfer.progress });
      transfer.cancel = upload.cancel;
      try {
        const saved = await upload.done;
        transfer.finish(`Saved in the desktop as ${saved.path}`);
        void refresh();
      } catch (error) {
        if (error.canceled) transfer.finish("Canceled. Nothing was saved.");
        else transfer.finish(uploadProblem(error), true);
      }
    }
    sending = false;
  }

  function send(files) {
    for (const done of transfers.querySelectorAll('li[data-problem="false"]')) done.remove();
    for (const file of files) {
      const transfer = addTransfer(file.name);
      if (!token()) transfer.finish(uploadProblem({ status: 403 }), true);
      else if (file.size > limit) transfer.finish(uploadProblem({
        status: 413, message: `the limit is ${formatSize(limit)}`,
      }), true);
      else queue.push({ file, transfer });
    }
    void next();
  }

  // The whole page takes a drop: outside a target the browser would open the file
  // and leave the desktop. noVNC does not see these events.
  let inside = 0;
  const show = (visible) => { drop.hidden = !visible; };
  window.addEventListener("dragenter", (event) => {
    if (!carriesFiles(event)) return;
    event.preventDefault();
    inside += 1;
    show(true);
  }, { capture: true });
  window.addEventListener("dragover", (event) => {
    if (!carriesFiles(event)) return;
    event.preventDefault();
    event.dataTransfer.dropEffect = "copy";
  }, { capture: true });
  window.addEventListener("dragleave", (event) => {
    if (!carriesFiles(event)) return;
    inside = Math.max(0, inside - 1);
    if (!inside) show(false);
  }, { capture: true });
  window.addEventListener("drop", (event) => {
    inside = 0;
    show(false);
    if (!carriesFiles(event)) return;
    event.preventDefault();
    const { files, folders } = readDrop(event.dataTransfer);
    for (const name of folders) {
      addTransfer(name).finish("A folder cannot be sent. Put it in a zip file first.", true);
    }
    send(files);
  }, { capture: true });

  pick.addEventListener("click", () => picker.click());
  picker.addEventListener("change", () => {
    send([...picker.files]);
    picker.value = ""; // so that the same file can be picked again
  });

  async function download(entry) {
    try {
      const { url } = await api("/api/v1/files/link", {
        method: "POST",
        human: true,
        body: JSON.stringify({ path: entry.path }),
        signal: AbortSignal.timeout(LIST_TIMEOUT_MS),
      });
      const anchor = document.createElement("a");
      anchor.href = url;
      anchor.download = entry.name;
      anchor.click();
    } catch (error) {
      status.textContent = `${entry.name} could not be downloaded: ${reason(error)}.`;
      announce(status.textContent);
    }
  }

  const reason = (error) => (["TimeoutError", "AbortError"].includes(error?.name)
    ? "the desktop did not answer in time"
    : error?.message || "unknown error");

  function row(entry) {
    const item = document.createElement("li");
    const text = document.createElement("div");
    const name = document.createElement("strong");
    name.textContent = entry.type === "folder" ? `${entry.name}/` : entry.name;
    name.title = entry.name;
    text.append(name);
    if (entry.type === "file") {
      const detail = document.createElement("span");
      detail.textContent = formatSize(entry.sizeBytes);
      text.append(detail);
    }
    item.append(text, entry.type === "folder"
      ? button("Open", entry.name, () => open(entry.path))
      : button("Download", entry.name, () => download(entry)));
    return item;
  }

  function open(path) {
    folder = path;
    list.replaceChildren();
    where.focus();
    return refresh();
  }

  async function refresh() {
    if (!panel.open || document.hidden) return;
    if (!token()) {
      status.textContent = "Sign in to the desktop to see its files.";
      return;
    }
    request?.abort();
    const controller = new AbortController();
    request = controller;
    const timer = setTimeout(() => controller.abort(), LIST_TIMEOUT_MS);
    where.textContent = folder || "Desktop files";
    if (!list.childElementCount) status.textContent = "Loading…";
    try {
      const listing = await api("/api/v1/files/list", {
        method: "POST",
        human: true,
        body: JSON.stringify({ folder }),
        signal: controller.signal,
      });
      if (request !== controller) return;
      limit = listing.maxUploadBytes ?? limit;
      const rows = listing.entries.map(row);
      if (folder) {
        const parent = folder.split("/").slice(0, -1).join("/");
        const up = document.createElement("li");
        const name = document.createElement("strong");
        name.textContent = "../";
        up.append(name, button("Up", `to ${parent || "all folders"}`, () => open(parent)));
        rows.unshift(up);
      }
      list.replaceChildren(...rows);
      status.textContent = listing.truncated ? `Only the first ${listing.entries.length} are shown.`
        : listing.entries.length ? "" : "This folder is empty.";
    } catch (error) {
      if (request !== controller) return;
      status.textContent = `The files could not be loaded: ${reason(error)}.`;
    } finally {
      clearTimeout(timer);
      if (request === controller) request = null;
    }
  }

  panel.addEventListener("toggle", refresh);
  document.addEventListener("visibilitychange", refresh);
}
