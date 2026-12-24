// Vim-style keyboard shortcuts for the web app on a laptop.
// app.js passes in the functions it already has; nothing here touches the data directly.

const HELP = [
  ['j / k', 'Cursor down / up'],
  ['gg / G', 'First / last item'],
  ['g n / g w / g s', 'Open Next / Waiting / Someday'],
  ['g p', 'Open the project of the item (also click the project name)'],
  ['c then a letter', 'Next, Waiting, Someday: pick a context (c a: All; the letters show on the chips)'],
  ['x or Space', 'Tick or untick (repeating tasks advance)'],
  ['e or Enter', 'Edit the item'],
  ['d', 'Edit the item, with the date choices open'],
  ['Del or Backspace', 'Delete the item (Undo in the toast)'],
  ['f', 'Focus on or off (your own short list; see the Focus view)'],
  ['w', 'Waiting: who you wait for, and a follow-up date'],
  ['Shift+L', 'Later: Tomorrow, Next week, a date or Someday'],
  ['Shift+R', 'Weekly review (then Enter next, u back; on a project o open, s Someday, x done)'],
  ['l', 'Move the item to another list (with no item selected: next list)'],
  ['p', 'Move the task to a project (a new one too), or out of it'],
  ['Ctrl+click', 'Select items one by one, to move or finish them together'],
  ['Shift+click', 'Select all items from the last clicked one to this one'],
  ['Shift+F10', 'Menu of the item (also right-click)'],
  ['u', 'Undo, while a toast with Undo is showing'],
  ['m', 'Move the item to another list'],
  ['s', 'With rows selected in a shopping list: set one store for all of them'],
  ['o, Right / Left', 'Open or close the subtasks of a project (o adds an item on a task without subtasks)'],
  ['Shift+A', 'Add a subtask to the task (a step in a project; on a plain task of the Inbox or Tasks: make it a project)'],
  ['q, o, i or a', 'Add an item (Esc closes it)'],
  ['Tab', 'While typing an item, suggestions for the last word show: Tab takes the highlighted one (Up / Down choose, Esc hides)'],
  ['h / l', 'Previous / next screen or list (wraps; also K / J)'],
  ['1 to 9', 'Jump to the Nth screen or list (the sidebar order)'],
  ['/', 'Search all lists'],
  [',', 'Open the menu (avatar)'],
  ['?', 'This help'],
  ['Esc', 'Close a sheet'],
];

const HELP_ITEM = [
  ['e', 'Edit the text (Esc leaves the field)'],
  ['Tab', 'In the text: take the highlighted suggestion for the word you type (Up / Down for the next ones, Esc hides them)'],
  ['n', 'Notes'],
  ['d / r / p', 'Date / reminder / repeat (tasks)'],
  ['w', 'State: Normal, Waiting or Later (tasks)'],
  ['a / c', 'Area / context (tasks)'],
  ['s', 'Store (shopping)'],
  ['t', 'Add a tag'],
  ['l', 'Move to another list'],
  ['g', 'Move to a project'],
  ['0 to 9', 'In an open row of choices: the one with that number (j / k or arrows and Enter work too)'],
  ['Ctrl+Enter', 'Save from anywhere'],
  ['Esc', 'Leave a field, then close the sheet'],
];

export function initKeys({ $, h, fill, S, openReview, openAdd, toggleDone, deleteItem, openEdit, switchList, navLists, currentList, openSheet, openMenu, openSearch, moveItem, selStore, projectItem, taskMenu, stateKey, expandKey, addSubKey, goProjectOf, nextOn, contextKeys, pickContext }) {
  let curId = null;
  let curIdx = 0;
  let pending = '';
  let timer = 0;
  let kb = false;  // the last input was the keyboard: keep DOM focus on the cursor row

  const rows = () => {
    const seen = new Set();
    return [...document.querySelectorAll('#items .row[data-id]')].filter((r) => !seen.has(r.dataset.id) && seen.add(r.dataset.id));
  };

  /** Mark the cursor row; keeps the cursor in place when the list redraws. */
  function paint(scroll) {
    const rs = rows();
    for (const r of document.querySelectorAll('.row.kcur')) r.classList.remove('kcur');
    if (curId == null || !rs.length) { rs.forEach((r, n) => { r.tabIndex = n ? -1 : 0; }); return; }
    let i = rs.findIndex((r) => r.dataset.id === curId);
    if (i < 0) { i = Math.min(curIdx, rs.length - 1); curId = rs[i].dataset.id; }
    curIdx = i;
    rs[i].classList.add('kcur');
    for (const r of rs) r.tabIndex = r === rs[i] ? 0 : -1;  // roving tabindex: one Tab stop for the list
    if (scroll) rs[i].scrollIntoView({ block: 'nearest' });
    return rs[i];
  }

  /** Give DOM focus to the cursor row (after keys, or when a sheet closed and the row was redrawn). */
  function focusCursor() {
    if (!kb || curId == null || document.querySelector('dialog[open]')) return;
    const a = document.activeElement;
    if (a?.matches?.('input, textarea')) return;  // typing in the "Add subtask" row
    if (a && a !== document.body && a.isConnected && !a.closest?.('#items')) return;  // focus is somewhere meaningful
    const r = paint(false);
    if (r && a !== r && !(a && r.contains(a))) r.focus({ preventScroll: true });
  }

  function go(i) {
    const rs = rows();
    if (!rs.length) return;
    i = Math.max(0, Math.min(rs.length - 1, i));
    curId = rs[i].dataset.id;
    paint(true).focus({ preventScroll: true });
  }

  const cursorRow = () => {
    if (curId == null) return null;
    paint(false);
    return document.querySelector('#items .row.kcur');
  };

  let queued = 0;
  new MutationObserver(() => {
    if (queued) return;
    queued = requestAnimationFrame(() => { queued = 0; paint(false); focusCursor(); });
  }).observe($('#items'), { childList: true, subtree: true });

  // Any key means keyboard mode; a pointer press leaves it. A focused row is the cursor.
  $('#items').addEventListener('pointerdown', () => { kb = false; }, true);
  $('#items').addEventListener('focusin', (e) => {
    const r = kb && e.target.matches?.('.row[data-id]') && e.target;
    if (r && r.dataset.id !== curId) { curId = r.dataset.id; paint(false); }
  });
  // After a sheet closes, focus goes back to the row (or the next one when it left the list).
  document.addEventListener('close', (e) => {
    if (e.target.tagName === 'DIALOG') setTimeout(focusCursor, 0);
  }, true);
  // Tab into the list lands on the cursor row only.
  paint(false);

  /** Put the cursor on a row of the list just opened and scroll to it; on a laptop it also gets the focus. */
  function setCursor(id) {
    curId = id;
    lastList = S.current;  // the new list's observer must not drop this cursor
    const r = paint(false);
    if (!r || r.dataset.id !== id) return;
    r.scrollIntoView({ block: 'center' });
    if (matchMedia('(hover: hover) and (pointer: fine)').matches) { kb = true; r.focus({ preventScroll: true }); }
  }

  /** The second key of `g ...` or `c ...`; anything else is swallowed. */
  function second(prefix, k) {
    if (prefix === 'c') {
      const m = contextKeys();
      if (!m) return;
      const hit = k === 'a' ? '' : [...m].find(([, letter]) => letter === k)?.[0];
      if (hit !== undefined) pickContext(hit);
    } else if (k === 'g') go(0);
    else if (k === 'p') { const r = cursorRow(); if (r) goProjectOf(r.dataset.id); }
    else if (nextOn() && (k === 'n' || k === 'w' || k === 's')) {
      const id = { n: 'next', w: 'waiting', s: 'someday' }[k];
      if (currentList()?.id !== id) switchList(id);
    }
  }

  function help() {
    let d = $('#dlg-keys');
    if (!d) {
      d = h('dialog', { id: 'dlg-keys', class: 'sheet', tabindex: '-1' }, h('div', { class: 'grab' }), h('div', { class: 'sheet-body' }));
      d.addEventListener('click', (e) => { if (e.target === d) d.close(); });
      document.body.append(d);
    }
    openSheet('#dlg-keys', (b) => fill(b, h('h2', { text: 'Keyboard shortcuts' }),
      h('dl', { class: 'keys-list' }, HELP.filter(([k]) => (k !== 'f' || (S.focusOn && S.style !== 'simple')) && !(S.style === 'simple' && ['w', 'Shift+L', 'Shift+R'].includes(k))
        && (nextOn() || !['g n / g w / g s', 'c then a letter'].includes(k))).flatMap(([k, t]) => [h('dt', null, h('kbd', { text: k })), h('dd', { text: t })])),
      h('h3', { text: 'In an open item' }),
      h('dl', { class: 'keys-list' }, HELP_ITEM.flatMap(([k, t]) => [h('dt', null, h('kbd', { text: k })), h('dd', { text: t })]))));
  }

  function step(dir) {
    const ls = navLists();
    if (ls.length < 2) return;
    const c = currentList();  // a project counts as Projects; Waiting and Someday are tabs of Next
    const cid = c?.project ? 'projects' : c?.id === 'waiting' || c?.id === 'someday' ? 'next' : c?.id;
    const i = (ls.findIndex((x) => x.id === cid) + dir + ls.length) % ls.length;
    switchList(ls[i].id, dir);
  }

  document.addEventListener('keydown', (e) => {
    if (e.defaultPrevented || e.isComposing || e.ctrlKey || e.metaKey || e.altKey) return;
    kb = true;
    const a = document.activeElement;
    if (pending && ['Shift', 'CapsLock'].includes(e.key)) return;
    const two = pending;
    pending = '';
    clearTimeout(timer);
    if (a && a.matches('input, textarea, select, [contenteditable]')) {
      if (e.key === 'Escape' && a.id === 'add-input' && !a.closest('dialog')) { a.blur(); e.preventDefault(); }
      return;
    }
    if (two && !document.querySelector('dialog[open]')) { e.preventDefault(); second(two, e.key); return; }
    if (e.key === 'u') { // presses Undo in the visible toast
      const t = $('#toast');
      const b = t && !t.hidden && t.querySelector('button');
      if (b) { e.preventDefault(); b.click(); return; }
    }
    if (document.querySelector('dialog[open]')) return; // Esc closes it natively
    if (a && a.matches('button, a, summary') && (e.key === 'Enter' || e.key === ' ')) return; // keep native activation
    const k = e.key;
    const fr = a?.closest?.('#items .row[data-id]');
    if (fr && fr.dataset.id !== curId) { curId = fr.dataset.id; paint(false); }
    let used = true;
    if (k === 'g' || (k === 'c' && contextKeys())) {
      pending = k;
      timer = setTimeout(() => { pending = ''; }, 1500);
    } else if (k === 'j' || k === 'ArrowDown') go(curId == null ? 0 : curIdx + 1);
    else if (k === 'k' || k === 'ArrowUp') go(curId == null ? 0 : curIdx - 1);
    else if (k === 'G') go(Infinity);
    else if (k === 'x' || k === ' ') { const r = cursorRow(); if (r) toggleDone(r.dataset.id, r); else used = k !== ' '; }
    else if (k === 'Delete' || k === 'Backspace') { const r = cursorRow(); if (r) deleteItem(r.dataset.id, r); else used = false; }
    else if (k === 'd') { const r = cursorRow(); if (r) openEdit(r.dataset.id, { date: true }); else used = false; }
    else if ((k === 'F10' && e.shiftKey) || k === 'ContextMenu') {
      const r = cursorRow();
      if (r) { const b = r.getBoundingClientRect(); taskMenu(r.dataset.id, b.left + 40, b.bottom - 4, { returnFocus: r, focusFirst: true }); } else used = false;
    } else if (k === 'e' || k === 'Enter') { const r = cursorRow(); if (r) openEdit(r.dataset.id); else used = false; }
    else if ((k === 'f' && S.focusOn && S.style !== 'simple') || ((k === 'w' || k === 'L') && S.style !== 'simple')) { const r = cursorRow(); if (r) stateKey(k === 'f' ? 'focus' : k === 'w' ? 'waiting' : 'later', r.dataset.id, r); else used = false; }
    else if (k === 'R') openReview();
    else if (k === 'm') {
      const r = cursorRow();
      if (r) moveItem(r.dataset.id);
    } else if (k === 'o' || k === 'ArrowRight' || k === 'ArrowLeft') {
      const r = cursorRow();
      const hit = r && expandKey(r.dataset.id, k === 'ArrowRight' ? true : k === 'ArrowLeft' ? false : null);
      if (typeof hit === 'string') curId = hit;  // a subtask was folded away: the cursor goes to its project
      if (!hit) { if (k === 'o') openAdd(); else used = false; }
    } else if (k === 'A') { const r = cursorRow(); if (r) addSubKey(r.dataset.id); else used = false; }
    else if (k === 'q' || k === 'i' || k === 'a') openAdd();
    else if (k === 's' && S.sel) selStore();
    else if (k === 'p') { const r = cursorRow(); if (r) projectItem(r.dataset.id); else used = false; }
    else if (k === 'l' && cursorRow()) moveItem(curId);
    else if (k === 'l' || k === 'J') step(1);
    else if (k === 'h' || k === 'K') step(-1);
    else if (/^[1-9]$/.test(k)) { const l = navLists()[Number(k) - 1]; if (l) switchList(l.id); }
    else if (k === '/') openSearch();
    else if (k === ',') openMenu();
    else if (k === '?') help();
    else used = false;
    if (used) e.preventDefault();
  });

  // A new list starts without a cursor.
  let lastList = S.current;
  new MutationObserver(() => {
    if (S.current !== lastList) { lastList = S.current; curId = null; curIdx = 0; paint(false); }
  }).observe($('#items'), { childList: true });
  return { setCursor };
}
