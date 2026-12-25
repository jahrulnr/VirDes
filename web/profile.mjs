// The dev and demo profiles.

import { setupChoice } from "./choice.mjs";

export const PROFILE_HINTS = {
  dev: "The agent works fast and the view does not zoom. Recordings still use the demo speed.",
  demo: "The agent works at a speed you can follow, and the view zooms in on its pointer.",
};

export const setupProfile = (options) => setupChoice({
  ...options,
  field: "profile",
  path: "/api/v1/profile",
  group: document.querySelector("#profile-switch"),
  hint: document.querySelector("#profile-hint"),
  hints: PROFILE_HINTS,
});
