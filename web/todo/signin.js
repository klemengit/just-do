// Sign-in from the public address: the server answers POST /api/login with 202 (an admin must approve
// this device first). The page then asks POST /api/login/pending every few seconds until it is decided.
// Same file in todo/ and calendar/ (each app caches its own copy); keep both identical.

export const POLL_MS = 3000;

const sleep = (ms, signal) => new Promise((resolve) => {
  const t = setTimeout(resolve, ms);
  signal.addEventListener('abort', () => { clearTimeout(t); resolve(); }, { once: true });
});

/**
 * Poll until the sign-in is decided.
 * @param {(path: string) => string} apiUrl
 * @param {{pending_id: string, secret: string, expires_at: number, code?: string}} started  body of the 202 answer
 * @param {AbortSignal} signal
 * @returns {Promise<{status: string, token?: string, user?: object}>} status: approved, rejected, expired or cancelled
 */
export async function waitForApproval(apiUrl, started, signal, pollMs = POLL_MS) {
  while (!signal.aborted) {
    await sleep(pollMs, signal);
    if (signal.aborted) break;
    try {
      const r = await fetch(apiUrl('api/login/pending'), { method: 'POST', signal,
        headers: { 'content-type': 'application/json' },
        body: JSON.stringify({ pending_id: started.pending_id, secret: started.secret }) });
      if (r.ok) {
        const data = await r.json();
        if (data.status !== 'pending') return data;
      }
      // 429 and server errors: wait and ask again
    } catch { /* offline or aborted: the loop decides */ }
    if (started.expires_at && Date.now() > started.expires_at + 30000) return { status: 'expired' };
  }
  return { status: 'cancelled' };
}

/** The message for a sign-in that was not approved. */
export const declined = (status) => (status === 'rejected'
  ? 'The admin did not approve this device.'
  : 'The request expired. Log in again to send a new one.');

/**
 * Show the waiting panel in place of the login form and resolve with the final result.
 * @param {{form: HTMLElement, panel: HTMLElement, cancel: HTMLElement, code?: HTMLElement}} ui
 */
export async function awaitApproval(apiUrl, started, ui) {
  const ctl = new AbortController();
  const stop = () => ctl.abort();
  ui.cancel.addEventListener('click', stop);
  ui.form.hidden = true;
  ui.panel.hidden = false;
  if (ui.code) ui.code.textContent = started.code ? `Code: ${started.code.slice(0, 3)} ${started.code.slice(3)}` : '';
  try {
    return await waitForApproval(apiUrl, started, ctl.signal);
  } finally {
    ui.cancel.removeEventListener('click', stop);
    ui.panel.hidden = true;
    ui.form.hidden = false;
  }
}
