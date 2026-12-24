// Search across all of the user's lists: live, client-side, case- and accent-insensitive.
// app.js passes in what it has; every list's items are already stored on the device.

const MAX = 50;

/** Lower case with accents removed, so "cesnja" finds "češnja". */
export const fold = (s) => (s || '').normalize('NFD').replace(/\p{M}/gu, '').toLowerCase();

/**
 * Items whose text or notes contain every word of the query.
 * Returns [{ item, list }] (open first), capped at MAX.
 */
export function searchItems(items, lists, query, withDone) {
  const words = fold(query).split(/\s+/).filter(Boolean);
  if (!words.length) return [];
  const out = [];
  for (const i of items) {
    if (i.deleted || (i.done && !withDone)) continue;
    const l = lists.get(i.list_id);
    if (!l || l.deleted) continue;
    const hay = fold(`${i.text}\n${i.notes || ''}`);
    if (words.every((w) => hay.includes(w))) out.push({ item: i, list: l });
  }
  out.sort((a, b) => (a.item.done - b.item.done) || (b.item.created_at || 0) - (a.item.created_at || 0));
  return out.slice(0, MAX);
}

/** Split text into [text, isMatch] pieces for highlighting; folding keeps string length (NFD pieces are re-mapped per character). */
function pieces(text, words) {
  // Fold character by character so indexes line up with the original text.
  const f = [...text].map((c) => fold(c) || c.toLowerCase());
  const flat = f.join('');
  const map = [];
  f.forEach((p, k) => { for (let n = 0; n < p.length; n++) map.push(k); });
  const hit = new Array([...text].length).fill(false);
  for (const w of words) {
    let at = flat.indexOf(w);
    while (at >= 0) {
      for (let n = at; n < at + w.length; n++) hit[map[n]] = true;
      at = flat.indexOf(w, at + w.length);
    }
  }
  const out = [];
  [...text].forEach((c, k) => {
    const last = out[out.length - 1];
    if (last && last[1] === hit[k]) last[0] += c; else out.push([c, hit[k]]);
  });
  return out;
}

export function initSearch({ $, h, fill, S, icon, openSheet, openEdit, switchList, projectOf, goProject }) {
  let results = [];
  let sel = 0;
  let withDone = false;

  function openSearch() {
    results = [];
    sel = 0;
    withDone = false;
    openSheet('#dlg-search', (b) => {
      const input = h('input', { class: 'sr-in', type: 'search', autocomplete: 'off', 'aria-label': 'Search', placeholder: 'Search tasks and notes' });
      const list = h('ul', { class: 'sr-list', role: 'listbox' });
      const hint = h('p', { class: 'sr-hint' });
      const doneBtn = h('button', { type: 'button', class: 'link-btn sr-done', 'aria-pressed': 'false', text: 'Include done' });
      fill(b, h('div', { class: 'sr' }, h('div', { class: 'sr-bar' }, icon('search'), input, doneBtn), list, hint));

      const paint = () => {
        const q = input.value;
        const words = fold(q).split(/\s+/).filter(Boolean);
        results = searchItems(S.items.values(), S.lists, q, withDone);
        sel = Math.min(sel, Math.max(0, results.length - 1));
        fill(list, results.map(({ item: i, list: l }, k) => h('li', { class: 'sr-row', role: 'option', 'aria-selected': String(k === sel), 'data-id': i.id,
          onclick: () => choose(k) },
        h('span', { class: `sr-t${i.done ? ' done' : ''}` }, pieces(i.text, words).map(([t, m]) => m ? h('mark', { text: t }) : t)),
        h('span', { class: 'sr-m' },
          h('span', { text: l.id === S.tasksId ? 'Single task' : l.name }),
          i.parent_id && S.items.get(i.parent_id) && inParent(i),
          i.due && h('span', { text: i.due.slice(0, 10) }),
          i.store && h('span', { text: i.store })))));
        hint.textContent = !words.length ? 'Type to search all lists.' : results.length ? '' : 'No matches.';
        if (results.length >= MAX) hint.textContent = `Showing the first ${MAX}.`;
        list.querySelector('[aria-selected=true]')?.scrollIntoView({ block: 'nearest' });
      };
      /** "in <parent>"; a project's name opens the project with this step as the cursor. */
      const inParent = (i) => {
        const p = S.items.get(i.parent_id);
        if (projectOf(i)?.id !== p.id) return h('span', { text: `in ${p.text}` });
        return h('span', null, 'in ', h('span', { class: 'crumb-p', role: 'link', title: 'Open the project', text: p.name || p.text,
          onclick: (e) => { e.stopPropagation(); $('#dlg-search').close(); goProject(p.id, i.id); } }));
      };
      const move = (d) => { if (!results.length) return; sel = (sel + d + results.length) % results.length; paint(); };
      const choose = (k) => {
        const r = results[k];
        if (!r) return;
        $('#dlg-search').close();
        if (S.current !== r.list.id) switchList(r.list.id);
        openEdit(r.item.id);
      };
      input.addEventListener('input', () => { sel = 0; paint(); });
      doneBtn.addEventListener('click', () => {
        withDone = !withDone;
        doneBtn.setAttribute('aria-pressed', String(withDone));
        paint();
        input.focus();
      });
      input.addEventListener('keydown', (e) => {
        if (e.key === 'ArrowDown' || (e.ctrlKey && e.key === 'j')) { move(1); e.preventDefault(); }
        else if (e.key === 'ArrowUp' || (e.ctrlKey && e.key === 'k')) { move(-1); e.preventDefault(); }
        else if (e.key === 'Enter') { choose(sel); e.preventDefault(); }
        else if (e.ctrlKey && e.key === 'd') { doneBtn.click(); e.preventDefault(); }
      });
      paint();
      input.focus();
    });
  }
  return openSearch;
}
