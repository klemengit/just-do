// Clarify (one inbox item at a time) and the one-time lists wizard.
// Clarified own work goes to the user's private "Tasks" list (the server creates it on first use,
// POST /api/me/tasks, so two devices never make two). Every decision is an ordinary commit, so it syncs
// like any edit. Both run in the full-screen #dlg-clarify, which keeps the app's list keys (1 to 9 jump
// to a list) out of the way: here 1 to 7 pick "What is it?", Enter confirms.

/** The areas until the first sync brings the user setting `areas`. */
export const DEFAULT_AREAS = [{ key: 'work', name: 'Work' }, { key: 'personal', name: 'Personal' }];

/** "What is it?": key, label, hint. The order is the key: 1 to 7. */
export const KINDS = [
  ['now', 'Do it now', 'Under 2 minutes: do it and tick it off'],
  ['task', 'Task', 'A single task on its own'],
  ['step', 'Part of a project', 'A step in a project you have'],
  ['newproject', 'New project', 'Needs more than one step'],
  ['list', 'Put in a list', 'A shared list: shopping, family, the agent'],
  ['reference', 'Reference', 'Not a task: keep it as a note'],
  ['trash', 'Trash', 'Not needed'],
];
const STATES = [['focus', '★ Focus'], ['normal', 'To do'], ['waiting', 'Waiting for…'], ['later', 'Someday']];
const STATE_HINT = {
  focus: 'Do it this week: it shows at the top of Focus and Today.',
  normal: 'A normal task: it shows in Next actions.',
  waiting: 'Someone else does it: it shows in Waiting and comes back to Today on the follow-up date.',  // without Today: "... and shows first in Next" (stateHint)
  later: 'Not now: out of sight until the weekly review.',
};
// Values of fields an old record may lack, for Undo (the server refuses null for these).
/** The hint under the state chips, worded for the screens the user has switched on. */
const stateHint = (k, S) => (k === 'waiting' && !S.todayOn ? 'Someone else does it: it shows in Waiting, and first in Next on the follow-up date.' : STATE_HINT[k]);
const UNDO_DEFAULT = { kind: 'task', state: 'normal', done: false, deleted: false, parallel: false };
/** The project chip "+ New project…" in "Part of a project": the item becomes the first step of a project made on Done. */
const NEW_PROJECT = '__new';
const STEP_HINT = 'A normal step. As the first To do step of the project it is the next action.';

export function initClarify(ctx) {
  const { $, h, fill, S, icon, commit, api, kvSet, proj, stateOf, taskItem, parentOf, clip, plural } = ctx;
  const dlg = () => $('#dlg-clarify');
  let st = null;  // the running pass: { mode: 'clarify' | 'wizard', ... }
  const areas = () => ctx.areaList();
  const contexts = () => (ctx.hasContexts() ? ctx.contextList() : []);
  const areaName = (k) => areas().find((a) => a.key === k)?.name || k;

  // ---------- the Tasks list ----------
  const tasksList = () => { const l = S.tasksId && S.lists.get(S.tasksId); return l && !l.deleted ? l : null; };
  /** The Tasks list id; asks the server to create it the first time. Null when offline and not there yet. */
  async function ensureTasks() {
    if (tasksList()) return S.tasksId;
    try {
      const l = await api('api/me/tasks', { method: 'POST' });
      await ctx.putList(l);
      S.tasksId = l.id;
      await kvSet('tasks_id', l.id);
      return l.id;
    } catch {
      return null;
    }
  }

  // ---------- what is in the Inbox ----------
  const inboxId = () => ctx.inbox()?.id;
  /** Captured items not clarified yet: open top-level items of the Inbox, oldest first. */
  const inboxItems = () => [...S.items.values()].filter((i) => i.list_id === inboxId() && !i.deleted && !i.done && !parentOf(i))
    .sort((a, b) => a.position - b.position || a.created_at - b.created_at);
  const kidsOf = (i) => ctx.kidsMap().get(i.id) || [];

  /** The bar above the Inbox: "Clarify (n)". Null when there is nothing to clarify. */
  function inboxBar() {
    const n = inboxItems().length;
    if (!n || S.style === 'simple') return null;
    return h('div', { class: 'cl-bar', 'data-k': 'clarify-bar' },
      h('button', { type: 'button', class: 'btn primary cl-start', 'data-act': 'clarify', text: `Clarify (${n})` }),
      h('span', { class: 'hint-txt', text: 'Decide what each item is, one at a time.' }));
  }

  // ---------- opening ----------
  /** Start Clarify; the first time (per user) the lists wizard comes first. */
  async function open() {
    if (dlg().open) return;
    ensureTasks();  // start creating the list now; confirm waits for it
    askSuggestions();
    if (S.listsWizardAt == null && wizardLists().length) { openWizard({ then: 'clarify' }); return; }
    startClarify();
  }

  function startClarify() {
    const queue = inboxItems().map((i) => i.id);
    if (!queue.length) { if (dlg().open) dlg().close(); ctx.toast('Inbox zero: nothing to clarify.'); ctx.afterClarify?.(0); return; }
    st = { mode: 'clarify', queue, done: 0, draft: null, last: null };
    st.draft = draftFor(S.items.get(queue[0]));
    show(true);
  }

  function skeleton(label) {
    return h('div', { class: 'rv cl' },
      h('header', { class: 'rv-top' },
        h('button', { type: 'button', class: 'rv-x', 'data-act': 'clarify-close', 'aria-label': `Close ${label}`, onclick: () => dlg().close() }, icon('left')),
        h('div', { class: 'rv-prog', role: 'progressbar', 'aria-label': `${label} progress`, 'aria-valuemin': '0', 'aria-valuemax': '100' }, h('i')),
        h('span', { class: 'rv-count', 'aria-live': 'polite' })),
      h('div', { class: 'cl-last', role: 'status' }),
      h('div', { class: 'rv-stage' }),
      h('footer', { class: 'cl-actions' }));
  }

  function progress(n, total, text) {
    const p = dlg().querySelector('.rv-prog');
    const pct = total ? Math.round((n / total) * 100) : 100;
    p.setAttribute('aria-valuenow', String(pct));
    p.querySelector('i').style.width = `${pct}%`;
    dlg().querySelector('.rv-count').textContent = text;
  }

  // ---------- Clarify ----------
  /**
   * The editable choice for one item, preset from its suggestion when it has one:
   * {kind, text, state, who, area, project_id, first, name, goal, next, list_id, why, by, at}. A suggested
   * project, list or area that is gone is left out; a suggested kind that cannot be picked falls back.
   */
  function draftFor(it, s = it?.suggestion || {}) {
    const kids = it ? kidsOf(it) : [];
    const can = { step: kids.length === 0, reference: kids.length === 0, now: !kids.some((k) => !k.done), list: targetLists().length > 0 };
    if (!KINDS.some(([k]) => k === s.kind) || can[s.kind] === false) s = {};
    const project = liveProjects().some((p) => p.id === s.project_id) ? s.project_id : null;
    const list = targetLists().some((l) => l.id === s.list_id) ? s.list_id : null;
    if ((s.kind === 'step' && !project) || (s.kind === 'list' && !list)) s = {};
    const area = areas().some((a) => a.key === s.area) ? s.area : '';
    const state = (s.state === 'focus' && S.focusOn) || s.state === 'waiting' || s.state === 'waiting' || s.state === 'later' ? s.state : 'normal';
    return {
      kind: s.kind || (proj.isProject(it) ? 'newproject' : 'task'), text: s.text || it.text, state, who: s.who || it.waiting_for || '',
      follow: it.state_date || ctx.dayYmd(7), area: area || it.area || ctx.scopeArea() || '', context: contexts().some((c) => c.key === it.context) ? it.context : '', project, first: !!s.first || state === 'focus',
      name: s.name || it.name || it.text.slice(0, 200), goal: s.goal || it.goal || '', next: s.next || '', focus: state === 'focus', pname: '', pgoal: '',
      list, suggested: s.kind || null, sugg: s.kind ? { ...s, project_id: project, list_id: list, area } : null, sugAt: it?.suggestion?.at ?? null,
    };
  }

  /** Ask an agent for suggestions on the inbox items that have none. Quiet: offline, a public
   * connection (the route is tailnet only) or no paired laptop just means Clarify works without them. */
  function askSuggestions() {
    if (!navigator.onLine || !inboxItems().some((i) => !i.suggestion)) return;
    api('api/agent/suggest', { method: 'POST' }).catch(() => {});
  }

  /** After a sync: a suggestion that arrived for the item on screen fills the choice, unless the user
   * already changed something there. */
  function refresh() {
    if (st?.mode !== 'clarify' || !dlg().open || !st.draft) return;
    const it = current();
    if (!it || st.shown !== it.id) { show(); return; }  // handled elsewhere meanwhile: the next one, or the end
    if ((it.suggestion?.at ?? null) === st.draft.sugAt || st.draft.touched) return;
    st.draft = draftFor(it);
    show();
  }

  const current = () => {
    while (st.queue.length) {
      const it = S.items.get(st.queue[0]);
      if (it && !it.deleted && !it.done && it.list_id === inboxId()) return it;
      st.queue.shift();  // handled elsewhere meanwhile (another device, the agent)
      st.draft = st.queue.length ? draftFor(S.items.get(st.queue[0])) : null;
    }
    return null;
  };

  /** Shared lists for "Put in a list": every list except the Inbox and the Tasks list. */
  const targetLists = () => ctx.visibleLists().filter((l) => l.id !== inboxId() && l.id !== S.tasksId);
  const liveProjects = () => proj.projects().filter((p) => p.list_id !== inboxId());

  function show(first) {
    const it = current();
    if (!it) { finishClarify(); return; }
    const d = st.draft;
    if (first || !dlg().open || st.mode !== dlg()._mode) {
      dlg()._mode = 'clarify';
      ctx.openSheet('#dlg-clarify', (b) => fill(b, skeleton('Clarify')));
    }
    const total = st.done + st.queue.length;
    progress(st.done, total, `${st.done + 1} of ${total}`);
    paintLast();
    const kids = kidsOf(it);
    const notFor = { step: kids.length > 0, reference: kids.length > 0, now: kids.some((k) => !k.done) };
    const stage = dlg().querySelector('.rv-stage');
    // Keep the keyboard focus on the same field or choice across the redraw.
    const fa = document.activeElement?.closest?.('.rv-stage') ? document.activeElement : null;
    const keepFocus = fa && (fa.id ? `#${fa.id}` : ['kind', 'state', 'area', 'ctx', 'proj', 'list', 'first', 'pfocus']
      .map((k) => (fa.dataset[k] != null ? `[data-${k}="${fa.dataset[k]}"]` : '')).find(Boolean));
    fill(stage,
      h('h1', { class: 'cl-h', text: 'Clarify' }),
      h('div', { class: 'rv-card cl-item', 'data-id': it.id },
        h('div', { class: 'cl-t', text: it.text }),
        it.notes && h('div', { class: 'cl-notes', text: it.notes }),
        (it.due || kids.length > 0) && h('div', { class: 'cl-meta' }, [it.due && `Due ${ctx.dueInfo(it.due)[0]}`, kids.length && plural(kids.length, 'step', 'steps')].filter(Boolean).join(' · '))),
      h('div', { class: 'cl-q', text: '1. What is it?' }),
      h('div', { class: 'cl-opts', role: 'group', 'aria-label': 'What is it?' }, KINDS.map(([k, t, sub], n) =>
        h('button', { type: 'button', class: `cl-opt${d.kind === k ? ' sel' : ''}${d.suggested === k ? ' sugg' : ''}`, 'data-kind': k, 'aria-pressed': String(d.kind === k),
          disabled: notFor[k] || (k === 'list' && !targetLists().length) },
        h('kbd', { text: String(n + 1) }), h('b', { text: t }), h('span', { text: sub }),
        d.suggested === k && h('span', { class: 'cl-sugg', text: 'suggested' })))),
      d.sugg && h('p', { class: 'cl-why', 'data-k': 'why' }, h('b', { text: d.sugg.by === 'claude' ? 'Suggested by Claude' : 'Suggested' }),
        d.sugg.why ? `: ${d.sugg.why}` : '.'),
      detail(it, d));
    markSuggested(stage, d);
    const foot = dlg().querySelector('.cl-actions');
    fill(foot,
      h('button', { type: 'button', class: 'btn primary', 'data-act': 'cl-confirm' }, 'Done, next item', h('kbd', { text: '⏎' })),
      h('button', { type: 'button', class: 'btn', 'data-act': 'cl-skip', text: 'Skip for now' }));
    // The item card sticks to the top of the stage (style.css): a field focused below scrolls clear of it.
    stage.style.scrollPaddingTop = `${(stage.querySelector('.cl-item')?.offsetHeight || 0) + 12}px`;
    if (st.shown !== it.id) { st.shown = it.id; stage.scrollTop = 0; }  // a new item starts at the top
    if (st.focusNew) { st.focusNew = false; stage.querySelector('#cl-pname')?.focus({ preventScroll: true }); }
    else if (keepFocus) stage.querySelector(keepFocus)?.focus({ preventScroll: true });
    else if (first) dlg().focus({ preventScroll: true });
  }

  /** Ring the chips and fields that still hold the suggested value (only under the suggested kind). */
  function markSuggested(stage, d) {
    const sg = d.sugg;
    if (!sg || d.kind !== sg.kind) return;
    const at = (k, v) => v && `[data-${k}="${CSS.escape(v)}"]`;
    const sel = [at('state', sg.state), at('area', sg.area), at('proj', sg.project_id), at('list', sg.list_id), sg.first && '[data-first]', sg.state === 'focus' && sg.kind === 'newproject' && '[data-pfocus]'].filter(Boolean);
    for (const q of sel) for (const e of stage.querySelectorAll(`.cl-detail ${q}`)) { e.classList.add('sugg'); e.title = 'Suggested'; }
    for (const [id, k] of [['cl-text', 'text'], ['cl-who', 'who'], ['cl-name', 'name'], ['cl-goal', 'goal'], ['cl-next', 'next']]) {
      const e = stage.querySelector(`#${id}`);
      if (e && sg[k] && e.value === sg[k]) e.classList.add('sugg');
    }
  }

  const field = (label, id, value, attrs = {}) => h('label', { class: 'field cl-field' }, label,
    h('input', { id, name: id, value: value ?? '', autocomplete: 'off', ...attrs }));
  const chip = (on, data, text, extra = {}) => h('button', { type: 'button', class: 'chip', 'aria-pressed': String(!!on), ...data, ...extra, text });

  function areaBlock(d) {
    if (!areas().length) return '';  // the user removed all areas (append adds nothing for '')
    return h('div', { class: 'cl-field' }, h('span', { class: 'cl-lbl', text: 'Area (optional)' }),
      h('div', { class: 'cl-chips', role: 'group', 'aria-label': 'Area' }, areas().map((a) => chip(d.area === a.key, { 'data-area': a.key }, a.name))));
  }

  function contextBlock(d) {
    if (!contexts().length) return '';
    return h('div', { class: 'cl-field' }, h('span', { class: 'cl-lbl', text: 'Context (optional)' }),
      h('div', { class: 'cl-chips', role: 'group', 'aria-label': 'Context' }, contexts().map((c) => chip(d.context === c.key, { 'data-ctx': c.key }, c.name))));
  }

  function stateBlock(d, n, step) {
    const full = S.focusLimit > 0 && ctx.focusItems().length >= S.focusLimit;
    return [
      h('div', { class: 'cl-q', text: `${n}. State` }),
      h('div', { class: 'cl-chips', role: 'group', 'aria-label': 'State' }, STATES.filter(([k]) => k !== 'focus' || S.focusOn).map(([k, t]) =>
        chip(d.state === k, { 'data-state': k }, t, k === 'focus' && full && d.state !== 'focus' ? { disabled: true, title: 'Focus is full' } : {}))),
      d.state === 'waiting' && h('div', { class: 'cl-pair' },
        field('Waiting for whom?', 'cl-who', d.who, { placeholder: 'Name', maxlength: 200 }),
        field('Follow up on', 'cl-follow', d.follow, { type: 'date' })),
      h('p', { class: 'hint-txt cl-hint', text: full && d.state !== 'focus' ? `${stateHint(d.state, S)} Focus is full (${S.focusLimit} of ${S.focusLimit}).`
        : step && d.state === 'normal' ? STEP_HINT : stateHint(d.state, S) }),
    ];
  }

  function detail(it, d) {
    const box = h('div', { class: 'cl-detail' });
    if (d.kind === 'task') {
      box.append(h('div', { class: 'cl-q', text: '2. What exactly is it?' }), field('Task', 'cl-text', d.text, { maxlength: 10000 }),
        ...stateBlock(d, 3).filter(Boolean), areaBlock(d), contextBlock(d));
    } else if (d.kind === 'step') {
      const ps = liveProjects();
      if (d.project !== NEW_PROJECT && !ps.some((p) => p.id === d.project)) d.project = ps[0]?.id || NEW_PROJECT;
      const isNew = d.project === NEW_PROJECT;
      box.append(h('div', { class: 'cl-q', text: '2. Which project?' }),
        h('div', { class: 'cl-chips', role: 'group', 'aria-label': 'Project' }, ps.map((p) => chip(d.project === p.id, { 'data-proj': p.id }, `◧ ${proj.name(p)}`)),
          chip(isNew, { 'data-proj': NEW_PROJECT }, '+ New project…')),
        isNew && field('Name of the new project', 'cl-pname', d.pname, { maxlength: 200, placeholder: 'Name' }),
        isNew && field('Goal (optional)', 'cl-pgoal', d.pgoal, { maxlength: 2000, placeholder: 'What does "done" look like?' }),
        h('div', { class: 'cl-q', text: '3. What exactly is the step?' }), field('Step', 'cl-text', d.text, { maxlength: 10000 }),
        ...stateBlock(d, 4, true).filter(Boolean), contextBlock(d));
      if (d.project && !isNew && (d.state === 'normal' || d.state === 'focus')) {
        box.append(h('div', { class: 'cl-chips' }, chip(d.first, { 'data-first': '1' }, "Make it the project's next action")),
          h('p', { class: 'hint-txt cl-hint', text: d.first ? 'It goes first in the project.' : 'It goes at the end of the project’s steps.' }));
      }
    } else if (d.kind === 'newproject') {
      const hasSteps = kidsOf(it).length > 0;
      box.append(h('div', { class: 'cl-q', text: '2. Name and goal' }),
        field('Name (short, as it shows in lists)', 'cl-name', d.name, { maxlength: 200 }),
        field('Goal: what does "done" look like?', 'cl-goal', d.goal, { maxlength: 2000 }),
        h('div', { class: 'cl-q', text: '3. What is the very next step?' }),
        field(hasSteps ? 'Next action (optional: the project has steps)' : 'Next action (a project always has one)', 'cl-next', d.next, { maxlength: 10000 }),
        S.focusOn && h('div', { class: 'cl-chips' }, chip(d.focus, { 'data-pfocus': '1' }, '★ Put the next action in Focus')),
        areaBlock(d));
    } else if (d.kind === 'list') {
      const ls = targetLists();
      if (!ls.some((l) => l.id === d.list)) d.list = ls[0]?.id || null;
      box.append(h('div', { class: 'cl-q', text: '2. Which list?' }),
        h('div', { class: 'cl-chips', role: 'group', 'aria-label': 'List' }, ls.map((l) => chip(d.list === l.id, { 'data-list': l.id }, l.name))),
        field('As', 'cl-text', d.text, { maxlength: 10000 }));
    } else if (d.kind === 'reference') {
      box.append(h('p', { class: 'hint-txt cl-hint', text: 'Kept in Reference, out of your tasks.' }), areaBlock(d));
    } else if (d.kind === 'now') {
      box.append(h('p', { class: 'hint-txt cl-hint', text: 'Do it now, then confirm: it is ticked off.' }));
    } else if (d.kind === 'trash') {
      box.append(h('p', { class: 'hint-txt cl-hint', text: 'Deleted. It stays in Trash for a while.' }));
    }
    return box;
  }

  /** Copy the text fields into the draft before a redraw or confirm. */
  function readFields() {
    if (!st?.draft) return;
    for (const [id, k] of [['cl-text', 'text'], ['cl-name', 'name'], ['cl-goal', 'goal'], ['cl-next', 'next'], ['cl-who', 'who'], ['cl-follow', 'follow'], ['cl-pname', 'pname'], ['cl-pgoal', 'pgoal']]) {
      const e = document.getElementById(id);
      if (e) st.draft[k] = e.value;
    }
  }

  function pick(kind) {
    const btn = dlg().querySelector(`.cl-opt[data-kind="${kind}"]`);
    if (!btn || btn.disabled) return;
    readFields();
    st.draft.kind = kind;
    st.draft.touched = true;
    show();
  }

  function skip() {
    readFields();
    st.queue.push(st.queue.shift());
    st.draft = draftFor(S.items.get(st.queue[0]));
    st.last = null;
    show();
  }

  const stateFields = (d) => (d.state === 'waiting' ? { state: 'waiting', waiting_for: d.who.trim() || null, state_date: d.follow || null }
    : d.state === 'later' ? { state: 'later', waiting_for: null, state_date: null } : { state: 'normal', waiting_for: null, state_date: null });
  const STATE_SAID = { focus: 'in Focus', normal: 'to do', waiting: 'waiting', later: 'in Someday' };

  /** The commit for the draft: { changes, undo, msg }, or a string saying what is missing. */
  async function plan(it, d) {
    const ts = ctx.nextTs();
    const kids = kidsOf(it);
    const move = (lid) => kids.map((k) => ({ entity: 'item', id: k.id, fields: { list_id: lid } }));
    const text = d.text.trim() || it.text;
    const needTasks = ['task', 'newproject', 'reference'].includes(d.kind) || (d.kind === 'step' && d.project === NEW_PROJECT);
    const T = needTasks ? await ensureTasks() : null;
    if (needTasks && !T) return 'Single tasks could not be set up. Connect to the server once, then try again.';
    if (d.kind === 'now') return { changes: [{ entity: 'item', id: it.id, fields: { done: true, done_at: ts } }], msg: 'Done. Ticked off.' };
    if (d.kind === 'trash') return { changes: [it, ...kids].map((x) => ({ entity: 'item', id: x.id, fields: { deleted: true } })), msg: 'Deleted' };
    if (d.kind === 'reference') {
      return { changes: [{ entity: 'item', id: it.id, fields: { list_id: T, kind: 'reference', area: d.area || null, ...stateFields({ state: 'normal' }) } }], msg: 'To Reference' };
    }
    if (d.kind === 'task') {
      const fields = { list_id: T, text, area: d.area || null, context: d.context || null, ...stateFields(d), ...(it.kind === 'reference' ? { kind: 'task' } : {}) };
      return { changes: [{ entity: 'item', id: it.id, fields }, ...move(T), ...(d.state === 'focus' ? [{ entity: 'focus', id: it.id, fields: { on: true } }] : [])],
        msg: `Task, ${STATE_SAID[d.state]}${d.area ? ` · ${areaName(d.area)}` : ''}` };
    }
    if (d.kind === 'list') {
      const l = S.lists.get(d.list);
      if (!l) return 'Pick a list.';
      return { changes: [{ entity: 'item', id: it.id, fields: { list_id: l.id, text } }, ...move(l.id)], msg: `To ${l.name}` };
    }
    if (d.kind === 'step' && d.project === NEW_PROJECT) {
      const pn = d.pname.trim();
      if (!pn) return 'Name the new project.';
      const np = proj.projectChanges(T, { name: pn, goal: d.pgoal, area: '' });
      const fields = { list_id: T, parent_id: np.id, text, position: ts, ...stateFields(d), ...(it.kind === 'reference' ? { kind: 'task' } : {}) };
      const changes = [...np.changes, { entity: 'item', id: it.id, fields }];
      if (d.state === 'focus') changes.push({ entity: 'focus', id: np.id, fields: { on: true } });
      return { changes, msg: `New project "${clip(pn, 30)}", with this as its first step, ${STATE_SAID[d.state]}` };
    }
    if (d.kind === 'step') {
      const p = S.items.get(d.project);
      if (!p) return 'Pick a project.';
      const first = d.first && (d.state === 'normal' || d.state === 'focus');
      let position = ts;
      if (first) {
        const sts = proj.steps(p);
        const at = sts.findIndex((k) => !k.done);
        if (at >= 0) position = at > 0 ? (sts[at - 1].position + sts[at].position) / 2 : sts[at].position - 1000;
      }
      const fields = { list_id: p.list_id, parent_id: p.id, text, position, context: d.context || null, ...stateFields(d), ...(it.kind === 'reference' ? { kind: 'task' } : {}) };
      const changes = [{ entity: 'item', id: it.id, fields }];
      if (d.state === 'focus' && !S.focus.has(p.id)) changes.push({ entity: 'focus', id: p.id, fields: { on: true } });
      return { changes, msg: `Step of "${clip(proj.name(p), 30)}", ${STATE_SAID[d.state]}${first ? ', first' : ''}` };
    }
    if (d.kind === 'newproject') {
      const name = d.name.trim() || text.slice(0, 200);
      const next = d.next.trim();
      if (!next && !kids.length) return 'A project needs its next action: what is the very next step?';
      const changes = [{ entity: 'item', id: it.id, fields: { list_id: T, kind: 'project', name: name.slice(0, 200), goal: d.goal.trim() || null, area: d.area || null, ...stateFields({ state: 'normal' }) } }, ...move(T)];
      if (next) {
        const id = ctx.uuid();
        const pos = kids.length ? Math.min(...kids.map((k) => k.position)) - 1000 : ts;
        changes.push({ entity: 'item', id, fields: { list_id: T, text: next, parent_id: it.id, position: pos },
          base: { id, list_id: T, text: next, store: null, tags: null, notes: '', done: false, done_at: null, due: null, remind_at: null, repeat: null,
            parent_id: it.id, position: pos, deleted: false, created_by: S.user?.id ?? null, created_at: ts } });
      }
      if (d.focus) changes.push({ entity: 'focus', id: it.id, fields: { on: true } });
      return { changes, msg: `New project "${clip(name, 30)}", with its next action` };
    }
    return 'Pick what it is.';
  }

  /** The changes that put things back: old values of the changed fields, new items deleted, Focus reversed. */
  function undoOf(changes) {
    return changes.map((c) => {
      if (c.entity === 'focus') return { entity: 'focus', id: c.id, fields: { on: !c.fields.on } };
      if (c.base) return { entity: 'item', id: c.id, fields: { deleted: true } };
      const cur = S.items.get(c.id) || {};
      return { entity: 'item', id: c.id, fields: Object.fromEntries(Object.keys(c.fields).map((k) => [k, cur[k] ?? UNDO_DEFAULT[k] ?? null])) };
    });
  }

  async function confirm() {
    if (!st || st.busy) return;
    readFields();
    const it = current();
    if (!it) { finishClarify(); return; }
    const mine = st;
    st.busy = true;
    try {
      const r = await plan(it, st.draft);
      if (st !== mine) return;  // closed meanwhile: nothing chosen yet, nothing saved
      if (typeof r === 'string') { st.last = { msg: r, error: true }; paintLast(); return; }
      const undo = undoOf(r.changes);
      await commit(r.changes);
      if (st !== mine) return;  // closed while saving: the choice is saved
      st.done++;
      st.queue.shift();
      st.last = { msg: r.msg, undo, id: it.id };
      st.draft = st.queue.length ? draftFor(S.items.get(st.queue[0])) : null;
      if (!st.queue.length) { finishClarify(); return; }
      show();
    } finally { mine.busy = false; }
  }

  function paintLast() {
    const box = dlg().querySelector('.cl-last');
    if (!box) return;
    const l = st?.last;
    if (!l) { fill(box); return; }
    fill(box, h('span', { class: l.error ? 'cl-err' : 'cl-ok', text: l.error ? l.msg : `✓ ${l.msg}` }),
      l.undo && h('button', { type: 'button', class: 'link-btn', 'data-act': 'cl-undo', text: 'Undo' }));
  }

  async function undoLast() {
    const l = st?.last;
    if (!l?.undo) return;
    st.last = null;
    await commit(l.undo);
    st.done = Math.max(0, st.done - 1);
    st.queue.unshift(l.id);
    st.draft = draftFor(S.items.get(l.id));
    show();
  }

  function finishClarify() {
    const n = st?.done || 0;
    st = null;  // first, so the close handler does not report it again
    if (dlg().open) dlg().close();
    ctx.afterClarify?.(n);
  }

  // ---------- the lists wizard ----------
  /** Lists the wizard asks about: task lists with open items, except the Inbox and the Tasks list. */
  function wizardLists() {
    return ctx.visibleLists().filter((l) => l.kind === 'tasks' && l.id !== inboxId() && l.id !== S.tasksId
      && [...S.items.values()].some((i) => i.list_id === l.id && !i.deleted && !i.done));
  }
  const openTop = (l) => [...S.items.values()].filter((i) => i.list_id === l.id && !i.deleted && !i.done && !parentOf(i))
    .sort((a, b) => a.position - b.position || a.created_at - b.created_at);

  function openWizard({ then = null } = {}) {
    if (dlg().open && st?.mode === 'wizard') return;
    const ls = wizardLists();
    st = { mode: 'wizard', lists: ls.map((l) => l.id), idx: -1, then, choice: null, area: '', counts: { project: 0, area: 0, someday: 0, keep: 0 }, last: null };
    dlg()._mode = 'wizard';
    ctx.openSheet('#dlg-clarify', (b) => fill(b, skeleton('Lists wizard')));
    showWizard();
    dlg().focus({ preventScroll: true });
  }

  const WIZ = [
    ['project', 'Make it a project', 'The list name becomes the project, its open items the steps.'],
    ['area', 'Give its items an area', 'Its open items become single tasks, with that area.'],
    ['someday', 'Someday: turn its items into Someday tasks', 'Its open items become single tasks in Someday, then the empty list goes.'],
    ['keep', 'Keep as a list', 'Nothing changes. Lists are for things you keep or share: shopping, packing, family, the agent.'],
  ];

  function showWizard() {
    const stage = dlg().querySelector('.rv-stage');
    const foot = dlg().querySelector('.cl-actions');
    const total = st.lists.length;
    paintLast();
    if (st.idx < 0) {
      progress(0, total, plural(total, 'list', 'lists'));
      fill(stage, h('h1', { class: 'cl-h', text: 'Your lists, once' }),
        h('div', { class: 'rv-card' },
          h('p', { class: 'cl-lead', text: 'Your own work lives in projects and single tasks; lists are for things you keep or share.' }),
          h('p', { class: 'cl-lead', text: `Go through your ${plural(total, 'list', 'lists')} one by one and decide for each: make it a project, give its items an area, turn a Someday list into Someday tasks, or keep it as a list. Nothing changes until you pick.` })));
      fill(foot, h('button', { type: 'button', class: 'btn primary', 'data-act': 'wz-start' }, 'Start', h('kbd', { text: '⏎' })),
        h('button', { type: 'button', class: 'btn', 'data-act': 'wz-later', text: 'Not now' }));
      return;
    }
    let l = null;
    while (st.idx < total && !(l = S.lists.get(st.lists[st.idx])) ) st.idx++;
    if (st.idx >= total || !l || l.deleted) { finishWizard(); return; }
    progress(st.idx, total, `${st.idx + 1} of ${total}`);
    const items = openTop(l);
    const km = ctx.kidsMap();
    const hasProjects = items.some((i) => proj.isProject(i) || km.has(i.id));
    const shared = (l.members?.length || 0) > 1;
    const c = st.choice;
    fill(stage, h('h1', { class: 'cl-h', text: 'Your lists, once' }),
      h('div', { class: 'rv-card cl-item', 'data-list': l.id, 'data-c': ctx.colorOf(l) },
        h('div', { class: 'cl-t' }, h('span', { class: 'rv-dot' }), l.name),
        h('div', { class: 'cl-meta', text: `${plural(items.length, 'open item', 'open items')}${shared ? ' · shared' : ''}` }),
        h('ul', { class: 'wz-items' }, items.slice(0, 5).map((i) => h('li', { text: i.text })),
          items.length > 5 && h('li', { class: 'wz-more', text: `and ${items.length - 5} more` }))),
      h('div', { class: 'cl-q', text: 'What is this list?' }),
      h('div', { class: 'cl-opts wz-opts', role: 'group', 'aria-label': 'What is this list?' }, WIZ.map(([k, t, sub], n) =>
        h('button', { type: 'button', class: `cl-opt${c === k ? ' sel' : ''}`, 'data-wz': k, 'aria-pressed': String(c === k), disabled: (k === 'project' && hasProjects) || (k === 'area' && !areas().length) },
          h('kbd', { text: String(n + 1) }), h('b', { text: t }),
          h('span', { text: k === 'project' && hasProjects ? 'It has projects of its own: give its items an area instead.' : sub })))),
      c === 'area' && h('div', { class: 'cl-detail' }, h('div', { class: 'cl-q', text: 'Which area?' }),
        h('div', { class: 'cl-chips', role: 'group', 'aria-label': 'Area' }, areas().map((a) => chip(st.area === a.key, { 'data-wzarea': a.key }, a.name)))),
      (c === 'project' || c === 'area' || c === 'someday') && h('p', { class: 'hint-txt cl-hint', text: shared
        ? 'The items leave the shared list, so the other members no longer see them. The list stays.'
        : 'The emptied list goes to Trash (with its done items).' }));
    fill(foot, h('button', { type: 'button', class: 'btn primary', 'data-act': 'wz-confirm', disabled: !c || (c === 'area' && !st.area) }, 'Done, next list', h('kbd', { text: '⏎' })));
  }

  async function wizardConfirm() {
    const l = S.lists.get(st.lists[st.idx]);
    const c = st.choice;
    if (!l || !c || (c === 'area' && !st.area) || st.busy) return;
    st.busy = true;
    try {
      let msg = `${l.name}: kept as a list`;
      if (c !== 'keep') {
        const T = await ensureTasks();
        if (!T) { st.last = { msg: 'Single tasks could not be set up. Connect to the server once, then try again.', error: true }; paintLast(); return; }
        const items = openTop(l);
        const km = ctx.kidsMap();
        const ts = ctx.nextTs();
        const changes = [];
        if (c === 'project') {
          const id = ctx.uuid();
          const name = l.name.slice(0, 200);
          changes.push({ entity: 'item', id, fields: { list_id: T, text: name, kind: 'project', name },
            base: { id, list_id: T, text: name, store: null, tags: null, notes: '', done: false, done_at: null, due: null, remind_at: null, repeat: null,
              parent_id: null, position: ts, deleted: false, created_by: S.user?.id ?? null, created_at: ts } });
          for (const i of items) changes.push({ entity: 'item', id: i.id, fields: { list_id: T, parent_id: id } });
          msg = `${l.name}: now a project with ${plural(items.length, 'step', 'steps')}`;
        } else if (c === 'someday') {
          // Open items (and their open subtasks) become single tasks in state Someday: state 'later', no date.
          const later = { state: 'later', waiting_for: null, state_date: null };
          for (const i of items) {
            changes.push({ entity: 'item', id: i.id, fields: { list_id: T, ...later } });
            for (const k of km.get(i.id) || []) changes.push({ entity: 'item', id: k.id, fields: k.done ? { list_id: T } : { list_id: T, ...later } });
          }
          msg = `${l.name}: ${plural(items.length, 'item', 'items')} now Someday tasks`;
        } else {
          for (const i of items) {
            changes.push({ entity: 'item', id: i.id, fields: { list_id: T, area: st.area } });
            for (const k of km.get(i.id) || []) changes.push({ entity: 'item', id: k.id, fields: { list_id: T } });
          }
          msg = `${l.name}: ${plural(items.length, 'item', 'items')} are single tasks now, ${areaName(st.area)}`;
        }
        const personal = (l.members?.length || 0) <= 1;
        if (personal && !ctx.isInbox(l)) changes.push({ entity: 'list', id: l.id, fields: { deleted: true } });
        await commit(changes);
      }
      st.counts[c]++;
      st.last = { msg };
      st.idx++;
      st.choice = null;
      st.area = '';
      showWizard();
    } finally { if (st) st.busy = false; }
  }

  async function markWizardDone() {
    if (S.listsWizardAt != null) return;
    S.listsWizardAt = Date.now();
    await kvSet('lists_wizard_at', S.listsWizardAt);
    await kvSet('wizard_dirty', true);
    await flush();
  }

  /** Send "wizard done" to the server, now or after the next sync when offline. */
  async function flush() {
    if (flush.busy || !navigator.onLine) return;
    flush.busy = true;
    try {
      const dirty = await ctx.kvGet('wizard_dirty');
      if (!dirty || S.listsWizardAt == null) return;
      await api('api/me', { method: 'PATCH', body: { lists_wizard_at: S.listsWizardAt } });
      await kvSet('wizard_dirty', null);
    } catch { /* try again after the next sync */ } finally { flush.busy = false; }
  }

  function finishWizard() {
    const then = st?.then;
    const n = st?.counts || { project: 0, area: 0, someday: 0, keep: 0 };
    markWizardDone();
    st = null;
    if (then === 'clarify') { startClarify(); return; }
    if (dlg().open) dlg().close();
    ctx.toast(`Lists sorted: ${plural(n.project, 'project', 'projects')}, ${n.area} to areas, ${n.someday} to Someday, ${n.keep} kept`);
  }

  // ---------- events ----------
  dlg().addEventListener('click', (e) => {
    const b = e.target.closest('button');
    if (!b || !st || b.disabled) return;
    const ds = b.dataset;
    if (st.mode === 'wizard') {
      if (ds.act === 'wz-start') { st.idx = 0; showWizard(); }
      else if (ds.act === 'wz-later') { st.idx = st.lists.length; finishWizard(); }
      else if (ds.act === 'wz-confirm') wizardConfirm();
      else if (ds.wz) { st.choice = ds.wz; showWizard(); }
      else if (ds.wzarea) { st.area = st.area === ds.wzarea ? '' : ds.wzarea; showWizard(); }
      return;
    }
    const d = st.draft;
    if (ds.act === 'cl-confirm') { confirm(); return; }
    if (ds.act === 'cl-skip') { skip(); return; }
    if (ds.act === 'cl-undo') { undoLast(); return; }
    if (!d) return;
    readFields();
    d.touched = true;  // a suggestion arriving now does not overwrite the user's choice
    if (ds.kind) d.kind = ds.kind;
    else if (ds.ctx) d.context = d.context === ds.ctx ? '' : ds.ctx;
    else if (ds.area) d.area = d.area === ds.area ? '' : ds.area;
    else if (ds.state) { d.state = ds.state; if (ds.state === 'focus') d.first = true; }
    else if (ds.proj) { d.project = ds.proj; if (ds.proj === NEW_PROJECT) st.focusNew = true; }
    else if (ds.list) d.list = ds.list;
    else if (ds.first) d.first = !d.first;
    else if (ds.pfocus) d.focus = !d.focus;
    else return;
    show();
  });

  // Keys: 1 to 7 (wizard: 1 to 3) pick, Enter confirms. In a text field only Enter counts.
  // Enter on a choice confirms too (as in the review); the footer, close and Undo buttons keep their own Enter.
  document.addEventListener('keydown', (e) => {
    if (!st || !dlg().open || e.defaultPrevented || e.isComposing || e.ctrlKey || e.metaKey || e.altKey) return;
    const a = document.activeElement;
    if (a && a !== document.body && a.closest?.('dialog') !== dlg()) return;
    const typing = a && a.matches('input, textarea, select');
    if (e.key === 'Enter') {
      if (a?.closest?.('.cl-actions, .rv-top, .cl-last')) return;
      e.preventDefault();
      if (st.mode === 'wizard') { if (st.idx < 0) { st.idx = 0; showWizard(); } else wizardConfirm(); } else confirm();
      return;
    }
    if (typing || !/^[1-9]$/.test(e.key)) return;
    const n = Number(e.key);
    if (st.mode === 'wizard') {
      if (st.idx < 0 || n > WIZ.length) return;
      const btn = dlg().querySelector(`[data-wz="${WIZ[n - 1][0]}"]`);
      if (btn && !btn.disabled) { e.preventDefault(); st.choice = WIZ[n - 1][0]; showWizard(); }
      return;
    }
    if (n > KINDS.length) return;
    e.preventDefault();
    pick(KINDS[n - 1][0]);
  });

  dlg().addEventListener('input', (e) => { if (st?.draft && e.target.closest?.('.rv-stage')) st.draft.touched = true; });

  // Closing the dialog: Clarify just stops (decisions are saved); the wizard counts as dismissed.
  dlg().addEventListener('close', () => {
    if (st?.mode === 'wizard') { const then = st.then; markWizardDone(); st = null; if (then === 'clarify') setTimeout(startClarify, 0); return; }
    if (st?.mode === 'clarify') { const n = st.done; st = null; ctx.afterClarify?.(n); }
  });

  return { open, openWizard, inboxBar, inboxItems, ensureTasks, flush, wizardLists, refresh };
}
