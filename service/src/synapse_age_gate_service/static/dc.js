// The Digital Credentials call. Open a session at the backend, hand its transports.dc offer to the
// wallet verbatim, forward the wallet's response back with the nonce from the page URL, return the
// verdict. A reply that is not OK rejects with a ServerError. A rejected wallet call (no wallet,
// user cancel, unsupported browser) propagates to the caller.
export class ServerError extends Error {}

export async function present() {
  const nonce = new URLSearchParams(location.search).get("nonce") ?? "";
  const session = await postJson("/start/session", {});
  const credential = await navigator.credentials.get(session.transports.dc);
  const query = new URLSearchParams({ session: session.session_id, nonce });
  return postJson(`/start/response?${query}`, credential.data);
}

async function postJson(url, body) {
  const reply = await fetch(url, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
  });
  if (!reply.ok) {
    throw new ServerError(`HTTP ${reply.status}`);
  }
  return reply.json();
}
