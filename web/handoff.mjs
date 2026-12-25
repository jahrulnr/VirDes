// The agent's request that a person takes over: the reason next to
// "Take control", and the note that goes back with "Release control".

const TIMEOUT_MS = 8000;

/** What the page shows for a request, given who has control. */
export function handoffView(request = {}, owner = "none") {
  const reason = typeof request.reason === "string" ? request.reason : "";
  const pending = request.status === "pending" && owner !== "human-self" && owner !== "human";
  const working = owner === "human-self" && (request.status === "taken" || request.status === "pending");
  return { pending: pending && Boolean(reason), working: working && Boolean(reason), reason };
}

export function setupHandoff({ api, isSignedIn, getOwner, announce, onChange }) {
  const card = document.querySelector("#handoff-card");
  const cardReason = document.querySelector("#handoff-reason");
  const decline = document.querySelector("#handoff-decline");
  const problem = document.querySelector("#handoff-problem");
  const task = document.querySelector("#handoff-task");
  const taskReason = document.querySelector("#handoff-task-reason");
  const note = document.querySelector("#handoff-note");
  let request = {};
  let announced = "";
  let expiry;
  let turn = 0;

  function render() {
    const view = handoffView(request, getOwner());
    card.hidden = !view.pending;
    task.hidden = !view.working;
    cardReason.textContent = view.pending ? view.reason : "";
    taskReason.textContent = view.working ? view.reason : "";
    if (view.pending && announced !== request.id) {
      announced = request.id;
      problem.textContent = "";
      announce(`The agent asks for your help: ${view.reason}`);
    }
    onChange(view);
  }

  async function refresh() {
    if (!isSignedIn()) return;
    const mine = ++turn;
    try {
      const state = await api("/api/v1/handoff", {
        method: "GET", human: true, signal: AbortSignal.timeout(TIMEOUT_MS),
      });
      if (mine !== turn) return;
      request = state;
      clearTimeout(expiry);
      if (state.status === "pending") expiry = setTimeout(refresh, state.expiresInMs + 500);
      render();
    } catch {
      // The next event or change of control tries again.
    }
  }

  decline.addEventListener("click", async () => {
    decline.disabled = true;
    problem.textContent = "";
    try {
      request = await api("/api/v1/handoff/decline", {
        method: "POST",
        human: true,
        body: JSON.stringify({ id: request.id }),
        signal: AbortSignal.timeout(TIMEOUT_MS),
      });
      turn += 1;
      render();
      announce("Request declined");
    } catch (error) {
      problem.textContent = error?.name === "TimeoutError"
        ? "The desktop did not answer. Try again."
        : `${error.message}.`;
      void refresh();
    } finally {
      decline.disabled = false;
    }
  });

  return {
    refresh,
    /** Call when the owner of the control lease changed. */
    onOwner() {
      render();
      void refresh();
    },
    /** The note to send with a release; empties the field. */
    takeNote() {
      const text = task.hidden ? "" : note.value.trim();
      note.value = "";
      return text;
    },
    restoreNote(text) {
      note.value = text;
    },
    onEvent(event) {
      if (event.kind.startsWith("handoff.")) void refresh();
    },
  };
}
