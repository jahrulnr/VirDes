// /embed inside the page of another application: signs in with a ticket from
// that page, tells it what goes on, and takes a few commands. See docs/API.md.

export const PROTOCOL = 1;
const TIMEOUT_MS = 8000;
const RETRY_MS = 2000;
const NOTE_LIMIT = 500;
const COMMANDS = ["ticket", "take_control", "release_control", "focus"];

/** The message of the host, or null when it is not for this page. */
export function hostMessage(event, { parent, origins }) {
  if (event.source !== parent || !origins.includes(event.origin)) return null;
  const { data } = event;
  if (typeof data !== "object" || data === null) return null;
  return data.virdes === PROTOCOL && COMMANDS.includes(data.type) ? data : null;
}

/** The control lease in the words of the message contract. */
export function controlName(owner) {
  return { "human-self": "self", human: "other", agent: "agent" }[owner] || "none";
}

/**
 * `getState` returns what the host may know, `signIn` takes the capability that
 * a ticket is worth, `commands` runs take_control, release_control, and focus.
 */
export function setupEmbed({ api, getState, signIn, setStatus, commands }) {
  const parent = window.parent;
  let origins = [];
  let host = ""; // the listed origin that has spoken to us
  let wanted = ""; // why a ticket is needed, or empty
  let redeeming = false;
  let published = "";

  // The browser drops a message whose target origin is not that of the parent,
  // so a page that is not on the list learns nothing.
  function send(message) {
    for (const origin of host ? [host] : origins) {
      parent.postMessage({ virdes: PROTOCOL, ...message }, origin);
    }
  }

  function askForTicket(reason) {
    wanted = reason;
    setStatus(
      reason === "start" ? "Signing in" : "Sign-in expired",
      "Waiting for the application around this page",
    );
    send({ type: "ready", reason });
    publish();
  }

  async function redeem(ticket) {
    if (redeeming || !wanted) return;
    redeeming = true;
    try {
      const { humanToken } = await api("/api/v1/embed/session", {
        method: "POST", body: JSON.stringify({ ticket }), signal: AbortSignal.timeout(TIMEOUT_MS),
      });
      wanted = "";
      signIn(humanToken);
      publish();
    } catch (error) {
      const refused = error.httpStatus === 403;
      send({
        type: "error", command: "ticket",
        message: refused ? "The ticket was used before or has expired" : "The desktop did not answer",
      });
      // Not at once: a host that always answers with a bad ticket must not spin.
      setTimeout(() => { if (wanted) askForTicket(refused ? "refused" : wanted); }, RETRY_MS);
    } finally {
      redeeming = false;
    }
  }

  async function run({ type, note }) {
    try {
      if (type !== "focus" && wanted) throw new Error("Not signed in yet");
      await commands[type](typeof note === "string" ? note.slice(0, NOTE_LIMIT) : "");
    } catch (error) {
      send({ type: "error", command: type, message: error.message });
    }
  }

  function publish() {
    const state = { ...getState(), signedIn: !wanted };
    const text = JSON.stringify(state);
    if (text === published || !origins.length) return;
    published = text;
    send({ type: "state", ...state });
  }

  window.addEventListener("message", (event) => {
    const message = hostMessage(event, { parent, origins });
    if (!message) return;
    host = event.origin;
    if (message.type === "ticket") void redeem(message.ticket);
    else void run(message);
  });

  async function start() {
    try {
      const config = await api("/api/v1/embed", {
        method: "GET", signal: AbortSignal.timeout(TIMEOUT_MS),
      });
      origins = [location.origin, ...config.origins];
      if (wanted) askForTicket(wanted);
      publish();
    } catch {
      setTimeout(start, RETRY_MS);
    }
  }
  void start();

  return { askForTicket, publish };
}
