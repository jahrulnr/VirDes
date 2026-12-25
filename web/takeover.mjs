// How a person takes control: with the button, with a click on the screen, or not at all.

import { setupChoice } from "./choice.mjs";

// A second click of a double click would otherwise reach the desktop.
export const SETTLE_MS = 500;

export const TAKEOVER_HINTS = {
  button: "Take control with the button on the screen or the T key.",
  click: "A click anywhere on the screen takes control. That click does not reach the desktop.",
  locked: "Nobody can take control. The agent works undisturbed.",
};

/** Whether a click on the screen takes control now. */
export function clickTakesControl(mode, owner) {
  return mode === "click" && (owner === "none" || owner === "agent");
}

/** `takeControl` claims the desktop; `getOwner` tells who has it. */
export function setupTakeover({ getOwner, takeControl, ...options }) {
  const { body } = document;
  const unlock = document.querySelector("#unlock-control");
  const choice = setupChoice({
    ...options,
    field: "takeover",
    path: "/api/v1/takeover",
    group: document.querySelector("#takeover-switch"),
    hint: document.querySelector("#takeover-hint"),
    hints: TAKEOVER_HINTS,
    onShow(mode) {
      body.dataset.takeover = mode;
      unlock.hidden = mode !== "locked";
      options.onShow(mode);
    },
  });

  // The shield lies above the desktop, so a press and release on it stay here. It
  // remains for a moment after the click.
  document.querySelector(".observer-shield").addEventListener("click", async () => {
    if (!clickTakesControl(body.dataset.takeover, getOwner())) return;
    body.dataset.settling = "true";
    setTimeout(() => { delete body.dataset.settling; }, SETTLE_MS);
    await takeControl().catch(() => {}); // it has already said what went wrong
  });

  unlock.addEventListener("click", async () => {
    unlock.disabled = true;
    const unlocked = await choice.choose("button");
    unlock.disabled = false;
    if (unlocked) document.querySelector("#take-control").focus();
  });

  return choice;
}
