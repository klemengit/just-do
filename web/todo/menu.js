// One small context menu: opens at the pointer, stays inside the window, nested panels for sub-menus.
// Items: { label, hint, key, danger, disabled, dot, checked, run } or { label, items: [...] } or { sep: true }.
// `key` is a single character that picks the item while the menu is open (shown as the hint).

export function createMenu({ h, fill }) {
  let root = null;     // wrapper holding the panels
  let panels = [];     // open panels, outermost first: { el, btns, items }
  let opts = {};
  const cleanups = [];

  const isOpen = () => !!root;

  function close(restore = false) {
    if (!root) return;
    const { returnFocus, onClose } = opts;
    root.remove();
    root = null; panels = []; opts = {};
    while (cleanups.length) cleanups.pop()();
    if (restore) returnFocus?.focus?.({ preventScroll: true });
    onClose?.();
  }

  function place(el, x, y, side) {
    const pad = 6, vw = innerWidth, vh = innerHeight;
    el.style.left = '0px'; el.style.top = '0px';
    const w = el.offsetWidth, hgt = el.offsetHeight;
    let left = x, top = y;
    if (side) { // sub-panel: to the right of the parent item, else to its left
      left = side.right + 2;
      if (left + w > vw - pad) left = side.left - w - 2;
    }
    left = Math.max(pad, Math.min(left, vw - w - pad));
    top = Math.max(pad, Math.min(top, vh - hgt - pad));
    el.style.left = `${left}px`; el.style.top = `${top}px`;
  }

  function closeFrom(depth) {
    while (panels.length > depth) panels.pop().el.remove();
  }

  function openPanel(items, depth, x, y, side) {
    closeFrom(depth);
    const btns = [];
    const el = h('div', { class: 'ctxm-panel', role: 'menu', tabindex: '-1' });
    for (const it of items) {
      if (it.sep) { el.append(h('div', { class: 'ctxm-sep', role: 'separator' })); continue; }
      const b = h('button', { type: 'button', class: `ctxm-item${it.danger ? ' danger' : ''}`, role: it.checked != null ? 'menuitemradio' : 'menuitem',
        tabindex: '-1', disabled: !!it.disabled, ...(it.items ? { 'aria-haspopup': 'menu', 'aria-expanded': 'false' } : {}),
        ...(it.checked != null ? { 'aria-checked': String(!!it.checked) } : {}), ...(it.dot != null ? { 'data-c': String(it.dot) } : {}) },
      it.dot != null && h('span', { class: 'ctxm-dot' }),
      h('span', { class: 'ctxm-label', text: it.label }),
      it.hint && h('kbd', { class: 'ctxm-hint', text: it.hint }),
      it.items && h('span', { class: 'ctxm-more', 'aria-hidden': 'true', text: '›' }));
      b._item = it;
      b.addEventListener('click', () => choose(b, depth));
      b.addEventListener('mouseenter', () => {
        if (b.disabled) return;
        b.focus({ preventScroll: true });
        if (it.items) openSub(b, depth); else closeFrom(depth + 1);
      });
      btns.push(b);
      el.append(b);
    }
    root.append(el);
    place(el, x, y, side);
    panels.push({ el, btns, items });
    return panels[panels.length - 1];
  }

  function openSub(b, depth, focusFirst = false) {
    const r = b.getBoundingClientRect();
    for (const x of panels[depth].btns) x.setAttribute('aria-expanded', String(x === b));
    const p = openPanel(b._item.items, depth + 1, 0, r.top - 5, r);
    if (focusFirst) p.btns.find((x) => !x.disabled)?.focus({ preventScroll: true });
  }

  function choose(b, depth) {
    const it = b._item;
    if (it.disabled) return;
    if (it.items) { openSub(b, depth, true); return; }
    close(false);
    it.run?.();
  }

  function onKey(e) {
    e.stopPropagation();  // the page's own shortcuts must not see keys meant for the menu
    const depth = Math.max(0, panels.findIndex((p) => p.el.contains(document.activeElement)));
    const p = panels[depth];
    const cur = document.activeElement?.closest?.('.ctxm-item');
    const live = p.btns.filter((x) => !x.disabled);
    const move = (d) => {
      const i = live.indexOf(cur);
      const n = i < 0 ? (d > 0 ? 0 : live.length - 1) : (i + d + live.length) % live.length;
      live[n]?.focus({ preventScroll: true });
    };
    const k = e.key;
    if (k === 'ArrowDown') move(1);
    else if (k === 'ArrowUp') move(-1);
    else if (k === 'Home') live[0]?.focus();
    else if (k === 'End') live[live.length - 1]?.focus();
    else if (k === 'ArrowRight') { if (cur?._item.items) openSub(cur, depth, true); }
    else if (k === 'ArrowLeft') {
      if (depth > 0) { const parent = panels[depth - 1].btns.find((x) => x.getAttribute('aria-expanded') === 'true'); closeFrom(depth); parent?.focus(); }
    } else if (k === 'Escape') {
      if (depth > 0) { const parent = panels[depth - 1].btns.find((x) => x.getAttribute('aria-expanded') === 'true'); closeFrom(depth); parent?.focus(); }
      else close(true);
    } else if (k === 'Enter' || k === ' ') { if (cur) choose(cur, depth); }
    else if (k === 'Tab') { close(true); }
    else if (k.length === 1 && !e.ctrlKey && !e.metaKey && !e.altKey) {
      const hit = live.find((x) => x._item.key === k.toLowerCase());
      if (hit) choose(hit, depth);
    } else if (k === 'Delete' || k === 'Backspace') {
      const hit = live.find((x) => x._item.key === 'Delete');
      if (hit) choose(hit, depth);
    } else return;
    e.preventDefault();
  }

  /**
   * Open the menu with its corner at (x, y).
   * opts: { returnFocus: element to focus after Escape / outside click, onClose, focusFirst: put focus on the first item }
   */
  function open(items, x, y, o = {}) {
    close(false);
    opts = o;
    root = h('div', { class: 'ctxm' });
    document.body.append(root);
    const p = openPanel(items, 0, x, y, null);
    root.addEventListener('keydown', onKey);
    root.addEventListener('contextmenu', (e) => e.preventDefault());
    const away = (e) => { if (root && !root.contains(e.target)) close(false); };
    const stop = (e) => { if (root && !root.contains(e.target)) close(false); };
    document.addEventListener('pointerdown', away, true);
    document.addEventListener('scroll', stop, true);
    window.addEventListener('resize', () => close(false), { once: true });
    window.addEventListener('blur', () => close(false), { once: true });
    cleanups.push(() => { document.removeEventListener('pointerdown', away, true); document.removeEventListener('scroll', stop, true); });
    if (o.focusFirst) p.btns.find((b) => !b.disabled)?.focus({ preventScroll: true });
    else p.el.focus({ preventScroll: true });
  }

  return { open, close, isOpen };
}
