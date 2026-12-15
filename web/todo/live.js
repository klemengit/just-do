// Live updates: holds GET /api/events open and calls onChange when the server says something changed.
// Uses fetch + a stream (not EventSource) so the Authorization header can be sent.
import { apiUrl } from './sync.js';

const DEBOUNCE_MS = 300;
const BACKOFF_MIN = 1000;
const BACKOFF_MAX = 30000;

/** @param {{token: () => string|null, onChange: () => void}} opts */
export function createLive({ token, onChange }) {
  let wanted = false;     // start() called and not stop()ed
  let ctrl = null;        // AbortController of the open stream
  let timer = null;       // debounce timer
  let retry = null;       // reconnect timer
  let delay = BACKOFF_MIN;

  const visible = () => document.visibilityState === 'visible';

  function fire() {
    clearTimeout(timer);
    timer = setTimeout(() => { timer = null; onChange(); }, DEBOUNCE_MS);
  }

  function disconnect() {
    clearTimeout(retry);
    retry = null;
    if (ctrl) { ctrl.abort(); ctrl = null; }
  }

  function later() {
    clearTimeout(retry);
    retry = setTimeout(connect, delay);
    delay = Math.min(BACKOFF_MAX, delay * 2);
  }

  async function connect() {
    if (!wanted || !visible() || ctrl) return;
    const t = token();
    if (!t) return;
    const mine = (ctrl = new AbortController());
    try {
      const res = await fetch(apiUrl('api/events'), {
        headers: { authorization: `Bearer ${t}`, accept: 'text/event-stream' },
        cache: 'no-store',
        signal: mine.signal,
      });
      if (res.status === 401) {
        wanted = false;   // the normal sync path shows the login
        fire();
        return;
      }
      if (!res.ok || !res.body) throw new Error(`events ${res.status}`);
      delay = BACKOFF_MIN;
      const reader = res.body.pipeThrough(new TextDecoderStream()).getReader();
      let buf = '';
      for (;;) {
        const { value, done } = await reader.read();
        if (done) break;
        buf += value;
        let i;
        while ((i = buf.indexOf('\n\n')) >= 0) {
          const block = buf.slice(0, i);
          buf = buf.slice(i + 2);
          if (/^event: changed$/m.test(block)) fire();
        }
      }
    } catch { /* aborted or network error: handled below */ }
    if (ctrl === mine) {
      ctrl = null;
      if (wanted && visible()) later();
    }
  }

  document.addEventListener('visibilitychange', () => {
    if (!wanted) return;
    if (visible()) { delay = BACKOFF_MIN; connect(); } else disconnect();
  });

  return {
    start() { if (wanted) return; wanted = true; delay = BACKOFF_MIN; connect(); },
    stop() { wanted = false; clearTimeout(timer); timer = null; disconnect(); },
  };
}
