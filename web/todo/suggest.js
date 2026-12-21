// Suggestions for the word being typed in a task's text: pure matching, no DOM (used by app.js).

/** Lower case without accents: "Rateče" -> "ratece". */
export const fold = (s) => String(s ?? '').normalize('NFD').replace(/\p{M}/gu, '').toLowerCase();

/** Order of kinds when two names match equally well. */
export const KINDS = ['context', 'store', 'area', 'project', 'tag', 'list', 'state'];

/**
 * The unfinished word that ends at the caret, or null: the caret must sit at the end of a word (the next
 * character is the end or a space), nothing may be selected, and the word needs 2 letters at least
 * and no '#', '@', '/', '.', ':' (tags, stores, links and numbers with units are not names).
 * Returns { start, end, word }.
 */
export function wordAtCaret(text, start, end = start) {
  if (start !== end || start == null) return null;
  if (start < text.length && !/\s/.test(text[start])) return null;
  const at = text.slice(0, start).search(/\S+$/u);
  if (at < 0) return null;
  const word = text.slice(at, start);
  if (!/^[\p{L}\p{N}][\p{L}\p{N}_'-]+$/u.test(word) || (word.match(/\p{L}/gu) || []).length < 2) return null;
  return { start: at, end: start, word };
}

/** 0 = the name, 1 = starts with the query, 2 = a word of the name starts with it, null = no match. */
function rank(q, name) {
  const n = fold(name);
  if (n === q) return 0;
  if (n.startsWith(q)) return 1;
  return n.split(/[^\p{L}\p{N}]+/u).some((w) => w.startsWith(q)) ? 2 : null;
}

/**
 * The best `max` candidates for `query`. A candidate is { kind, name, ...anything }; `also` lists other names
 * it answers to ("later" for Someday). Better matches first, then the order of KINDS, then the given order.
 */
export function suggest(query, cands, max = 5) {
  const q = fold(query).trim();
  if (!q) return [];
  const hits = [];
  cands.forEach((c, k) => {
    const r = [c.name, ...(c.also || [])].map((n) => rank(q, n)).filter((x) => x != null);
    if (r.length) hits.push({ c, r: Math.min(...r), kind: KINDS.indexOf(c.kind), k });
  });
  hits.sort((a, b) => a.r - b.r || a.kind - b.kind || a.k - b.k);
  const seen = new Set();
  const out = [];
  for (const { c } of hits) {
    const key = `${c.kind}:${fold(c.name)}`;
    if (seen.has(key)) continue;
    seen.add(key);
    out.push(c);
    if (out.length >= max) break;
  }
  return out;
}
