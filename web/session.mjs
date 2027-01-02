// With no password set, nginx answers /api/v1/session with the token the page
// signs in with, but only to a person at this computer. The answer says what
// the page should do next.

const TIMEOUT_MS = 8000;

/**
 * Asks whether this page may sign itself in. "open" carries the token,
 * "password" means the desktop asks for one, "refused" means this address may
 * not sign in at all, and "retry" means there was no answer worth acting on.
 */
export async function openSession({ api }) {
  let body;
  try {
    body = await api("/api/v1/session", { signal: AbortSignal.timeout(TIMEOUT_MS) });
  } catch (error) {
    if (error?.httpStatus === 404) return { state: "password" };
    if (error?.httpStatus === 403) return { state: "refused" };
    return { state: "retry" };
  }
  const token = body?.humanToken;
  return typeof token === "string" && token ? { state: "open", token } : { state: "retry" };
}
