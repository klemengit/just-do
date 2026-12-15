// Quick-add parsing, exactly as in docs/API.md ("Quick-add text parsing").

/** Known spelling of `raw` (case-insensitive), else `raw` with a capital first letter. */
export function matchStore(raw, known) {
  const low = raw.toLowerCase();
  for (const k of known) if (k.toLowerCase() === low) return k;
  return raw.charAt(0).toUpperCase() + raw.slice(1);
}

/** An item's `store` text holds several stores joined with ", ": "Lidl, Hofer" -> ["Lidl", "Hofer"]. */
export function splitStores(s) {
  const out = [];
  const seen = new Set();
  for (const part of String(s || '').split(',')) {
    const n = part.trim();
    if (n && !seen.has(n.toLowerCase())) { seen.add(n.toLowerCase()); out.push(n); }
  }
  return out;
}

/** Inverse of splitStores; null when there is no store. */
export function joinStores(arr) {
  const j = splitStores((arr || []).join(',')).join(', ');
  return j || null;
}

/** Same rules as the server: lowercase, no leading '#', no empties or duplicates, 30 characters at most. */
export function normalizeTags(list) {
  const out = [];
  for (const t of list || []) {
    const n = String(t).trim().replace(/^#+/, '').trim().toLowerCase().slice(0, 30);
    if (n && !out.includes(n)) out.push(n);
  }
  return out;
}

/** Take `#word` tokens (letters, digits, - and _) out of the text: "a #b c" -> {text: "a c", tags: ["b"]}. */
export function extractTags(input) {
  const found = [];
  const text = input.replace(/(^|\s)#([\p{L}\p{N}_-]+)(?=\s|$)/gu, (_, sp, t) => { found.push(t); return sp; })
    .replace(/\s{2,}/g, ' ').trim();
  return { text, tags: normalizeTags(found) };
}

/**
 * Parse `milk 2l #meal @hofer @lidl` -> {text: "milk 2l", store: "Hofer, Lidl", stores: ["Hofer", "Lidl"], tags: ["meal"]};
 * null when the text is empty. Tags may stand anywhere; the stores are the last `@word` tokens after them.
 */
export function parseQuickAdd(input, known) {
  const { text: s, tags } = extractTags(input);
  if (!s) return null;
  const toks = s.split(/\s+/);
  let n = toks.length;
  while (n > 0 && toks[n - 1].length > 1 && toks[n - 1].startsWith('@')) n--;
  if (n === toks.length) return { text: s, store: null, stores: [], tags };
  const text = toks.slice(0, n).join(' ');
  if (!text) return null;
  const stores = splitStores(toks.slice(n).map((t) => matchStore(t.slice(1).replace(/,/g, ''), known)).join(','));
  return { text, store: joinStores(stores), stores, tags };
}

// ---------- links in task text ----------
const LINK_RE = /\[((?:\\.|[^\]\\])*)\]\((https?:\/\/[^)\s]+)\)|(https?:\/\/[^\s<>[\]]+)/gi;

/** Short label for a bare URL: host without "www." plus path, cut with an ellipsis. */
export function shortUrl(url, max = 28) {
  let s = url.replace(/^https?:\/\/(www\.)?/i, '').replace(/\/$/, '');
  if (s.length > max) s = `${s.slice(0, max - 1)}…`;
  return s;
}

/**
 * Split text into parts: `{ text }` for plain text, `{ text, href }` for links. `[name](url)` shows
 * `name` (with `\[`, `\]`, `\\` unescaped); a bare http(s) URL shows shortUrl(). Only http(s) hrefs.
 */
export function splitLinks(text) {
  const parts = [];
  let last = 0;
  const plain = (s) => { if (s) parts.push({ text: s }); };
  for (const m of text.matchAll(LINK_RE)) {
    plain(text.slice(last, m.index));
    last = m.index + m[0].length;
    if (m[2]) {
      parts.push({ text: m[1].replace(/\\(.)/g, '$1') || shortUrl(m[2]), href: m[2] });
    } else {
      let url = m[3], tail = '';
      while (/[.,;:!?'")]$/.test(url) && !(url.endsWith(')') && (url.match(/\(/g) || []).length >= (url.match(/\)/g) || []).length)) {
        tail = url.slice(-1) + tail;
        url = url.slice(0, -1);
      }
      parts.push({ text: shortUrl(url), href: url });
      last -= tail.length;
    }
  }
  plain(text.slice(last));
  return parts;
}
