export const DEFAULT_IDLE_LIMIT_SECONDS = 300;
const MAX_WARNING_SECONDS = 60;

// Decides when a viewer that nobody is using must give control back. A limit of
// 0 keeps control until the viewer releases it.
export function idleControl(idleMs, limitSeconds) {
  if (!(limitSeconds > 0)) return { phase: "active", secondsLeft: Infinity };
  const secondsLeft = Math.max(0, Math.ceil(limitSeconds - idleMs / 1000));
  const warning = Math.min(MAX_WARNING_SECONDS, limitSeconds / 2);
  if (secondsLeft === 0) return { phase: "expired", secondsLeft };
  return { phase: secondsLeft <= warning ? "warning" : "active", secondsLeft };
}

// Browsers send pointermove without any movement when the page under a still
// pointer changes, which a live desktop does all the time.
export function createPointerFilter() {
  let last = "";
  return ({ clientX, clientY }) => {
    const position = `${clientX},${clientY}`;
    const moved = last !== "" && position !== last;
    last = position;
    return moved;
  };
}

export function formatLimit(seconds) {
  const [value, unit] = seconds % 60 === 0 ? [seconds / 60, "minute"] : [seconds, "second"];
  return `${value} ${unit}${value === 1 ? "" : "s"}`;
}

/** The line in the lease card: can the agent see the screen, and is it recorded? */
export function agentView(owner, recording = {}) {
  if (owner !== "human" && owner !== "human-self") {
    return { private: false, text: "The agent can see the screen" };
  }
  let text = "The agent cannot see the screen";
  if (recording.active) {
    text += recording.paused ? ". Recording is paused" : ". The recording goes on";
  }
  return { private: true, text };
}
