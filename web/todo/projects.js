// GTD projects: the Projects screen (one card per project), the project screen (its steps) and Next actions.
// A project is a top-level item with kind "project" (or an older task with subtasks); its steps are its
// subtasks in position order. "Next action" is not stored: it is every To do (state normal) single task,
// and in a project the first To do step (In order) or every To do step (Any order, parallel = true).
// app.js passes in what it already has; writes go through its commit().

export const NEXT_ID = 'next';
export const PROJECTS_ID = 'projects';
export const PROJECT_PREFIX = 'project:';

export function initProjects({ h, icon, S, kids, taskItem, parentOf, stateOf, byPosition, itemRow, commit, toast, clip, plural,
  focusChanges, toggleFocus, setNormal, setLater, waitingSheet, openSheet, colorOf, scoped, inContext, areaList, areaName,
  startRowDrag, ensureTasks, uuid, nextTs, openProject, scopeArea, isOwnList, dueFirst }) {
  const steps = (p) => kids().get(p.id) || [];
  const toDo = (k) => !k.done && stateOf(k) === 'normal';
  /** A project: a top-level item of kind "project" (or an older task that has subtasks) in the user's own work lists
   *  (Tasks, Inbox). In kept or shared lists (Shopping, a checklist...) a task with subtasks stays a plain task. */
  const isProject = (i) => !!i && taskItem(i) && !parentOf(i) && isOwnList(S.lists.get(i.list_id)) && (i.kind === 'project' || kids().has(i.id));
  const name = (p) => p.name || p.text;
  /** The project's next actions: its first To do step (In order) or every To do step (Any order). */
  const nextActions = (p) => (p.parallel ? steps(p).filter(toDo) : [steps(p).find(toDo)].filter(Boolean));
  /** Projects that are not done and not parked (Later), oldest first. */
  const projects = () => [...S.items.values()].filter((i) => !i.done && stateOf(i) !== 'later' && isProject(i)).sort(byPosition);
  /** In Focus: the project itself is in the user's Focus, or one of its next actions is. */
  const inFocus = (p) => S.focus.has(p.id) || nextActions(p).some((k) => S.focus.has(k.id));

  /** The Next actions screen's items: next actions of projects (To do projects only), then single To do tasks of the Tasks list. */
  function nextParts() {
    const proj = [];
    for (const p of projects()) if (stateOf(p) === 'normal') proj.push(...nextActions(p));
    // Single tasks come from the private Tasks list only: the Inbox is not clarified yet, and other lists are shared.
    const single = [...S.items.values()].filter((i) => i.list_id === S.tasksId && taskItem(i) && toDo(i) && !parentOf(i) && !isProject(i) && i.kind !== 'reference')
      .sort(byPosition);
    // Without the Today screen, tasks due today or late come first, by due date (dueFirst is empty while Today is on).
    const due = dueFirst();
    const ids = new Set(due.map((i) => i.id));
    return { due, proj: proj.filter((i) => !ids.has(i.id)), single: single.filter((i) => !ids.has(i.id)) };
  }
  const nextItems = () => { const t = nextParts(); return [...t.due, ...t.proj, ...t.single]; };

  const list = (i) => S.lists.get(i.list_id);
  const empty = (title, text) => h('div', { class: 'empty' }, icon('sun'), h('h2', { text: title }), h('p', { text }));
  const ghead = (k, label, n, ...extra) => h('h2', { class: 'ghead', 'data-k': k }, h('span', { text: label }),
    n != null && h('span', { class: 'count', text: String(n) }), ...extra);

  // The screens show the area picked in the sidebar switch (scoped); the counts behind Focus and the review do not.
  function buildNext(frag) {
    const t = nextParts();
    const due = inContext(scoped(t.due)), proj = inContext(scoped(t.proj)), single = inContext(scoped(t.single));
    if (!due.length && !proj.length && !single.length) {
      frag.append(empty('No next actions', 'Clarify the Inbox: every task you can do now shows here, and the next step of each project. Waiting and Someday are the other two tabs.'));
      return;
    }
    if (due.length) {
      frag.append(h('section', { class: 'group', 'data-group': 'next-due' }, ghead('nx:due', 'Due', due.length),
        h('ul', { class: 'card' }, due.map((i) => itemRow(i, list(i), '', true, { crumb: !!parentOf(i) })))));
    }
    if (proj.length) {
      frag.append(h('section', { class: 'group', 'data-group': 'next-proj' }, ghead('nx:proj', 'From projects', proj.length),
        h('ul', { class: 'card' }, proj.map((k) => {
          const p = parentOf(k);
          // A project in Focus stars its (first) next action.
          return itemRow(k, list(k), '', false, { crumb: true, projFocus: S.focus.has(p.id) && k === nextActions(p)[0] });
        }))));
    }
    if (single.length) {
      frag.append(h('section', { class: 'group', 'data-group': 'next-single' }, ghead('nx:single', 'Single tasks', single.length),
        h('ul', { class: 'card' }, single.map((i) => itemRow(i, list(i), '', true)))));
    }
  }

  function card(p) {
    const st = steps(p);
    const nx = nextActions(p);
    const done = st.filter((k) => k.done).length;
    const waiting = st.filter((k) => !k.done && stateOf(k) === 'waiting').length;
    const foc = inFocus(p);
    const nextLine = !nx.length ? h('div', { class: 'stuckmsg', text: 'No next action' })
      : nx.length > 1 ? h('div', { class: 'pnext' }, h('span', { class: 'arrow', text: '⇉' }), h('span', { text: `${nx.length} next actions, any order` }))
        : h('div', { class: 'pnext' }, h('span', { class: 'arrow', text: '→' }), h('span', { text: nx[0].text }));
    return h('div', { class: `pcard${nx.length ? '' : ' stuck'}`, role: 'button', tabindex: '0', 'data-act': 'open-project', 'data-pid': p.id,
      'data-k': `pc:${p.id}`, 'data-c': colorOf(list(p)), 'aria-label': `Open project ${name(p)}` },
      h('div', { class: 'ptitle', text: name(p) }),
      p.goal && h('div', { class: 'pgoal', text: p.goal }),
      nextLine,
      h('div', { class: 'pbar' }, h('div', { style: `width:${st.length ? (done / st.length) * 100 : 0}%` })),
      h('div', { class: 'pfoot' },
        areaName(p.area) && h('span', { class: 'apill', text: areaName(p.area) }),
        h('span', { text: `${done}/${st.length} done${waiting ? ` · ${waiting} waiting` : ''}${stateOf(p) === 'waiting' ? ' · project waiting' : ''}` }),
        S.focusOn && h('button', { type: 'button', class: `link-btn pfocus${foc ? ' on' : ''}`, 'data-act': 'project-focus', 'data-pid': p.id,
          'aria-pressed': String(foc), text: foc ? '★ in Focus' : '☆ Focus' })));
  }

  function buildProjects(frag) {
    const ps = scoped(projects());
    frag.append(h('div', { class: 'ptools', 'data-k': 'ptools-new' }, h('span', { class: 'pgrow' }),
      h('button', { type: 'button', class: 'link-btn pnew', 'data-act': 'project-new', text: '+ New project' })));
    if (!ps.length) {
      frag.append(empty('No projects yet', 'A project is a goal with steps. Use + New project, or open a task and choose Make it a project.'));
      return;
    }
    const stuck = ps.filter((p) => !nextActions(p).length).length;
    if (stuck) frag.append(h('p', { class: 'stuckmsg pstuck', 'data-k': 'pstuck', text: `${plural(stuck, 'project has', 'projects have')} no next action.` }));
    frag.append(h('div', { class: 'pgrid' }, ps.map(card)));
  }

  const STATES = [['normal', 'To do'], ['waiting', 'Waiting'], ['later', 'Someday']];
  function stepRow(k, isNext) {
    const li = itemRow(k, list(k), '', false, {});
    li.classList.add('steprow');
    if (isNext) {
      li.classList.add('isnext');
      li.querySelector('.t').append(h('small', { class: 'nextlbl', text: '→ next action' }));
    }
    if (!k.done) {
      // Drag handle: reorders the open steps; the position goes between the new neighbours.
      li.querySelector('.row-in').prepend(h('span', { class: 'grip sgrip', 'data-sgrip': k.id, role: 'button', 'aria-label': `Reorder step ${k.text}`,
        onpointerdown: (e) => startStepDrag(e, k) }, icon('grip')));
      li.querySelector('.row-in').append(h('span', { class: 'sseg', role: 'group', 'aria-label': 'State' },
        STATES.map(([v, t]) => h('button', { type: 'button', 'data-act': 'step-state', 'data-v': v, 'aria-pressed': String(stateOf(k) === v), text: t }))));
    }
    return li;
  }

  /** Drag an open step by its grip; on drop its position goes between the new neighbours (In order: the next action follows). */
  function startStepDrag(e, k) {
    const ul = e.currentTarget.closest('ul');
    const rows = [...ul.querySelectorAll('.steprow')].filter((r) => r.querySelector('.sgrip'));
    const from = rows.findIndex((r) => r.dataset.id === k.id);
    const clear = () => rows.forEach((r) => { r.style.transform = ''; r.classList.remove('dragging'); });
    startRowDrag(e, rows, from, async (to) => {
      clear();
      if (to === from) return;
      const open = steps(parentOf(k)).filter((x) => !x.done && x.id !== k.id);
      const prev = open[to - 1], next = open[to];
      const pos = prev && next ? (prev.position + next.position) / 2 : prev ? prev.position + 1000 : next.position - 1000;
      await commit([{ entity: 'item', id: k.id, fields: { position: pos } }]);
    });
  }

  function buildProject(frag, p) {
    const st = steps(p);
    const nx = nextActions(p);
    const open = st.filter((k) => !k.done);
    const done = st.filter((k) => k.done).sort((a, b) => (b.done_at || 0) - (a.done_at || 0));
    const foc = inFocus(p);
    frag.append(h('div', { class: 'ptools', 'data-k': 'ptools' },
      S.reviewReturn === p.id ? h('button', { type: 'button', class: 'link-btn pback', 'data-act': 'back-review' }, '‹ Back to the review')
        : h('button', { type: 'button', class: 'link-btn pback', 'data-act': 'back-projects' }, '‹ Projects'),
      h('span', { class: 'pgrow' }),
      S.focusOn && h('button', { type: 'button', class: `link-btn pfocus${foc ? ' on' : ''}`, 'data-act': 'project-focus', 'data-pid': p.id,
        'aria-pressed': String(foc), text: foc ? '★ in Focus' : '☆ Put in Focus' }),
      h('button', { type: 'button', class: 'link-btn', 'data-act': 'project-edit', 'data-pid': p.id, text: 'Edit' })));
    if (areaList().length || p.area) {
      frag.append(h('div', { class: 'parea', role: 'group', 'aria-label': 'Area', 'data-k': 'parea' }, h('span', { class: 'parea-l', text: 'Area' }),
        areaChoices(p.area).map(([k, n]) => h('button', { type: 'button', class: 'chip', 'data-act': 'project-area', 'data-v': k, 'aria-pressed': String((p.area || '') === k), text: n }))));
    }
    if (stateOf(p) === 'later') frag.append(h('p', { class: 'hint-txt pnote', text: 'This project is in Someday: its steps are not next actions.' }));
    else if (p.done) frag.append(h('p', { class: 'hint-txt pnote', text: 'This project is done.' }));
    else if (!nx.length) frag.append(h('p', { class: 'stuckmsg pstuck', text: 'No next action. Add a step below, or set one back to To do.' }));
    frag.append(h('section', { class: 'group', 'data-group': 'steps' },
      ghead('ps:steps', 'Steps', null, h('span', { class: 'count', text: `${open.length} open` }), h('span', { class: 'pgrow' }),
        h('span', { class: 'sseg porder', role: 'group', 'aria-label': 'Order of the steps' },
          h('button', { type: 'button', 'data-act': 'project-order', 'data-v': '0', 'aria-pressed': String(!p.parallel), text: 'In order' }),
          h('button', { type: 'button', 'data-act': 'project-order', 'data-v': '1', 'aria-pressed': String(!!p.parallel), text: 'Any order' }))),
      h('ul', { class: 'card' }, open.map((k) => stepRow(k, nx.includes(k))),
        h('li', { class: 'row-add step-add', 'data-k': `addstep:${p.id}` },
          h('input', { class: 'addsub-in', name: 'step', autocomplete: 'off', placeholder: 'Add a step ⏎', 'aria-label': 'Add a step', 'data-parent': p.id })))));
    if (done.length) {
      frag.append(h('section', { class: 'group done', 'data-group': 'steps-done' }, ghead('ps:done', 'Done', done.length),
        h('ul', { class: 'card done-card' }, done.map((k) => stepRow(k, false)))));
    }
    frag.append(h('p', { class: 'hint-txt phint', 'data-k': 'phint',
      text: 'In order: the first To do step is the next action. Any order: every To do step is. Next actions show in Next actions; Waiting and Someday steps stay here.' }));
  }

  /** Focus on a project: put the project in Focus (Focus and Today then show "Project → next action"), or take it and its steps out. */
  async function toggleProjectFocus(p) {
    if (!inFocus(p)) { await toggleFocus(p.id); return; }
    const ids = [p.id, ...steps(p).map((k) => k.id)].filter((id) => S.focus.has(id));
    await commit(focusChanges(ids, false));
    toast(`Out of Focus: ${clip(name(p))}`, { label: 'Undo', run: () => commit(focusChanges(ids, true)) });
  }

  /** "No area", the user's areas, and a removed area the project still has (so it shows what is set). */
  const areaChoices = (cur) => [['', 'No area'], ...areaList().map((a) => [a.key, a.name]), ...(cur && !areaName(cur) ? [[cur, cur]] : [])];

  /** Area chips for a sheet: { el, get() }. */
  function areaField(cur) {
    let area = cur || '';
    const el = h('div', { class: 'cl-chips', role: 'group', 'aria-label': 'Area' });
    const paint = () => el.replaceChildren(...areaChoices(cur).map(([k, n]) => h('button', { type: 'button', class: 'chip', 'data-parea': k,
      'aria-pressed': String(area === k), text: n, onclick: () => { area = k; paint(); } })));
    paint();
    return { el, get: () => area };
  }

  /** A new item for `commit`: the base record a create needs. */
  const newItem = (id, list_id, ts, fields) => ({ entity: 'item', id, fields: { list_id, ...fields },
    base: { id, list_id, text: fields.text, store: null, tags: null, notes: '', done: false, done_at: null, due: null, remind_at: null, repeat: null,
      parent_id: fields.parent_id ?? null, position: fields.position ?? ts, deleted: false, created_by: S.user?.id ?? null, created_at: ts } });

  /** The changes that create a project in the Tasks list `T`: { id, changes }. Name is required; goal, area and first step are optional. */
  function projectChanges(T, { name: nm, goal, area, first }) {
    const ts = nextTs();
    const id = uuid();
    const n = nm.trim().slice(0, 200);
    const changes = [newItem(id, T, ts, { text: n, kind: 'project', name: n, ...(goal?.trim() ? { goal: goal.trim() } : {}), ...(area ? { area } : {}), position: ts })];
    if (first?.trim()) changes.push(newItem(uuid(), T, ts, { text: first.trim(), parent_id: id, position: ts + 1 }));
    return { id, changes };
  }

  /** "New project" on the Projects screen: name, goal, first step, area; creates it in the Tasks list and opens it. */
  function newSheet() {
    const nm = h('input', { name: 'project-name', autocomplete: 'off', maxlength: 200, 'aria-label': 'Name', required: true });
    const goal = h('textarea', { name: 'project-goal', rows: 2, maxlength: 2000, 'aria-label': 'Goal', placeholder: 'What does "done" look like?' });
    const first = h('input', { name: 'project-first', autocomplete: 'off', maxlength: 10000, 'aria-label': 'First step', placeholder: 'The very next step' });
    const ar = areaField(scopeArea());
    const err = h('p', { class: 'cl-err', role: 'alert' });
    const form = h('form', { class: 'email-form', 'data-form': 'project-new' },
      h('label', { class: 'field' }, 'Name', nm), h('label', { class: 'field' }, 'Goal (optional)', goal),
      h('label', { class: 'field' }, 'First step (optional)', first),
      areaList().length > 0 && h('div', { class: 'field' }, 'Area (optional)', ar.el), err,
      h('button', { type: 'submit', class: 'btn primary', text: 'Create project' }));
    let busy = false;
    form.addEventListener('submit', async (e) => {
      e.preventDefault();
      if (busy || !nm.value.trim()) return;
      busy = true;
      try {
        const T = await ensureTasks();
        if (!T) { err.textContent = 'Single tasks could not be set up. Connect to the server once, then try again.'; return; }
        const r = projectChanges(T, { name: nm.value, goal: goal.value, area: ar.get(), first: first.value });
        document.querySelector('#dlg-lists').close();
        await commit(r.changes);
        openProject(r.id);
      } finally { busy = false; }
    });
    openSheet('#dlg-lists', (b) => b.replaceChildren(h('h2', { text: 'New project' }), form));
    nm.focus({ preventScroll: true });
  }

  async function setArea(p, key) {
    if ((p.area || '') === key) return;
    const was = p.area || null;
    await commit([{ entity: 'item', id: p.id, fields: { area: key || null } }]);
    toast(key ? `${clip(name(p))}: ${areaName(key) || key}` : `${clip(name(p))}: no area`, { label: 'Undo', run: () => commit([{ entity: 'item', id: p.id, fields: { area: was } }]) });
  }

  async function setOrder(p, parallel) {
    if (!!p.parallel === parallel) return;
    await commit([{ entity: 'item', id: p.id, fields: { parallel } }]);
  }

  function setStepState(k, v) {
    if (v === stateOf(k) && !(v === 'later' && k.state_date)) return;
    if (v === 'normal') setNormal([k]);
    else if (v === 'waiting') waitingSheet([k]);
    else setLater([k], null);
  }

  /** Name (short, shown in lists) and goal (what "done" looks like). The text follows the name while they were equal. */
  function editSheet(p) {
    const nm = h('input', { name: 'project-name', autocomplete: 'off', value: name(p), maxlength: 200, 'aria-label': 'Name', required: true });
    const goal = h('textarea', { name: 'project-goal', rows: 3, maxlength: 2000, 'aria-label': 'Goal', placeholder: 'What does "done" look like?' });
    goal.value = p.goal || '';
    const ar = areaField(p.area);
    const form = h('form', { class: 'email-form', 'data-form': 'project-edit' },
      h('label', { class: 'field' }, 'Name', nm), h('label', { class: 'field' }, 'Goal', goal),
      (areaList().length > 0 || p.area) && h('div', { class: 'field' }, 'Area', ar.el),
      h('button', { type: 'submit', class: 'btn primary', text: 'Save' }));
    form.addEventListener('submit', async (e) => {
      e.preventDefault();
      const n = nm.value.trim();
      if (!n) return;
      document.querySelector('#dlg-lists').close();
      const fields = { name: n, goal: goal.value.trim() || null };
      if (ar.get() !== (p.area || '')) fields.area = ar.get() || null;
      if (p.text === name(p)) fields.text = n;
      await commit([{ entity: 'item', id: p.id, fields }]);
    });
    openSheet('#dlg-lists', (b) => b.replaceChildren(h('h2', { text: 'Project' }), form));
    nm.focus({ preventScroll: true });
  }

  return { isProject, name, steps, nextActions, projects, inFocus, nextParts, nextItems, buildNext, buildProjects, buildProject,
    toggleProjectFocus, setOrder, setArea, setStepState, editSheet, newSheet, projectChanges };
}
