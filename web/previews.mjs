// Web apps that run in the desktop, opened in the browser of this computer.

const REFRESH_MS = 4000;
const TIMEOUT_MS = 8000;

/** *.localhost is always the computer of the browser, so a preview needs VirDes to be there too. */
export const isThisComputer = (hostname) => /^(?:.+\.)?localhost$|^127\.|^\[::1\]$/.test(hostname);

export const previewAddress = (host, { protocol, port }) => (
  `${protocol}//${host}${port ? `:${port}` : ""}`);

export function setupPreviews({ panel, api, isSignedIn, announce, page = window.location }) {
  const status = document.querySelector("#preview-status");
  const list = document.querySelector("#preview-list");
  let shown = "";
  let loading = false;

  const reason = (error) => (error?.name === "TimeoutError"
    ? "the desktop did not answer in time"
    : error?.message || "unknown error");

  function say(text) {
    status.textContent = text;
    announce(text);
  }

  async function open(port) {
    try {
      const { host, path } = await api("/api/v1/previews/open", {
        method: "POST",
        human: true,
        body: JSON.stringify({ port }),
        signal: AbortSignal.timeout(TIMEOUT_MS),
      });
      const link = document.createElement("a");
      link.href = previewAddress(host, page) + path;
      link.target = "_blank";
      link.rel = "noopener noreferrer";
      link.click();
      say(`Opened ${previewAddress(host, page)} in a new tab.`);
    } catch (error) {
      say(`Port ${port} could not be opened: ${reason(error)}.`);
    }
  }

  function row({ port, program }) {
    const item = document.createElement("li");
    const text = document.createElement("div");
    const name = document.createElement("strong");
    const detail = document.createElement("span");
    const button = document.createElement("button");
    name.textContent = `Port ${port}`;
    detail.textContent = program;
    text.append(name, detail);
    button.type = "button";
    button.className = "evidence-action";
    button.textContent = "Open";
    button.setAttribute("aria-label", `Open port ${port}${program ? `, ${program}` : ""}`);
    button.addEventListener("click", () => open(port));
    item.append(text, button);
    return item;
  }

  async function refresh() {
    if (!panel.open || document.hidden || loading) return;
    if (!isThisComputer(page.hostname)) {
      status.textContent = "This works only when you open VirDes at localhost or 127.0.0.1.";
      return;
    }
    if (!isSignedIn()) {
      status.textContent = "Sign in to the desktop to see its web apps.";
      return;
    }
    loading = true;
    try {
      const { ports } = await api("/api/v1/previews", {
        human: true, signal: AbortSignal.timeout(TIMEOUT_MS),
      });
      const found = JSON.stringify(ports);
      if (found === shown) return; // keep the focus and the last message
      shown = found;
      list.replaceChildren(...ports.map(row));
      status.textContent = ports.length ? ""
        : "No web app is running. One that listens on a port in the desktop shows up here.";
    } catch (error) {
      shown = "";
      list.replaceChildren();
      status.textContent = `The web apps could not be loaded: ${reason(error)}.`;
    } finally {
      loading = false;
    }
  }

  panel.addEventListener("toggle", refresh);
  document.addEventListener("visibilitychange", refresh);
  setInterval(refresh, REFRESH_MS);
}
