// Keyboard shortcuts for the calendar on a laptop. app.js passes in its functions.

const HELP = [
  ['← / → or h / l', 'Previous / next period'],
  ['t', 'Today'],
  ['a', 'Agenda'],
  ['d', 'Day'],
  ['3', '3 days'],
  ['w', 'Week'],
  ['m', 'Month'],
  ['q', 'Quick add (type "Dentist 14.jan 16:00")'],
  ['↑ / ↓', 'In quick add: previous / next calendar'],
  ['n', 'New event'],
  ['o', 'Open the day in Outlook (with an Outlook calendar)'],
  ['/', 'Search events, or jump to a date'],
  ['Ctrl+Enter', 'Save the event being edited'],
  ['u', 'Undo, while a toast with Undo is showing'],
  ['Esc', 'Close a sheet'],
  ['?', 'This help'],
];

export function initKeys({ h, fill, openSheet, go, setView, goToday, newEvent, quickAdd, search, openOutlook }) {
  function help() {
    openSheet('#dlg-keys', (b) => fill(b, h('h2', { text: 'Keyboard shortcuts' }),
      h('dl', { class: 'keys-list' }, HELP.flatMap(([k, t]) => [h('dt', null, h('kbd', { text: k })), h('dd', { text: t })]))));
  }
  const VIEW = { a: 'agenda', d: 'day', 3: '3day', w: 'week', m: 'month' };

  document.addEventListener('keydown', (e) => {
    if (e.defaultPrevented || e.isComposing || e.ctrlKey || e.metaKey || e.altKey) return;
    const a = document.activeElement;
    if (a && a.matches('input, textarea, select, [contenteditable]')) return;
    if (e.key === 'u') { // presses Undo in the visible toast
      const t = document.querySelector('#toast');
      const b = t && !t.hidden && t.querySelector('button');
      if (b) { e.preventDefault(); b.click(); return; }
    }
    if (e.key === 'o') { // the link in the open event
      const link = document.querySelector('#dlg-event[open] [data-outlook]');
      if (link) { e.preventDefault(); if (!e.repeat) link.click(); return; }
    }
    if (document.querySelector('dialog[open]')) return; // Esc closes it natively
    if (document.querySelector('#app')?.hidden) return;
    if (a && a.matches('button, a') && (e.key === 'Enter' || e.key === ' ')) return;
    const k = e.key;
    let used = true;
    if (k === 'ArrowLeft' || k === 'h') go(-1);
    else if (k === 'ArrowRight' || k === 'l') go(1);
    else if (k === 't') goToday();
    else if (VIEW[k]) setView(VIEW[k]);
    else if (k === 'q') quickAdd();
    else if (k === 'n') newEvent();
    else if (k === 'o') used = e.repeat || openOutlook();
    else if (k === '/') search();
    else if (k === '?') help();
    else used = false;
    if (used) e.preventDefault();
  });
  return { help };
}
