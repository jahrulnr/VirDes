// The launcher opens the page with a one-time ticket behind the #, so that nobody
// has to type a password. What is behind the # is not sent to a server or logged.

const TIMEOUT_MS = 10000;

/**
 * Signs in with the ticket of the address, if there is one. A ticket that was used
 * or has expired changes nothing: the page then asks for the password as usual.
 */
export async function signInWithTicket({ api, location, history, signIn }) {
  const ticket = new URLSearchParams(location.hash.slice(1)).get("ticket");
  if (!ticket) return false;
  // First, so that it does not stay in the address bar and the history.
  history.replaceState(null, "", location.pathname + location.search);
  try {
    const { humanToken } = await api("/api/v1/embed/session", {
      method: "POST", body: JSON.stringify({ ticket }), signal: AbortSignal.timeout(TIMEOUT_MS),
    });
    signIn(humanToken);
    return true;
  } catch {
    return false;
  }
}
