// Weekly review: when it is due, the full-screen review in five steps (Inbox, Projects, Waiting, Someday, Focus if switched on,
// after a quiet period a catch-up step first), and its settings form. Settings live on the server (per user) and
// arrive with every sync as S.review; this file only reads them and writes changes through save(). Decisions are
// ordinary commits, so they sync like any edit.

const DAY = 864e5;
export const DAY_NAMES = ['Sunday', 'Monday', 'Tuesday', 'Wednesday', 'Thursday', 'Friday', 'Saturday'];
export const REVIEW_DEFAULT = { review_enabled: true, review_day: 5, review_time: '14:00', last_review_at: null, review_snoozed_until: null };
const STALE_DAYS = 30;
const CATCHUP_DAYS = 21;
const PICK_SHOWN = 60;
const OPENED_KEY = 'todo-review-opened';

// ---------- when is it due ----------
/** The latest scheduled slot (ms) at or before `now`: the last `day` (0 = Sunday) at `time` ("HH:MM"), local time. */
export function lastSlot(now, day, time) {
  const [hh, mm] = String(time).split(':').map(Number);
  const d = new Date(now);
  d.setHours(hh || 0, mm || 0, 0, 0);
  d.setDate(d.getDate() - ((d.getDay() - day + 7) % 7));
  if (d.getTime() > now) d.setDate(d.getDate() - 7);
  return d.getTime();
}

/** The latest slot when the review is due (enabled, and that slot is later than the last finished review), else null. */
export function dueSlot(rv, now) {
  if (!rv || !rv.review_enabled) return null;
  const s = lastSlot(now, rv.review_day, rv.review_time);
  return s > (rv.last_review_at ?? 0) ? s : null;
}

/** The first slot nobody reviewed: the one the badge says "since". */
export function dueSince(rv, now) {
  let s = dueSlot(rv, now);
  if (s == null) return null;
  const last = rv.last_review_at ?? 0;
  for (let n = 0; n < 60; n++) {
    const d = new Date(s);
    d.setDate(d.getDate() - 7);
    if (d.getTime() <= last) break;
    s = d.getTime();
  }
  return s;
}

/** "Review due since Fri", or "since 6 Nov" when that was a week ago or more. */
export function badgeText(since, now) {
  const d = new Date(since);
  const when = now - since < 7 * DAY ? d.toLocaleDateString('en', { weekday: 'short' }) : d.toLocaleDateString('en', { day: 'numeric', month: 'short' });
  return `Review due since ${when}`;
}

/** Tomorrow at the review time (local), as ms: where a snooze ends. */
export function tomorrowSlot(now, time) {
  const [hh, mm] = String(time).split(':').map(Number);
  const d = new Date(now);
  d.setDate(d.getDate() + 1);
  d.setHours(hh || 0, mm || 0, 0, 0);
  return d.getTime();
}

const readOpened = () => { try { return JSON.parse(localStorage.getItem(OPENED_KEY)) || null; } catch { return null; } };
const writeOpened = (v) => { try { localStorage.setItem(OPENED_KEY, JSON.stringify(v)); } catch { /* private mode */ } };

// ---------- the module ----------
/** The five steps of the review, in order (docs/gtd.md, "Weekly review"). A catch-up step comes first after a quiet period. */
export const STEPS = [['inbox', 'Inbox'], ['projects', 'Projects'], ['waiting', 'Waiting'], ['someday', 'Someday'], ['focus', 'Focus']];

/**
 * ctx comes from app.js: DOM helpers ($, h, fill, icon), state S, the projects module (proj), and the app's own
 * actions (commit, openClarify, openProject, ...), so a decision in the review is the same write as anywhere else.
 * The review covers all areas: the area switch does not filter it (docs/gtd.md).
 */
export function initReview(ctx) {
  const { $, h, fill, S, icon, commit, proj, stateOf, parentOf, taskItem, clip, plural } = ctx;
  // The running review: { steps, si, pi, projIds, hist, res, wait, some, focus, groups, msg, keys, paused }.
  // `paused` is set while "Open to edit" shows a project screen; the review then resumes where it was.
  let st = null;
  const dlg = () => $('#dlg-review');

  // ----- badge, auto-open, saving -----
  function paintBadge() {
    const sub = $('#list-sub');
    if (!sub) return;
    sub.querySelector('#review-badge')?.remove();
    const now = Date.now();
    const since = dueSince(S.review, now);
    if (since == null || (S.review.review_snoozed_until ?? 0) > now) return;
    sub.append(h('button', { type: 'button', id: 'review-badge', class: 'tag review-badge', 'aria-label': `${badgeText(since, now)}. Open the weekly review`,
      onclick: () => open() }, icon('check'), badgeText(since, now)));
  }

  /** Called after every sync: refresh the badge, send saved changes, and open the review once per slot per device. */
  function check() {
    paintBadge();
    flush();
    if (S.style === 'simple') return;
    const rv = S.review;
    const now = Date.now();
    const slot = dueSlot(rv, now);
    if (slot == null || !S.token || (rv.review_snoozed_until ?? 0) > now) return;
    if (document.querySelector('dialog[open]')) return;  // try again after the next sync
    const seen = readOpened();
    const snoozeEnded = rv.review_snoozed_until && now >= rv.review_snoozed_until && seen && seen.at < rv.review_snoozed_until;
    if (seen && seen.slot === slot && !snoozeEnded) return;
    writeOpened({ slot, at: now });
    open();
  }

  async function flush() {
    if (!S.reviewDirty || !navigator.onLine || flush.busy) return;
    flush.busy = true;
    try {
      await ctx.api('api/me', { method: 'PATCH', body: S.reviewDirty });
      S.reviewDirty = null;
      await ctx.kvSet('review_dirty', null);
    } catch (e) {
      if (e.message !== 'offline') { S.reviewDirty = null; await ctx.kvSet('review_dirty', null).catch(() => {}); }
    } finally { flush.busy = false; }
  }

  /** Change review settings: kept on this device at once, sent to the server now or when back online. */
  async function save(patch) {
    S.review = { ...REVIEW_DEFAULT, ...S.review, ...patch };
    S.reviewDirty = { ...(S.reviewDirty || {}), ...patch };
    await ctx.kvSet('review', S.review);
    await ctx.kvSet('review_dirty', S.reviewDirty);
    paintBadge();
    await flush();
  }

  // ----- what each step shows -----
  const now = () => Date.now();
  function touchedOf(i) {
    let t = Math.max(i.touched_at || 0, i.created_at || 0);
    for (const k in i.field_ts || {}) if (k !== 'position') t = Math.max(t, i.field_ts[k] || 0);
    return t;
  }
  const listOrder = () => new Map(ctx.visibleLists().map((l, n) => [l.id, n]));
  const listName = (i) => (i.list_id === S.tasksId ? '' : S.lists.get(i.list_id)?.name || '');
  const open_ = (i) => !i.deleted && !i.done && taskItem(i);
  const isSomeday = (i) => stateOf(i) === 'later' && !i.state_date;

  /** Catch-up: single To do tasks untouched for 30 days (not in Focus, not in the Inbox, no projects or notes), by list. */
  function staleByList() {
    const old = now() - STALE_DAYS * DAY;
    const km = ctx.kidsMap();
    const order = listOrder();
    const inbox = ctx.inboxId();
    const groups = new Map();
    for (const i of S.items.values()) {
      if (!open_(i) || stateOf(i) !== 'normal' || parentOf(i) || i.list_id === inbox || S.focus.has(i.id) || proj.isProject(i) || km.has(i.id)
        || i.kind === 'reference' || touchedOf(i) > old) continue;
      if (!groups.has(i.list_id)) groups.set(i.list_id, []);
      groups.get(i.list_id).push(i);
    }
    return [...groups.entries()].sort((a, b) => (order.get(a[0]) ?? 99) - (order.get(b[0]) ?? 99))
      .map(([id, items]) => ({ list: S.lists.get(id), items: items.sort((a, b) => touchedOf(a) - touchedOf(b)), choice: null }));
  }

  /** Someday: projects parked as a whole, then tasks and steps (a step of a parked project goes with its project). */
  function somedayIds() {
    const order = listOrder();
    const byList = (a, b) => (order.get(a.list_id) ?? 99) - (order.get(b.list_id) ?? 99) || a.position - b.position;
    const all = [...S.items.values()].filter((i) => open_(i) && isSomeday(i) && i.kind !== 'reference');
    const projects = all.filter((i) => proj.isProject(i)).sort(byList);
    const rest = all.filter((i) => !proj.isProject(i) && !(parentOf(i) && isSomeday(parentOf(i)))).sort(byList);
    return [...projects, ...rest].map((i) => i.id);
  }

  /**
   * Focus candidates, one row per thing to star: what is in Focus now first, then the next actions (single tasks
   * of Tasks and the next actions of projects). A project in Focus shows as its first next action.
   */
  function focusRows() {
    const rows = [];
    const seen = new Set();
    const put = (i) => {
      const p = parentOf(i);
      if (!seen.has(i.id)) { seen.add(i.id); rows.push({ id: i.id, pid: p?.id || null }); }
    };
    for (const i of ctx.focusItems()) {
      if (proj.isProject(i)) { const n = proj.nextActions(i)[0]; if (n) put(n); else if (!seen.has(i.id)) { seen.add(i.id); rows.push({ id: i.id, pid: null }); } }
      else put(i);
    }
    for (const i of proj.nextItems()) put(i);
    return rows;
  }

  // ----- opening and closing -----
  function open() {
    if (!S.review) { ctx.toast('Sync first, then start the review.'); return; }
    if (dlg().open) return;
    ctx.freshKids();
    if (st?.paused) { resume(); return; }
    const last = S.review.last_review_at;
    const groups = last == null || now() - last > CATCHUP_DAYS * DAY ? staleByList() : [];
    st = { steps: [...(groups.length ? ['catchup'] : []), ...STEPS.filter(([k]) => k !== 'focus' || S.focusOn).map(([k]) => k)], si: 0, pi: 0, projIds: null, hist: [],
      res: new Map(), wait: null, some: null, focus: null, groups, msg: '', keys: {}, paused: null, focusAll: false };
    enter();
    ctx.openSheet('#dlg-review', (b) => fill(b, skeleton()));
    show();
    dlg().focus({ preventScroll: true });
  }

  /** Take the rows of the step now shown (a step keeps its rows while it is open, so decided rows stay in place). */
  function enter() {
    ctx.freshKids();
    const k = st.steps[st.si];
    if (k === 'projects' && !st.projIds) st.projIds = proj.projects().map((p) => p.id);
    if (k === 'waiting') st.wait = ctx.waitingItems().map((i) => i.id);
    if (k === 'someday') st.some = somedayIds();
    if (k === 'focus') { st.focus = focusRows(); st.focusAll = false; }
  }

  function skeleton() {
    return h('div', { class: 'rv rv-review' },
      h('header', { class: 'rv-top' },
        h('button', { type: 'button', class: 'rv-x', 'data-act': 'review-close', 'aria-label': 'Close the review', onclick: () => dlg().close() }, icon('left')),
        h('div', { class: 'rv-prog', role: 'progressbar', 'aria-label': 'Review progress', 'aria-valuemin': '0', 'aria-valuemax': '100' }, h('i')),
        h('span', { class: 'rv-count', 'aria-live': 'polite' }),
        h('button', { type: 'button', class: 'link-btn rv-snooze', 'data-act': 'review-snooze', text: 'Snooze', title: 'Hide the reminder until tomorrow', onclick: snooze })),
      h('div', { class: 'rv-stage' }),
      h('footer', { class: 'rv-actions' }));
  }

  async function snooze() {
    const until = tomorrowSlot(now(), S.review.review_time);
    st = null;
    dlg().close();
    await save({ review_snoozed_until: until });
    ctx.toast('Review snoozed until tomorrow');
  }

  async function finish() {
    const n = ctx.focusItems().length;
    st = null;
    dlg().close();
    await save({ last_review_at: now(), review_snoozed_until: null });
    ctx.toast(S.focusOn ? `Review done. In Focus: ${S.focusLimit > 0 ? `${n} of ${S.focusLimit}` : n}` : 'Review done');
  }

  /** "Open to edit": the review steps aside for the project screen, which offers "Back to the review". */
  function openProject(p) {
    st.paused = p.id;
    S.reviewReturn = p.id;
    dlg().close();
    ctx.openProject(p.id);
  }

  function resume() {
    if (!st) return false;
    st.paused = null;
    S.reviewReturn = null;
    ctx.render();
    ctx.openSheet('#dlg-review', (b) => fill(b, skeleton()));
    show();
    dlg().focus({ preventScroll: true });
    return true;
  }

  /** Clarify (opened from step 1, over the review) is finished or closed: on to the projects when the Inbox is empty. */
  function afterClarify() {
    if (!st || !dlg().open || st.steps[st.si] !== 'inbox') return false;
    if (!ctx.inboxCount()) {
      st.si++;
      enter();
      ctx.toast('Inbox zero. On to the projects.');
    }
    show();
    dlg().focus({ preventScroll: true });
    return true;
  }

  // ----- rendering -----
  const fmt = (ymd) => ctx.dueInfo(ymd)[0];
  const stepName = (k) => (k === 'catchup' ? 'Catch-up' : STEPS.find((s) => s[0] === k)[1]);

  function stepsBar() {
    let n = 0;
    return h('ol', { class: 'rv-steps', 'aria-label': 'Review steps' }, st.steps.map((k, i) => {
      const label = k === 'catchup' ? 'Catch-up' : `${++n}. ${stepName(k)}`;
      return h('li', { class: i === st.si ? 'on' : i < st.si ? 'past' : '', 'data-step': k, 'aria-current': i === st.si ? 'step' : null, text: label });
    }));
  }

  /** Skip project cards whose project is gone, done or parked meanwhile (another device). */
  function liveProject() {
    while (st.pi < st.projIds.length) {
      const p = S.items.get(st.projIds[st.pi]);
      if (p && !p.deleted && !p.done && stateOf(p) !== 'later' && proj.isProject(p)) return p;
      st.projIds.splice(st.pi, 1);
    }
    return null;
  }

  function show() {
    if (!st || !dlg().open) return;
    ctx.freshKids();  // decisions commit without a render; the projects module reads the steps from the last one
    const k = st.steps[st.si];
    const stage = dlg().querySelector('.rv-stage');
    const foot = dlg().querySelector('.rv-actions');
    // Keep the keyboard focus on the same row button across the redraw.
    const fa = document.activeElement?.closest?.('.rv-stage') ? document.activeElement : null;
    const keep = fa?.dataset?.act && fa.closest('[data-id]') ? `[data-id="${fa.closest('[data-id]').dataset.id}"] [data-act="${fa.dataset.act}"]` : null;
    const top = stage.scrollTop;
    const r = RENDER[k]();
    fill(stage, h('h1', { class: 'cl-h rv-h', text: 'Weekly review' }), stepsBar(), r.node);
    st.keys = {};
    fill(foot, r.actions.map((a) => {
      for (const key of a.keys || []) st.keys[key] = a;
      return h('button', { type: 'button', class: `btn rv-btn${a.primary ? ' primary' : ''}`, 'data-act': a.id, disabled: !!a.disabled, title: a.title || null,
        onclick: () => { trigger(a); } },
      h('span', { text: a.label }), a.hint && h('kbd', { text: a.hint }));
    }));
    const msg = stage.querySelector('.rv-msg');
    if (msg) msg.textContent = st.msg || '';
    st.msg = '';
    if (st.shown === `${st.si}:${st.pi}`) stage.scrollTop = top; else { st.shown = `${st.si}:${st.pi}`; stage.scrollTop = 0; }
    if (keep) stage.querySelector(keep)?.focus({ preventScroll: true });
    // Progress: steps done, and inside Projects the cards done.
    const len = st.projIds?.length || 0;
    const part = k === 'projects' && len ? Math.min(st.pi, len) / len : 0;
    const pct = Math.round((100 * (st.si + part)) / st.steps.length);
    dlg().querySelector('.rv-prog i').style.width = `${pct}%`;
    dlg().querySelector('.rv-prog').setAttribute('aria-valuenow', String(pct));
    const n = st.steps.filter((x) => x !== 'catchup').length;
    const at = st.steps.slice(0, st.si + 1).filter((x) => x !== 'catchup').length;
    dlg().querySelector('.rv-count').textContent = k === 'catchup' ? 'Catch-up' : `Step ${at} of ${n}`;
    dlg().querySelector('.rv-snooze').hidden = !dueSlot(S.review, now());
  }

  /** One decision at a time: a key pressed while the last one is still being written is ignored. */
  let busy = false;
  async function trigger(a) {
    if (busy || a.disabled) return;
    busy = true;
    try { await a.run(); } finally { busy = false; }
    // The pressed button was redrawn: keep the keys working (not when a sheet over the review took the focus).
    const fa = document.activeElement;
    if (st && dlg().open && (!fa || fa === document.body)) dlg().focus({ preventScroll: true });
  }

  function next() {
    if (st.si >= st.steps.length - 1) return finish();
    st.si++;
    st.pi = 0;
    enter();
    show();
    return null;
  }

  async function back() {
    const k = st.steps[st.si];
    if (k === 'projects' && st.pi > 0) {
      const e = st.hist.pop();
      if (e?.undo) await e.undo();
      st.pi = e ? e.pi : st.pi - 1;
      show();
      return;
    }
    if (st.si === 0) return;
    st.si--;
    if (st.steps[st.si] === 'projects') st.pi = st.projIds?.length ?? 0;
    else enter();
    show();
  }

  const backAction = () => ({ id: 'rv-back', label: 'Back', title: 'Back (u or Backspace)', keys: ['Backspace', 'u'], disabled: st.si === 0 && !(st.steps[0] === 'projects' && st.pi > 0), run: back });
  const nextAction = () => (st.si >= st.steps.length - 1
    ? { id: 'rv-finish', label: 'Finish review', hint: '⏎', keys: ['Enter'], primary: true, run: finish }
    : { id: 'rv-next', label: 'Next step', hint: '⏎', keys: ['Enter'], primary: true, run: next });

  /** A row with a decision taken: what it did, and Undo. */
  function doneRow(id, cls) {
    const r = st.res.get(id);
    return h('div', { class: `rv-did ${cls || ''}` }, h('span', { class: 'cl-ok', text: `✓ ${r.text}` }),
      h('button', { type: 'button', class: 'link-btn', 'data-act': 'rv-undo', text: 'Undo', onclick: async () => {
        st.res.delete(id);
        await r.undo();
        show();
      } }));
  }
  async function decideRow(id, changes, undo, text) {
    await commit(changes, { render: false });
    st.res.set(id, { text, undo: () => commit(undo, { render: false }) });
    show();
  }

  const empty = (title, text) => h('div', { class: 'rv-card rv-empty' }, h('h2', { class: 'rv-title', text: title }), text && h('p', { class: 'rv-lead', text }));

  const RENDER = {
    catchup() {
      const total = st.groups.reduce((n, g) => n + g.items.length, 0);
      const rows = st.groups.map((g) => {
        const set = (choice) => async () => { await catchupChoice(g, choice); show(); };
        return h('section', { class: 'rv-group', 'data-list': g.list?.id, 'data-c': ctx.colorOf(g.list) },
          h('h3', null, h('span', { class: 'rv-dot' }), `${g.list?.id === S.tasksId ? 'Single tasks' : g.list?.name || ''} `, h('small', { text: `${g.items.length} untouched` })),
          h('p', { class: 'rv-sample', text: g.items.slice(0, 3).map((i) => i.text).join(' · ') + (g.items.length > 3 ? ' …' : '') }),
          g.choice
            ? h('p', { class: 'rv-picked', 'data-choice': g.choice },
              g.choice === 'later' ? `Moved ${g.items.length} to Someday` : `Kept ${g.items.length}`,
              ' ', h('button', { type: 'button', class: 'link-btn', 'data-act': 'catchup-undo', text: 'Undo', onclick: set(null) }))
            : h('div', { class: 'rv-row' },
              h('button', { type: 'button', class: 'btn', 'data-act': 'catchup-later', text: 'Move all to Someday', onclick: set('later') }),
              h('button', { type: 'button', class: 'btn', 'data-act': 'catchup-keep', text: 'Keep all', onclick: set('keep') })));
      });
      const node = h('article', { class: 'rv-card rv-catchup' },
        h('h2', { class: 'rv-title', text: `${plural(total, 'task', 'tasks')} untouched for ${STALE_DAYS} days or more` }),
        h('p', { class: 'rv-lead', text: 'It has been a while since the last review. Sort them by list first: park a list in Someday or keep it. The other steps come after.' }),
        ...rows);
      return { node, actions: [{ id: 'rv-next', label: 'Continue', hint: '⏎', keys: ['Enter'], primary: true, run: next }, backAction()] };
    },

    inbox() {
      const n = ctx.inboxCount();
      if (!n) return { node: empty('Inbox is empty ✓', 'Nothing new is hiding there.'), actions: [nextAction(), backAction()] };
      const node = h('article', { class: 'rv-card rv-inbox' },
        h('h2', { class: 'rv-title', text: `${plural(n, 'item', 'items')} in the Inbox` }),
        h('p', { class: 'rv-lead', text: 'Clarify them first, so nothing new hides there during the review. Clarify comes back here when you are done.' }));
      return { node, actions: [
        { id: 'rv-clarify', label: 'Clarify now', hint: '⏎', keys: ['Enter'], primary: true, run: () => ctx.openClarify() },
        { id: 'rv-next', label: 'Skip', run: next },
        backAction(),
      ] };
    },

    projects() {
      const p = liveProject();
      const len = st.projIds.length;
      if (!p) {
        return { node: len ? empty(`All ${plural(len, 'project', 'projects')} reviewed ✓`) : empty('No projects', 'Anything with more than one step is a project.'),
          actions: [nextAction(), backAction()] };
      }
      const steps = proj.steps(p);
      const openSteps = steps.filter((k) => !k.done);
      const nx = proj.nextActions(p);
      const done = steps.length - openSteps.length;
      const area = ctx.areaName(p.area);
      const lbl = (k) => (stateOf(k) === 'waiting' ? `waiting${k.waiting_for ? ` for ${k.waiting_for}` : ''}` : stateOf(k) === 'later' ? 'someday' : '');
      const SHOWN = 8;
      const node = h('article', { class: `rv-card rv-proj${nx.length ? '' : ' stuck'}`, 'data-id': p.id, 'data-c': ctx.colorOf(S.lists.get(p.list_id)) },
        h('p', { class: 'rv-cat', text: `Project ${st.pi + 1} of ${len}` }),
        h('h2', { class: 'rv-title' }, proj.name(p), area && h('span', { class: 'apill', text: area })),
        p.goal && h('p', { class: 'rv-goal', text: `Goal: ${p.goal}` }),
        openSteps.length ? h('ul', { class: 'rv-steplist' }, openSteps.slice(0, SHOWN).map((k) => h('li', { class: nx.includes(k) ? 'nx' : '' },
          nx.includes(k) && h('span', { class: 'arrow', text: '→' }), h('span', { text: k.text }), lbl(k) && h('small', { text: lbl(k) }))),
        openSteps.length > SHOWN && h('li', { class: 'more', text: `and ${openSteps.length - SHOWN} more` })) : null,
        h('p', { class: 'rv-sub', text: `${done}/${steps.length} steps done${S.focusOn && proj.inFocus(p) ? ' · ★ in Focus' : ''}` }),
        !nx.length && h('p', { class: 'stuckmsg', text: 'No next action.' }),
        !nx.length && h('label', { class: 'field rv-addfield' }, 'What is the very next step?',
          h('input', { class: 'rv-addnext', name: 'rv-next-step', autocomplete: 'off', maxlength: 10000, placeholder: 'Add it here ⏎', 'data-pid': p.id })),
        h('p', { class: 'rv-msg', role: 'status' }));
      return { node, actions: [
        { id: 'rv-keep', label: 'Looks good', hint: '⏎', keys: ['Enter'], primary: true, run: () => decideProject(p, 'keep') },
        { id: 'rv-open', label: 'Open to edit', hint: 'o', keys: ['o'], run: () => openProject(p) },
        { id: 'rv-psomeday', label: 'Move to Someday', hint: 's', keys: ['s'], run: () => decideProject(p, 'someday') },
        { id: 'rv-pdone', label: 'Project done', hint: 'x', keys: ['x'], run: () => decideProject(p, 'done') },
        backAction(),
      ] };
    },

    waiting() {
      const rows = st.wait.map((id) => S.items.get(id)).filter((i) => i && !i.deleted && (st.res.has(i.id) || (!i.done && stateOf(i) === 'waiting')));
      if (!rows.length) return { node: empty('Nobody to wait for ✓'), actions: [nextAction(), backAction()] };
      const today = ctx.dayYmd(0);
      const node = h('article', { class: 'rv-card rv-wait' },
        h('h2', { class: 'rv-title', text: 'Anyone to chase?' }),
        h('p', { class: 'rv-lead', text: 'Got it: it arrived, so the task is done. Chased: you asked again; follow up in a week.' }),
        h('ul', { class: 'rv-rows' }, rows.map((i) => {
          const p = parentOf(i);
          const late = i.state_date && i.state_date <= today;
          const meta = [p && `◧ ${proj.name(p)}`, `Waiting for ${i.waiting_for || 'someone'}`, i.state_date && `follow up ${fmt(i.state_date)}${i.state_date < today ? ' (late)' : ''}`].filter(Boolean).join(' · ');
          return h('li', { class: `rv-row-i${late ? ' due' : ''}`, 'data-id': i.id, 'data-c': ctx.colorOf(S.lists.get(i.list_id)) },
            h('div', { class: 'rv-row-t' }, h('b', { text: i.text }), h('small', { text: meta })),
            st.res.has(i.id) ? doneRow(i.id) : h('div', { class: 'rv-seg' },
              h('button', { type: 'button', class: 'rv-mini', 'data-act': 'wait-got', text: 'Got it', onclick: () => gotIt(i) }),
              h('button', { type: 'button', class: 'rv-mini', 'data-act': 'wait-chase', text: 'Chased: +1 week', onclick: () => chased(i) })));
        })));
      return { node, actions: [nextAction(), backAction()] };
    },

    someday() {
      const rows = st.some.map((id) => S.items.get(id)).filter((i) => i && !i.deleted && !i.done && (st.res.has(i.id) || isSomeday(i)));
      if (!rows.length) return { node: empty('Nothing in Someday', 'Ideas and maybes you park in Someday show here once a week.'), actions: [nextAction(), backAction()] };
      const node = h('article', { class: 'rv-card rv-someday' },
        h('h2', { class: 'rv-title', text: 'A quick scan. Anything that matters now?' }),
        h('p', { class: 'rv-lead', text: 'Someday tasks, project steps and whole projects. Leave them parked, or make one active again.' }),
        h('ul', { class: 'rv-rows' }, rows.map((i) => {
          const isP = proj.isProject(i);
          const p = parentOf(i);
          const area = ctx.areaName((p || i).area);
          return h('li', { class: 'rv-row-i', 'data-id': i.id, 'data-c': ctx.colorOf(S.lists.get(i.list_id)) },
            h('div', { class: 'rv-row-t' }, h('b', { text: isP ? `◧ ${proj.name(i)}` : i.text }),
              h('small', { text: [isP ? 'Project' : p ? `◧ ${proj.name(p)}` : listName(i), area].filter(Boolean).join(' · ') })),
            st.res.has(i.id) ? doneRow(i.id) : h('div', { class: 'rv-seg' },
              h('button', { type: 'button', class: 'rv-mini', 'data-act': 'some-active', text: isP ? 'Make active' : 'Make it To do', onclick: () => activate(i) })));
        })));
      return { node, actions: [nextAction(), backAction()] };
    },

    focus() {
      const limit = S.focusLimit;
      const n = ctx.focusItems().length;
      const full = limit > 0 && n >= limit;
      const rows = st.focus.map((r) => ({ ...r, i: S.items.get(r.id) })).filter((r) => r.i && !r.i.deleted && !r.i.done && stateOf(r.i) === 'normal');
      const shown = st.focusAll ? rows : rows.slice(0, PICK_SHOWN);
      const today = ctx.dayYmd(0);
      const node = h('article', { class: 'rv-card rv-pick' },
        h('h2', { class: 'rv-title', text: limit > 0 ? `Pick what you commit to this week: ${n} of ${limit}` : `Pick what you commit to this week: ${n} in Focus` }),
        h('p', { class: 'rv-lead', text: 'Tap a next action to star it or take the star off. Focus is your short list for the coming week.' }),
        h('p', { class: 'rv-msg', role: 'status' }),
        rows.length ? h('ul', { class: 'rv-rows rv-picklist' }, shown.map((r) => {
          const on = starred(r);
          const p = r.pid && S.items.get(r.pid);
          const meta = [p ? `◧ ${proj.name(p)}` : listName(r.i), r.i.due && (r.i.due < today ? `late ${fmt(r.i.due)}` : fmt(r.i.due)), ctx.areaName((p || r.i).area)].filter(Boolean).join(' · ');
          return h('li', { 'data-c': ctx.colorOf(S.lists.get(r.i.list_id)) }, h('button', { type: 'button', class: 'rv-pickrow', 'data-id': r.id, 'aria-pressed': String(on),
            'aria-disabled': String(!on && full), onclick: () => toggleStar(r) },
          h('b', { class: 'rv-star', 'aria-hidden': 'true', text: on ? '★' : '☆' }),
          h('span', { class: 'rv-row-t' }, h('b', { text: proj.isProject(r.i) ? `◧ ${proj.name(r.i)}` : r.i.text }), h('small', { text: meta }))));
        })) : h('p', { class: 'rv-lead', text: 'No next actions. Clarify the Inbox or give a project its next step.' }),
        !st.focusAll && rows.length > PICK_SHOWN && h('button', { type: 'button', class: 'btn', 'data-act': 'pick-all', text: `Show all ${rows.length}`,
          onclick: () => { st.focusAll = true; show(); } }));
      return { node, actions: [nextAction(), backAction()] };
    },
  };

  // ----- decisions -----
  /** A project card: Looks good, Move to Someday or Project done; each moves on to the next card, Back undoes it. */
  async function decideProject(p, kind) {
    const wasFocus = [p.id, ...proj.steps(p).map((k) => k.id)].filter((id) => S.focus.has(id));
    let undo = null;
    if (kind === 'someday') {
      await commit([{ entity: 'item', id: p.id, fields: { state: 'later', waiting_for: null, state_date: null } }], { render: false });
      undo = () => commit([{ entity: 'item', id: p.id, fields: ctx.stateFields(p) }, ...ctx.focusChanges(wasFocus, true)], { render: false });
      ctx.toast(`"${clip(proj.name(p), 40)}" moved to Someday`);
    } else if (kind === 'done') {
      const ts = ctx.nextTs();
      const ids = [p.id, ...proj.steps(p).filter((k) => !k.done).map((k) => k.id)];
      await commit(ids.map((id) => ({ entity: 'item', id, fields: { done: true, done_at: ts } })), { render: false, ts });
      undo = () => commit([...ids.map((id) => ({ entity: 'item', id, fields: { done: false, done_at: null } })), ...ctx.focusChanges(wasFocus, true)], { render: false });
      ctx.toast(`"${clip(proj.name(p), 40)}" done`);
    }
    st.hist.push({ pi: st.pi, undo });
    st.pi++;
    show();
  }

  /** The card's input: a new To do step at the end of the project; with no other To do step it is the next action. */
  async function addNext(p, text) {
    text = text.trim();
    if (!text) return;
    const id = ctx.uuid();
    const ts = ctx.nextTs();
    const base = { id, list_id: p.list_id, text, store: null, tags: null, notes: '', done: false, done_at: null, due: null,
      remind_at: null, repeat: null, parent_id: p.id, position: ts, deleted: false, created_by: S.user?.id ?? null, created_at: ts };
    await commit([{ entity: 'item', id, fields: { list_id: p.list_id, text, parent_id: p.id }, base }], { render: false, ts });
    st.msg = '';
    show();
    ctx.toast(`Next action added to "${clip(proj.name(p), 40)}"`);
  }

  function gotIt(i) {
    const ts = ctx.nextTs();
    const adv = ctx.advanceFields(i);
    if (adv) {  // a repeating task moves on to its next date
      return decideRow(i.id, [{ entity: 'item', id: i.id, fields: { ...adv, state: 'normal', waiting_for: null, state_date: null } }],
        [{ entity: 'item', id: i.id, fields: { due: i.due || null, ...('remind_at' in adv ? { remind_at: i.remind_at || null } : {}), ...ctx.stateFields(i) } }], 'Done, next time set');
    }
    return decideRow(i.id, [{ entity: 'item', id: i.id, fields: { done: true, done_at: ts } }], [{ entity: 'item', id: i.id, fields: { done: false, done_at: null } }], 'Done');
  }

  function chased(i) {
    const date = ctx.dayYmd(7);
    return decideRow(i.id, [{ entity: 'item', id: i.id, fields: { state_date: date } }], [{ entity: 'item', id: i.id, fields: { state_date: i.state_date ?? null } }],
      `Follow up ${fmt(date)}`);
  }

  function activate(i) {
    const isP = proj.isProject(i);
    return decideRow(i.id, [{ entity: 'item', id: i.id, fields: { state: 'normal', waiting_for: null, state_date: null } }],
      [{ entity: 'item', id: i.id, fields: ctx.stateFields(i) }], isP ? 'Active again' : 'Now To do');
  }

  /** A Focus row is starred when it is in Focus itself, or it is the first next action of a project in Focus. */
  function starred(r) {
    if (S.focus.has(r.id)) return true;
    const p = r.pid && S.items.get(r.pid);
    return !!p && S.focus.has(p.id) && proj.nextActions(p)[0]?.id === r.id;
  }

  /** Star a single task itself; a project's first next action stars the project (Focus moves on with it), any other next action stars the step. */
  async function toggleStar(r) {
    const p = r.pid && S.items.get(r.pid);
    const first = !!p && proj.nextActions(p)[0]?.id === r.id;
    if (starred(r)) {
      const ids = [r.id, ...(first && S.focus.has(p.id) ? [p.id] : [])].filter((id) => S.focus.has(id));
      await commit(ctx.focusChanges(ids, false), { render: false });
    } else {
      const limit = S.focusLimit;
      if (limit > 0 && ctx.focusItems().length >= limit) { st.msg = `Focus is full (${limit}). Take a star off first.`; show(); return; }
      await commit(ctx.focusChanges([first ? p.id : r.id], true), { render: false });
    }
    show();
  }

  /** Catch-up: one list's stale tasks go to Someday or stay as they are (re-stamped). `null` takes the choice back. */
  async function catchupChoice(g, choice) {
    if (g.choice === 'later') await commit(g.items.map((i) => ({ entity: 'item', id: i.id, fields: ctx.stateFields(i) })), { render: false });
    if (choice === 'later') await commit(g.items.map((i) => ({ entity: 'item', id: i.id, fields: { state: 'later', waiting_for: null, state_date: null } })), { render: false });
    else if (choice === 'keep') await commit(g.items.map((i) => ({ entity: 'item', id: i.id, fields: { state: 'normal' } })), { render: false });
    g.choice = choice;
  }

  // Keys: Enter does the main thing of the step, u or Backspace goes back; on a project card o, s and x.
  // Plain letters only; Enter and Space keep native button behaviour on a focused control.
  document.addEventListener('keydown', (e) => {
    if (!st || !dlg().open || e.defaultPrevented || e.isComposing || e.ctrlKey || e.metaKey || e.altKey) return;
    if ($('#dlg-clarify')?.open || $('#dlg-lists')?.open) return;  // a sheet over the review has the keys
    const a = document.activeElement;
    if (a?.closest?.('dialog') !== dlg() && a !== document.body) return;
    if (a && a.matches('input, textarea, select, [contenteditable]')) return;
    if ((e.key === 'Enter' || e.key === ' ') && a && a !== dlg() && a.matches('button, a')) return;
    const act = st.keys?.[e.key];
    if (!act || act.disabled) return;
    e.preventDefault();
    trigger(act);
  });

  // The next-step input on a project card: Enter adds the step.
  dlg().addEventListener('keydown', (e) => {
    const input = e.target.closest?.('.rv-addnext');
    if (!input || e.key !== 'Enter' || e.isComposing) return;
    e.preventDefault();
    const p = S.items.get(input.dataset.pid);
    if (p && input.value.trim()) addNext(p, input.value);
  });

  dlg().addEventListener('close', () => { if (!st?.paused) st = null; paintBadge(); });

  // ----- settings form -----
  function settingsForm() {
    const rv = { ...REVIEW_DEFAULT, ...S.review };
    const on = h('input', { type: 'checkbox', name: 'review-on', checked: rv.review_enabled, 'aria-label': 'Weekly review' });
    const day = h('select', { name: 'review-day', 'aria-label': 'Review day' }, DAY_NAMES.map((n, k) => h('option', { value: String(k), text: n, selected: k === rv.review_day })));
    const time = h('input', { type: 'time', name: 'review-time', value: rv.review_time, required: true, 'aria-label': 'Review time' });
    const msg = h('p', { class: 'hint-txt', 'data-msg': 'review', role: 'status' });
    const last = S.review?.last_review_at;
    msg.textContent = last ? `Last review: ${new Date(last).toLocaleDateString(undefined, { weekday: 'long', day: 'numeric', month: 'long' })}.` : 'No review done yet.';
    const form = h('form', { class: 'email-form', 'data-form': 'review' },
      h('label', { class: 'field check' }, on, ' Use the weekly review (reminder and menu entry)'),
      h('label', { class: 'field' }, 'Day', day), h('label', { class: 'field' }, 'Time (your local time)', time),
      h('button', { type: 'submit', class: 'btn primary', text: 'Save' }), msg,
      h('button', { type: 'button', class: 'btn', 'data-act': 'review-start', text: 'Start a review now', onclick: () => { ctx.closeMenus(); open(); } }));
    form.addEventListener('submit', async (e) => {
      e.preventDefault();
      if (!/^\d\d:\d\d$/.test(time.value)) { msg.textContent = 'Enter a time.'; return; }
      await save({ review_enabled: on.checked, review_day: Number(day.value), review_time: time.value, review_snoozed_until: null });
      msg.textContent = on.checked ? `Saved. The review is due on ${DAY_NAMES[Number(day.value)]} at ${time.value}.` : 'Saved. The weekly review is off and hidden from the menu.';
    });
    return form;
  }

  const summary = () => {
    const rv = S.review;
    return !rv ? '' : rv.review_enabled ? `${DAY_NAMES[rv.review_day].slice(0, 3)} ${rv.review_time}` : 'Off';
  };

  return { open, check, paintBadge, settingsForm, summary, save, afterClarify };
}
