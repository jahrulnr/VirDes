// A row of options in the sidebar. The server owns what they do; this shows the
// active one and lets the signed-in person switch.

const TIMEOUT_MS = 8000;

/**
 * `field` is the name in the request, the answer, and the event `<field>.changed`.
 * `hints` has a line of text for every option. `onShow` runs with the active one.
 */
export function setupChoice({ field, path, group, hint, hints, api, isSignedIn, announce, onShow = () => {} }) {
  const inputs = [...group.querySelectorAll("input")];
  let active = "";
  let busy = false;

  function show(name) {
    if (!hints[name]) return;
    active = name;
    if (busy) return;
    for (const input of inputs) input.checked = input.value === name;
    hint.textContent = hints[name];
    onShow(name);
  }

  async function choose(name) {
    if (busy || name === active) return;
    busy = true;
    group.disabled = true;
    let chosen = active;
    let problem = "";
    try {
      if (!isSignedIn()) throw new Error("Sign in to switch");
      const state = await api(path, {
        method: "POST", human: true, body: JSON.stringify({ [field]: name }),
        signal: AbortSignal.timeout(TIMEOUT_MS),
      });
      chosen = state[field];
    } catch (error) {
      problem = error.name === "TimeoutError" ? "The desktop did not answer." : `${error.message}.`;
    }
    busy = false;
    group.disabled = false;
    show(chosen);
    if (problem) hint.textContent = `Could not switch. ${problem}`;
    announce(problem ? hint.textContent : `Switched to ${chosen}. ${hints[chosen]}`);
    return !problem;
  }

  for (const input of inputs) input.addEventListener("change", () => choose(input.value));

  return {
    show,
    choose,
    onEvent(event) {
      if (event.kind === `${field}.changed`) show(event.detail?.[field]);
    },
  };
}
