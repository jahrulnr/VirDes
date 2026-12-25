// Runs before the first paint, so that /embed never flashes the full page.
document.documentElement.dataset.view = location.pathname === "/embed" ? "embed" : "full";
