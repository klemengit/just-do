// Todo PWA. Renders from IndexedDB first, writes every change locally (record + outbox)
// before showing it, and syncs in the background.
import { tx, req, clearAllApps, kvSet, kvGet } from './db.js';
import { syncNow, AuthError, apiUrl } from './sync.js';
import { parseQuickAdd, matchStore, extractTags, normalizeTags, splitStores, joinStores, splitLinks } from './parse.js';
import { fold, suggest, wordAtCaret } from './suggest.js';
import { parseDate } from './dates.js';
import { newVersion } from './newver.js';
import { nextOccurrence, firstOccurrence, findRepeat, parseRule, formatRule, describe as describeRepeat, WEEKDAYS } from './repeat.js';
import { initKeys } from './keys.js';
import { initReview } from './review.js';
import { initProjects, NEXT_ID, PROJECTS_ID, PROJECT_PREFIX } from './projects.js';
import { initClarify, DEFAULT_AREAS } from './clarify.js';
import { createMenu } from './menu.js';
import { initSearch } from './search.js';
import { initTrash } from './trash.js';
import { createLive } from './live.js';
import { awaitApproval, declined } from './signin.js';
import { devicesPage } from './devices.js';

const $ = (s) => document.querySelector(s);
const REDUCED = matchMedia('(prefers-reduced-motion: reduce)').matches;
// Empty-list hint: laptops open the add window with q, phones type in the field below.
const addHow = () => matchMedia('(hover: hover) and (pointer: fine)').matches
  ? h('span', {}, 'Press ', h('kbd', { text: 'q' })) : 'Type below';
const NCOLORS = 8;
const DEFAULT_STORES = [];

window.__authToken = () => S.token; // read by errlog.js
/** Values picked in the add box that have no text field: dates, places, a state, a list or a project. */
function newPend() {
  return { due: null, remind: null, repeat: null, context: null, area: null, state: null, listId: null, projectId: null };
}
const S = {
  token: null, user: null,
  lists: new Map(), items: new Map(),
  pending: new Set(), pendingCount: 0,
  inboxId: null, tasksId: null, listsWizardAt: null, areas: null, serverStores: [], storeSet: DEFAULT_STORES, colors: {}, current: null,
  chip: null, pend: newPend(), auto: null, dropped: new Set(), match: null, remindOpen: false, sheetNew: false, doneOpen: false, shareText: null,
  fresh: new Set(), storeCache: null, focus: new Set(), focusLimit: 5, focusOn: false, todayOn: false, style: 'gtd', laterOpen: false,
  sync: { running: false, last: 0, error: '' },
};

// ---------- helpers ----------
function h(tag, attrs, ...kids) {
  const e = document.createElement(tag);
  if (attrs) for (const k in attrs) {
    const v = attrs[k];
    if (v == null || v === false) continue;
    if (k === 'class') e.className = v;
    else if (k === 'text') e.textContent = v;
    else if (k.startsWith('on')) e.addEventListener(k.slice(2), v);
    else e.setAttribute(k, v === true ? '' : v);
  }
  for (const c of kids.flat()) if (c != null && c !== false) e.append(c);
  return e;
}
/** replaceChildren that flattens arrays and skips null/false. */
const fill = (el, ...kids) => el.replaceChildren(...kids.flat(Infinity).filter((c) => c != null && c !== false));
const icon = (name, cls) => {
  const s = document.createElementNS('http://www.w3.org/2000/svg', 'svg');
  if (cls) s.setAttribute('class', cls);
  const u = document.createElementNS('http://www.w3.org/2000/svg', 'use');
  u.setAttribute('href', `#i-${name}`);
  s.append(u);
  return s;
};
let lastTs = 0;
const nextTs = () => (lastTs = Math.max(Date.now(), lastTs + 1));
const uuid = () => crypto.randomUUID?.() ?? '10000000-1000-4000-8000-100000000000'.replace(/[018]/g,
  (c) => (c ^ (crypto.getRandomValues(new Uint8Array(1))[0] & (15 >> (c / 4)))).toString(16));
const initials = (u) => (u?.display_name || u?.username || '?').trim().charAt(0).toUpperCase();
const clip = (s, n = 40) => { s = String(s ?? '').replace(/\s+/g, ' ').trim(); return s.length > n ? s.slice(0, n - 1).trimEnd() + '…' : s; };
const plural = (n, one, many) => `${n} ${n === 1 ? one : many}`;

let toastTimer;
function toast(text, action, ms = 4000) {
  const t = $('#toast');
  fill(t, h('span', { text }), action && h('button', { type: 'button', text: action.label,
    onclick: () => { t.hidden = true; action.run(); } }));
  t.hidden = false;
  t.style.animation = 'none'; void t.offsetWidth; t.style.animation = '';
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => { t.hidden = true; }, ms);
}

// ---------- state ----------
async function loadState() {
  const r = await tx(['kv', 'lists', 'items', 'outbox', 'focus'], 'readonly', async (s) => {
    const g = (k) => req(s.kv.get(k));
    const [token, user, stores, storeSet, current, colors, last, inboxId, snooze, limit, review, reviewDirty, tasksId, wizardAt, areas, screens, contexts, lists, items, outbox, focus] = await Promise.all([
      g('token'), g('user'), g('stores'), g('storeset'), g('current'), g('colors'), g('last_sync'), g('inbox_id'), g('snooze_min'), g('focus_limit'), g('review'), g('review_dirty'),
      g('tasks_id'), g('lists_wizard_at'), g('areas'), g('screens'), g('contexts'),
      req(s.lists.getAll()), req(s.items.getAll()), req(s.outbox.getAll()), req(s.focus.getAll()),
    ]);
    return { token, user, stores, storeSet, current, colors, last, inboxId, snooze, limit, review, reviewDirty, tasksId, wizardAt, areas, screens, contexts, lists, items, outbox, focus };
  });
  S.token = r.token || null;
  S.user = r.user || null;
  S.serverStores = r.stores || [];
  S.storeSet = Array.isArray(r.storeSet) ? r.storeSet : DEFAULT_STORES;
  S.colors = r.colors || {};
  S.inboxId = r.inboxId || null;
  S.tasksId = r.tasksId || null;
  S.listsWizardAt = r.wizardAt ?? null;
  S.areas = Array.isArray(r.areas) ? r.areas : null;
  S.contexts = Array.isArray(r.contexts) ? r.contexts : [];
  // Optional screens: off until the user turns them on. The sync keeps kv 'screens'; before the first sync the login's user has them.
  const scr = r.screens || r.user || {};
  S.focusOn = scr.focus_on === true;
  S.todayOn = scr.today_on === true;
  S.style = scr.style === 'simple' ? 'simple' : 'gtd';
  S.snoozeMin = SNOOZE_CHOICES.some(([m]) => m === r.snooze) ? r.snooze : 60;
  if (S.current == null) S.current = r.current || null;
  if (r.last) S.sync.last = r.last;
  S.lists = new Map(r.lists.map((l) => [l.id, l]));
  S.items = new Map(r.items.map((i) => [i.id, i]));
  S.pending = new Set(r.outbox.filter((c) => c.entity !== 'focus').map((c) => c.id));
  S.focus = new Set(r.focus.filter((f) => f.on).map((f) => f.id));
  S.focusLimit = Number.isInteger(r.limit) ? r.limit : 5;
  S.reviewDirty = r.reviewDirty || null;
  S.review = r.review ? { ...r.review, ...(S.reviewDirty || {}) } : null;  // null until the first sync
  S.pendingCount = r.outbox.length;
  // Changes shown before their write finished (see commit): a read that started earlier must not hide them.
  for (const [entity, rec] of unwritten.values()) { showRec(entity, rec); S.pendingCount++; }
  S.storeCache = null;
}

const visibleLists = () => [...S.lists.values()].filter((l) => !l.deleted)
  .sort((a, b) => a.position - b.position || a.name.localeCompare(b.name));
// The model the screens show: a task (one thing to do; state To do, Waiting for or Someday), a project (a goal with
// steps, which are tasks) and a list (a collection you keep or share: Shopping, Packing, Reference...). States are
// filters (the tabs of Next), never lists. The user's private "Tasks" list only stores single tasks: it is never
// shown as a list (see keptLists, listLabel).
const pinKey = (l) => l.pin_pos ?? l.position;
const byPin = (a, b) => pinKey(a) - pinKey(b) || a.name.localeCompare(b.name);
/** The lists the user keeps or shares: every list except the Inbox and the private Tasks list, in the user's order. */
const keptLists = () => visibleLists().filter((l) => l.id !== inbox()?.id && l.id !== S.tasksId).sort(byPin);
/** What a list is called where the UI must name it; the private Tasks list is "Single task". */
const listLabel = (l) => (l?.id === S.tasksId ? 'Single task' : l?.name || '');
/** Where a list can be picked as a target: the kept lists, the Inbox, and the Tasks list as "Single task". */
const targetLists = () => visibleLists().map((l) => (l.id === S.tasksId ? { ...l, name: 'Single task' } : l));
/** A list of the user's own work (Inbox or Tasks): a plain task there gets no subtasks, it becomes a project instead. */
const isOwnList = (l) => !!l && (l.id === S.tasksId || l.id === inbox()?.id);
/** Screens in key order (digits, J and K): the fixed screens, then the kept lists. */
function navLists() {
  const kept = keptLists();
  return [...fixedLists(), ...(referenceItems().length && showReference() ? [REFERENCE] : []), ...kept];
}
const isShared = (l) => (l.members?.length || 0) > 1;
/** The user's Inbox: the list the server points at; older data falls back to the name. */
function inbox() {
  const ls = visibleLists();
  return ls.find((l) => l.id === S.inboxId) || ls.find((l) => l.kind === 'tasks' && l.name.toLowerCase() === 'inbox' && !isShared(l))
    || ls.find((l) => l.kind === 'tasks') || ls[0] || null;
}
const firstShopping = () => visibleLists().find((l) => l.kind === 'shopping') || null;
/**
 * Today: a view, not a stored list. Open tasks of all task lists that are due today or earlier.
 * It has no record in S.lists; currentList() returns this object while it is open.
 */
const TODAY_ID = 'today';
const TODAY = { id: TODAY_ID, name: 'Today', kind: 'tasks', virtual: true, color: 0, members: [], deleted: false, position: -Infinity };
/** Today and Focus are optional screens, a per-user server setting (off by default). */
/** Style "simple" (a per-user setting): lists and tasks only, no GTD screens. It hides Today and Focus whatever their settings say. */
const simple = () => S.style === 'simple';
const showToday = () => S.todayOn && !simple();
const showFocus = () => S.focusOn && !simple();
/** Focus is a view too, and so are Waiting and Someday (the tabs of Next): the tasks of all lists in Focus / in that state. */
const FOCUS_ID = 'focus';
const WAITING_ID = 'waiting';
const FOCUS = { id: FOCUS_ID, name: 'Focus', kind: 'tasks', virtual: true, color: 6, members: [], deleted: false, position: -Infinity };
const WAITING = { id: WAITING_ID, name: 'Waiting', kind: 'tasks', virtual: true, color: 5, members: [], deleted: false, position: -Infinity };
const stateOf = (i) => i.state || 'normal';
/** Next actions and Projects: computed views too (projects.js). A project's own screen is "project:<id>". */
const NEXT = { id: NEXT_ID, name: 'Next', kind: 'tasks', virtual: true, color: 7, members: [], deleted: false, position: -Infinity };
const PROJECTS = { id: PROJECTS_ID, name: 'Projects', kind: 'tasks', virtual: true, color: 1, members: [], deleted: false, position: -Infinity };
const showNext = () => PREFS.next !== false && !simple();
/** Reference: notes kept from Clarify (items of kind "reference"); shown in the sidebar while there are some. */
const REFERENCE_ID = 'reference';
const REFERENCE = { id: REFERENCE_ID, name: 'Reference', kind: 'tasks', virtual: true, color: 3, members: [], deleted: false, position: -Infinity };
const showReference = () => PREFS.reference !== false && !simple();
/** Someday: tasks, project steps and whole projects in Later without a date; shown while there are some. */
const SOMEDAY_ID = 'someday';
const SOMEDAY = { id: SOMEDAY_ID, name: 'Someday', kind: 'tasks', virtual: true, color: 4, members: [], deleted: false, position: -Infinity };
/** The Lists screen (phone bottom bar): the lists you keep or share, plus Settings, Trash, Search and so on. */
const LISTS_ID = 'lists';
const LISTS = { id: LISTS_ID, name: 'Lists', kind: 'tasks', virtual: true, color: 2, members: [], deleted: false, position: -Infinity };
/** Next, Waiting and Someday are one screen with three tabs; its title is "Next" in all three. */
const NEXT_TABS = [[NEXT_ID, 'Next'], [WAITING_ID, 'Waiting'], [SOMEDAY_ID, 'Someday']];
const isNextTab = (id) => NEXT_TABS.some(([k]) => k === id);
const showProjects = () => PREFS.projects !== false;
/** The screen of one project, as a virtual list; null when the id is not a project. */
function projectView(id) {
  const p = S.items.get(id);
  if (!p || p.deleted || !proj.isProject(p)) return null;
  return { id: PROJECT_PREFIX + p.id, name: proj.name(p), kind: 'tasks', virtual: true, color: colorOf(S.lists.get(p.list_id)), members: [], deleted: false, position: -Infinity, project: p };
}
const viewList = (id) => ({ [TODAY_ID]: TODAY, [FOCUS_ID]: FOCUS, [WAITING_ID]: WAITING, [NEXT_ID]: NEXT, [PROJECTS_ID]: PROJECTS, [REFERENCE_ID]: REFERENCE, [SOMEDAY_ID]: SOMEDAY, [LISTS_ID]: LISTS })[id] || S.lists.get(id);
const taskItem = (i) => !i.deleted && S.lists.get(i.list_id)?.kind === 'tasks' && !S.lists.get(i.list_id).deleted;
const referenceItems = () => [...S.items.values()].filter((i) => i.kind === 'reference' && !i.done && !i.parent_id && taskItem(i))
  .sort((a, b) => a.position - b.position || a.created_at - b.created_at);

// ---------- areas ----------
// The user's areas are a server setting (Work and Personal until edited). The switch at the top of the
// sidebar picks one per device (PREFS.area, '' = All); it filters the GTD views and the Tasks list, not the
// Inbox or other lists. With an area picked, only items of that area show; items without one show under All.
const areaList = () => (Array.isArray(S.areas) ? S.areas : DEFAULT_AREAS);
const areaName = (k) => (k && areaList().find((a) => a.key === k)?.name) || null;
// Contexts are places (Office, Home ...): a user setting, empty until set. An item has at most one; the Next
// screen can show one place plus the items that fit anywhere. Not in Simple style.
const contextList = () => (Array.isArray(S.contexts) ? S.contexts : []);
const contextName = (k) => (k && contextList().find((c) => c.key === k)?.name) || null;
const hasContexts = () => !simple() && contextList().length > 0;
/** The place picked on the Next screen, or '' for All (a removed place counts as All). */
const scopeContext = () => (hasContexts() && PREFS.context && contextList().some((c) => c.key === PREFS.context) ? PREFS.context : '');
/** The area picked in the switch, or '' for All. An area removed meanwhile counts as All. */
const scopeArea = () => (!simple() && PREFS.area && areaList().some((a) => a.key === PREFS.area) ? PREFS.area : '');
/** A project step belongs to its project's area; anything else to its own. */
const areaOf = (i) => (parentOf(i) || i).area || null;
/** On Next: the items of the picked place plus those with no place (they fit anywhere). */
const inContext = (items) => { const c = scopeContext(); return c ? items.filter((i) => !i.context || i.context === c) : items; };
const scoped = (items) => { const a = scopeArea(); return a ? items.filter((i) => areaOf(i) === a) : items; };
/** Screens the switch filters: Today, Focus, Waiting, Someday, Next actions, Projects, Reference and the Tasks list. */
const scopedView = (id) => [TODAY_ID, FOCUS_ID, WAITING_ID, SOMEDAY_ID, NEXT_ID, PROJECTS_ID, REFERENCE_ID].includes(id) || (!!id && id === S.tasksId);
/** The area a new task gets: the picked one, for tasks of the user's own (not shared) task lists. */
const newArea = (l) => (scopeArea() && l?.kind === 'tasks' && !isShared(l) ? scopeArea() : null);

// ---------- subtasks ----------
// A subtask has parent_id. The link only counts when the parent is a live task of the same list that is
// no subtask itself; otherwise the item shows as a top-level task (the server keeps the same rule).
const byPosition = (a, b) => a.position - b.position || a.created_at - b.created_at;
function parentOf(i) {
  const p = i.parent_id && S.items.get(i.parent_id);
  return p && !p.deleted && p.list_id === i.list_id && !p.parent_id ? p : null;
}
/** Map of project id to its subtasks (not deleted), in position order. */
function kidsMap() {
  const m = new Map();
  for (const i of S.items.values()) {
    if (i.deleted || !i.parent_id) continue;
    const p = parentOf(i);
    if (!p) continue;
    if (!m.has(p.id)) m.set(p.id, []);
    m.get(p.id).push(i);
  }
  for (const a of m.values()) a.sort(byPosition);
  return m;
}
let KIDS = new Map();  // kidsMap() of the last render
const subtasksOf = (id) => kidsMap().get(id) || [];
const openKids = (id) => subtasksOf(id).filter((k) => !k.done);
/** The next step of a project: its first open subtask in Normal state, or null. */
const nextStep = (i) => (KIDS.get(i.id) || []).find((k) => !k.done && stateOf(k) === 'normal') || null;
/** A project in Later takes its subtasks out of sight with it. */
const hiddenByParent = (i) => { const p = parentOf(i); return !!p && stateOf(p) === 'later'; };
/** The items and, after each project, its subtasks that are not in the set yet. */
function withKids(items) {
  const km = kidsMap();
  const seen = new Set(items.map((i) => i.id));
  const out = [...items];
  for (const i of items) for (const k of km.get(i.id) || []) if (!seen.has(k.id)) { seen.add(k.id); out.push(k); }
  return out;
}
// Projects shown open in the list, remembered per device.
const EXPANDED = new Set();
try { for (const k of JSON.parse(localStorage.getItem('todo-expanded') || '[]')) EXPANDED.add(k); } catch { /* none */ }
const saveExpanded = () => { try { localStorage.setItem('todo-expanded', JSON.stringify([...EXPANDED])); } catch { /* private mode */ } };
function setExpanded(id, on) {
  if (on) EXPANDED.add(id); else { EXPANDED.delete(id); if (S.addSub === id) S.addSub = null; }
  saveExpanded();
  render();
}
/** The user's Focus tasks: open, Normal, in a live task list. */
function focusItems() {
  return [...S.focus].map((id) => S.items.get(id)).filter((i) => i && !i.done && stateOf(i) === 'normal' && taskItem(i) && !hiddenByParent(i))
    .sort((a, b) => a.position - b.position || a.created_at - b.created_at);
}
const waitingItems = () => [...S.items.values()].filter((i) => !i.done && stateOf(i) === 'waiting' && taskItem(i) && !hiddenByParent(i))
  .sort((a, b) => (a.state_date || '9999').localeCompare(b.state_date || '9999') || a.position - b.position);
/** Someday: open items in Later without a date (projects first); steps of a project in Someday go with their project. */
const somedayItems = () => [...S.items.values()].filter((i) => !i.done && stateOf(i) === 'later' && !i.state_date && i.kind !== 'reference'
  && taskItem(i) && !hiddenByParent(i)).sort((a, b) => (b.kind === 'project') - (a.kind === 'project') || a.position - b.position || a.created_at - b.created_at);
/** Ids of the fixed lists in the per-device order; ones the stored order lacks (older saves) go last in the default order. */
const FIXED_IDS = ['today', 'inbox', FOCUS_ID, NEXT_ID, PROJECTS_ID];
const fixedOrderIds = () => { const o = (PREFS.fixedOrder || []).filter((id) => FIXED_IDS.includes(id)); return [...o, ...FIXED_IDS.filter((id) => !o.includes(id))]; };
/** The screens of the sidebar and the menu: Inbox, Today, Focus, Next, Projects; their order is a per-device pref. */
const fixedLists = () => {
  if (simple()) return [inbox(), S.lists.get(S.tasksId), showProjects() && PROJECTS].filter((l) => l && !l.deleted);  // Inbox, Tasks, Projects
  const order = fixedOrderIds();
  const ls = [showToday() && TODAY, showFocus() && FOCUS, showNext() && NEXT, showProjects() && PROJECTS, inbox()].filter(Boolean);
  const rank = (l) => order.indexOf(l.virtual ? l.id : 'inbox');
  return ls.sort((a, b) => rank(a) - rank(b));
};
/** Tasks of the Today view: Focus first, then open Normal tasks due today or earlier, then Waiting tasks whose follow-up date has come. */
function todayParts(withFocus = true) {
  const ids = new Set(visibleLists().filter((l) => l.kind === 'tasks').map((l) => l.id));
  const today = ymd(new Date());
  const focus = withFocus ? focusItems().filter((i) => ids.has(i.list_id)) : [];
  const seen = new Set(focus.map((i) => i.id));
  const rest0 = [...S.items.values()].filter((i) => !seen.has(i.id) && !i.deleted && !i.done && ids.has(i.list_id) && stateOf(i) !== 'later' && !hiddenByParent(i)
    && ((i.due && i.due.slice(0, 10) <= today) || (stateOf(i) === 'waiting' && i.state_date && i.state_date <= today)))
    .sort((a, b) => (a.due || a.state_date).localeCompare(b.due || b.state_date) || a.position - b.position || a.created_at - b.created_at);
  // A subtask that is already the next step of a project shown here does not get a row of its own.
  const steps = new Set([...focus, ...rest0].map(nextStep).filter(Boolean).map((k) => k.id));
  const rest = rest0.filter((i) => !steps.has(i.id));
  return { focus, rest };
}
/** Without the Today screen: open To do tasks due today or late, for the top of Next (by due date; not the Inbox, not projects). */
const dueFirst = () => (showToday() ? [] : todayParts(false).rest.filter((i) => stateOf(i) === 'normal' && i.kind !== 'project' && i.list_id !== inbox()?.id));
const todayItems = () => { const t = todayParts(); return [...t.focus, ...t.rest]; };
/** Simple style: the screen the app opens on: the list pinned to the bottom bar, else the Lists screen. */
const startList = () => keptLists().find((l) => l.id === PREFS.tabList) || LISTS;
function currentList() {
  if (simple() && (!S.current || [TODAY_ID, FOCUS_ID, WAITING_ID, NEXT_ID, SOMEDAY_ID, REFERENCE_ID].includes(S.current))) return startList();
  if (S.current === TODAY_ID && showToday()) return TODAY;
  if (S.current === FOCUS_ID && showFocus()) return FOCUS;
  // A saved screen or a link that points at a screen the user has switched off opens Next.
  if ((S.current === TODAY_ID || S.current === FOCUS_ID) && showNext()) return NEXT;
  if (S.current === WAITING_ID && !simple()) return WAITING;
  if ((S.current === NEXT_ID || (S.current && S.current === S.tasksId)) && showNext()) return NEXT;
  if (S.current === PROJECTS_ID && showProjects()) return PROJECTS;
  if (S.current === REFERENCE_ID && showReference()) return REFERENCE;
  if (S.current === SOMEDAY_ID && !simple()) return SOMEDAY;
  if (S.current === LISTS_ID) return LISTS;
  if (S.current?.startsWith?.(PROJECT_PREFIX)) return projectView(S.current.slice(PROJECT_PREFIX.length)) || PROJECTS;
  const l = S.lists.get(S.current);
  return l && !l.deleted && (l.id !== S.tasksId || simple()) ? l : inbox();
}
const itemsOf = (id) => (scopedView(id) ? scoped(rawItemsOf(id)) : rawItemsOf(id));
const rawItemsOf = (id) => id === TODAY_ID ? todayItems() : id === FOCUS_ID ? focusItems() : id === WAITING_ID ? waitingItems()
  : id === NEXT_ID ? proj.nextItems() : id === PROJECTS_ID ? proj.projects() : id === REFERENCE_ID ? referenceItems() : id === SOMEDAY_ID ? somedayItems()
    : id.startsWith(PROJECT_PREFIX) ? (KIDS.get(id.slice(PROJECT_PREFIX.length)) || [])
      : [...S.items.values()].filter((i) => i.list_id === id && !i.deleted);
function colorOf(l) {
  if (!l) return 0;
  if (l.id === TODAY_ID && PREFS.todayColor != null) return PREFS.todayColor;
  if (l.color != null) return l.color;
  if (S.colors[l.id] != null) return S.colors[l.id];
  let x = 0;
  for (const ch of l.id) x = (x * 31 + ch.charCodeAt(0)) >>> 0;
  return x % NCOLORS;
}

/** Known stores (recent local use first, then server order) and last store per item text. */
function storeInfo() {
  if (S.storeCache) return S.storeCache;
  const last = new Map();
  const recent = new Map();
  const canon = new Map(S.storeSet.map((n) => [n.toLowerCase(), n]));
  for (const i of S.items.values()) {
    if (!i.store) continue;
    const t = i.field_ts?.store || i.created_at || 0;
    const key = i.text.toLowerCase();
    const prev = last.get(key);
    if (!prev || t >= prev.t) last.set(key, { store: i.store, t });
    for (const name of splitStores(i.store)) {
      const sk = name.toLowerCase();
      const pr = recent.get(sk);
      if (!pr || t >= pr.t) recent.set(sk, { name: canon.get(sk) || name, t });
    }
  }
  const known = [...recent.values()].sort((a, b) => b.t - a.t).map((x) => x.name);
  const seen = new Set(known.map((k) => k.toLowerCase()));
  for (const s of [...S.storeSet, ...S.serverStores]) if (!seen.has(s.toLowerCase())) { seen.add(s.toLowerCase()); known.push(s); }
  return (S.storeCache = { known, last });
}

// ---------- local writes ----------
/** Changes shown in memory whose IndexedDB write has not finished yet: "entity:id" -> [entity, record]. */
const unwritten = new Map();

/** Put one record into memory (the state maps, the Focus set, the pending set). */
function showRec(entity, rec) {
  if (entity === 'focus') { if (rec.on) S.focus.add(rec.id); else S.focus.delete(rec.id); }
  else { (entity === 'item' ? S.items : S.lists).set(rec.id, rec); S.pending.add(rec.id); }
}

/**
 * Show the changes at once, then write records + outbox entries in one durable transaction and sync.
 * The write can wait behind a running sync transaction (a large pull takes seconds), and the user
 * must see that the change worked. A failed write reloads the state, shows "Not saved" and throws.
 */
async function commit(changes, { render: doRender = true, ts = nextTs() } = {}) {
  // A task that is done, deleted, Waiting or Later leaves the user's Focus.
  const leaving = changes.filter((c) => c.entity === 'item' && S.focus.has(c.id)
    && (c.fields.done === true || c.fields.deleted === true || (c.fields.state && c.fields.state !== 'normal')))
    .map((c) => ({ entity: 'focus', id: c.id, fields: { on: false } }));
  if (leaving.length) changes = [...changes, ...leaving];
  const merged = (cur, c) => {
    const rec = { ...cur, ...c.fields, field_ts: { ...(cur.field_ts || {}) } };
    for (const f in c.fields) rec.field_ts[f] = ts;
    if ('deleted' in c.fields) rec.deleted_at = c.fields.deleted ? ts : null;  // the server sets the same value
    return rec;
  };
  const shown = changes.map((c) => {
    let rec;
    if (c.entity === 'focus') rec = { id: c.id, on: c.fields.on };  // personal flag: no field timestamps, the item id is the key
    else rec = merged((c.entity === 'item' ? S.items : S.lists).get(c.id) || c.base, c);
    showRec(c.entity, rec);
    S.pendingCount++;
    unwritten.set(`${c.entity}:${c.id}`, [c.entity, rec]);
    return rec;
  });
  S.storeCache = null;
  if (doRender) render();
  if (changes.some((c) => c.entity === 'focus')) S.onFocus?.();
  const forget = (i) => { const k = `${changes[i].entity}:${changes[i].id}`; if (unwritten.get(k)?.[1] === shown[i]) unwritten.delete(k); };
  let out;
  try {
    out = await tx(['lists', 'items', 'outbox', 'focus'], 'readwrite', async (s) => {
      const recs = [];
      for (const c of changes) {
        if (c.entity === 'focus') {
          const rec = { id: c.id, on: c.fields.on };
          s.focus.put(rec);
          s.outbox.add({ entity: 'focus', id: c.id, ts, fields: c.fields });
          recs.push(['focus', rec]);
          continue;
        }
        const st = c.entity === 'item' ? s.items : s.lists;
        const rec = merged((await req(st.get(c.id))) || c.base, c);
        st.put(rec);
        s.outbox.add({ entity: c.entity, id: c.id, ts, fields: c.fields });
        recs.push([c.entity, rec]);
      }
      return recs;
    }, true);
  } catch (e) {
    changes.forEach((_, i) => forget(i));
    toast(`Not saved: ${e?.message || e}`, null, 8000);
    await refresh(true);  // drop what was shown but not stored
    throw e;
  }
  let differs = false;
  for (const [i, [entity, rec]] of out.entries()) {
    forget(i);
    if (entity !== 'focus' && (entity === 'item' ? S.items : S.lists).get(rec.id) !== shown[i]) continue;  // a newer commit of this record is shown
    differs ||= JSON.stringify(rec) !== JSON.stringify(shown[i]);
    showRec(entity, rec);
  }
  if (differs) { S.storeCache = null; if (doRender) render(); }
  scheduleSync();
  navigator.serviceWorker?.ready.then((r) => r.sync?.register('todo-outbox')).catch(() => {});
  return ts;
}

// ---------- rendering ----------
function render() {
  KIDS = kidsMap();
  const l = currentList();
  selValidate(l);
  const root = document.documentElement;
  root.dataset.c = colorOf(l);
  const title = l ? (isNextTab(l.id) ? 'Next' : l.name) : 'Lists';
  $('#list-name').textContent = title;
  const open = !l ? 0 : l.id === SOMEDAY_ID ? itemsOf(l.id).length : itemsOf(l.id).filter((i) => !i.done && stateOf(i) !== 'later' && (l.virtual || !parentOf(i))).length;
  $('#mini-name').textContent = title;
  const sub = $('#list-sub');
  const subText = !l ? '' : l.project ? (l.project.goal ? `Goal: ${l.project.goal}` : 'No goal yet')
    : l.id === PROJECTS_ID ? plural(open, 'project', 'projects') : l.id === NEXT_ID ? plural(open, 'next action', 'next actions')
      : l.id === WAITING_ID ? `${plural(open, 'task', 'tasks')} waiting` : l.id === LISTS_ID ? plural(keptLists().length, 'list', 'lists')
        : l.id === REFERENCE_ID ? plural(open, 'note', 'notes') : l.id === SOMEDAY_ID ? plural(open, 'item', 'items')
          : l.kind === 'shopping' ? `${open} to buy` : `${plural(open, 'task', 'tasks')} open`;
  $('#mini-sub').textContent = subText;
  fill(sub,
    l ? h('span', { text: subText }) : 'Loading…',
    l && isShared(l) && h('span', { class: 'tag' }, icon('users'), 'Shared'),
    l && scopedView(l.id) && scopeArea() && h('span', { class: 'tag area-tag', 'data-area-tag': scopeArea(), text: areaName(scopeArea()) }),
  );
  const input = $('#add-input');
  input.placeholder = !l ? 'Add item' : l.kind === 'shopping' ? 'Add an item…' : l.id === TODAY_ID ? 'Add a task for today…' : l.project ? 'Add a step…' : 'Add a task…';
  $('#av-t').textContent = initials(S.user);
  syncDates();
  renderChips(l);
  renderTabs(l);
  renderPick(l);
  renderItems(l);
  root.classList.toggle('tick-right', !!PREFS.tickRight);
  root.classList.toggle('bottom-list', !!PREFS.bottomList);
  // Bottom-anchored list: open a list scrolled to its last item (once per list).
  if (PREFS.bottomList && l && S.bottomFor !== l.id && $('#items .row')) {
    S.bottomFor = l.id;
    const sc = $('#scroll');
    sc.scrollTop = sc.scrollHeight;
  }
  renderSide();
  renderStatus();
  if (l?.id === LISTS_ID) paintNotif();
  updateHint();
  review.paintBadge();
}

/** Avatar status dot (ok / pending / offline) and, if the menu is open, its account line. */
function renderStatus() {
  const state = !navigator.onLine ? 'off' : (S.pendingCount || S.sync.error) ? 'pending' : 'ok';
  const btn = $('#settings-btn');
  btn.dataset.state = state;
  btn.classList.toggle('syncing', S.sync.running && S.pendingCount > 0);
  btn.setAttribute('aria-label', `Menu, ${syncLabel()}`);
  const el = $('#dlg-lists[open] #acct-status') || $('#acct-status');
  if (el) { el.textContent = syncLabel(); el.dataset.state = state; }
}

function syncLabel() {
  const n = S.pendingCount ? ` · ${S.pendingCount} pending` : '';
  if (!navigator.onLine) return `Offline${n}`;
  if (S.sync.running && S.pendingCount) return `Syncing…${n}`;
  if (S.sync.error) return S.pendingCount ? `${S.pendingCount} pending, sync failed` : `Sync failed: ${S.sync.error}`;
  return S.sync.last ? `Synced ${ago(S.sync.last)}${n}` : `Not synced yet${n}`;
}

const ymd = (d) => `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, '0')}-${String(d.getDate()).padStart(2, '0')}`;
/** The coming Monday, as YYYY-MM-DD ("Next week"). */
const nextMondayYmd = () => { const d = new Date(); d.setDate(d.getDate() + ((8 - d.getDay()) % 7 || 7)); return ymd(d); };
const dayYmd = (n) => { const d = new Date(); d.setDate(d.getDate() + n); return ymd(d); };

/** Forget the pending due/remind and any date phrase state (after submit, list switch). */
function resetPend() {
  S.pend = newPend();
  S.auto = null;
  S.dropped.clear();
  S.match = null;
  S.rmatch = null;
  paintHighlight();
}

/** The values picked in the add box that still exist: { context, area, state, project (an item), list }. */
function pendNow() {
  const p = S.pend;
  const project = p.projectId ? S.items.get(p.projectId) : null;
  const list = p.listId ? S.lists.get(p.listId) : null;
  return {
    context: !simple() && contextList().some((c) => c.key === p.context) ? p.context : null,
    area: !simple() && areaList().some((a) => a.key === p.area) ? p.area : null,
    state: !simple() ? p.state : null,
    project: project && !project.done && proj.isProject(project) ? project : null,
    list: list && !list.deleted ? list : null,
  };
}

/** Where the add box puts the new item: a picked project (a step) or list, else the open project, the open list or the Inbox. */
function pendTarget() {
  const pn = pendNow();
  if (pn.project) return { project: pn.project, list: S.lists.get(pn.project.list_id) };
  if (pn.list) return { project: null, list: pn.list };
  const cp = currentList()?.project;  // on a project's screen the add box adds a step
  return cp ? { project: cp, list: S.lists.get(cp.list_id) } : { project: null, list: targetList() };
}

const STATE_CANDS = [{ kind: 'state', name: 'Waiting', value: 'waiting' }, { kind: 'state', name: 'Someday', value: 'later', also: ['Later'] }];
/** Known store names: the user's set first, then the stores in use. */
function storeNames() {
  const have = new Set(S.storeSet.map((k) => k.toLowerCase()));
  return [...S.storeSet, ...storeInfo().known.filter((k) => !have.has(k.toLowerCase()))];
}

/**
 * Suggestions for the word being typed in a text field: a row of buttons under it. `opts.cands()` is what may be offered,
 * `opts.take(c, word)` sets the value and takes the word out, `opts.blocked()` lists date phrases (their words are left alone),
 * `opts.cls` styles the buttons. `opts.time()` gives the date match (or null) for the hour button: with the caret directly at the end of a match
 * that has `alt` (an hour without am/pm), one button "03:00" (kind "time") rewrites the phrase to its explicit 24-hour text. While the row shows: Tab takes the highlighted one, Up and Down move the highlight, Esc hides
 * the row for this word. Call `update()` after the text or the caret changed and `key(e)` from the field's keydown.
 */
function makeSuggest(field, row, { cands, take, blocked = () => [], time = () => null, cls }) {
  let items = [], hi = 0, off = null, cur = null, sig = '', painted = '';
  const word = () => {
    if (document.activeElement !== field) return null;
    const w = wordAtCaret(field.value, field.selectionStart, field.selectionEnd);
    return w && !blocked().some((m) => m && m.start < w.end && m.end > w.start) ? w : null;
  };
  /** The date match whose hour is ambiguous, when the caret is directly at its end; else null. */
  function timeAt() {
    const m = time();
    if (!m?.alt || document.activeElement !== field || field.selectionStart !== field.selectionEnd || field.selectionStart !== m.end) return null;
    return m;
  }
  function paint() {
    const key = `${sig}#${hi}`;
    if (key === painted) return;
    painted = key;
    row.hidden = !items.length;
    fill(row, items.map((c, k) => h('button', { type: 'button', class: `${cls} sug-b`, 'data-sug': c.name, 'data-kind': c.kind, 'data-hi': k === hi ? '1' : null,
      onclick: () => takeAt(k) },
    h('span', { class: 'sug-n', text: c.name }), h('span', { class: 'sug-k', text: c.kind }), k === hi && h('kbd', { class: 'sug-tab', 'aria-hidden': 'true', text: 'Tab' }))));
    const b = row.children[hi];
    if (b && row.scrollWidth > row.clientWidth) row.scrollLeft = Math.max(0, b.offsetLeft - 16);
  }
  function update() {
    const tm = timeAt();
    const w = tm ? { start: tm.start, end: tm.end, word: tm.phrase } : word();
    if (!w || off?.start !== w.start) off = null;
    cur = w;
    items = w && !off ? (tm ? [{ kind: 'time', name: tm.altTime, alt: tm.alt }] : suggest(w.word, cands())) : [];
    const next = `${w?.start}:${items.map((c) => `${c.kind}:${c.name}`).join('|')}`;
    if (next !== sig) { sig = next; hi = 0; }
    paint();
  }
  function takeAt(k) {
    const c = items[k], w = cur;
    if (!c || !w) return;
    items = []; sig = '';
    if (c.kind === 'time') {  // text rewrite only: the date code reads the explicit hour on the next input event
      field.value = field.value.slice(0, w.start) + c.alt + field.value.slice(w.end);
      field.setSelectionRange(w.start + c.alt.length, w.start + c.alt.length);
      field.dispatchEvent(new Event('input'));
    } else take(c, w);
    field.focus({ preventScroll: true });
    update();
  }
  function key(e) {
    if (!items.length || e.isComposing || e.ctrlKey || e.metaKey || e.altKey) return false;
    if (e.key === 'Tab' && !e.shiftKey) { e.preventDefault(); takeAt(hi); return true; }
    if ((e.key === 'ArrowDown' || e.key === 'ArrowUp') && !e.shiftKey) {
      e.preventDefault();
      hi = (hi + (e.key === 'ArrowDown' ? 1 : items.length - 1)) % items.length;
      paint();
      return true;
    }
    if (e.key === 'Escape') { e.preventDefault(); e.stopPropagation(); off = cur; items = []; paint(); return true; }
    return false;
  }
  field.addEventListener('blur', () => setTimeout(() => { if (document.activeElement !== field) { items = []; sig = ''; paint(); } }, 200));
  row.addEventListener('mousedown', (e) => e.preventDefault());  // a tap must not take the focus from the field
  return { update, key, items: () => items };
}

/** `v` without the word `w`, spaces tidied, plus `add` where the word was: { text, caret }. */
function swapWord(v, w, add = '') {
  const left = v.slice(0, w.start).trimEnd(), right = v.slice(w.end).trimStart();
  const head = left && add ? `${left} ${add}` : left + add;
  return { text: head && right ? `${head} ${right}` : head + right, caret: head.length };
}

/** What the add box may offer for the word being typed. */
function addCands() {
  const t = pendTarget();
  const l = t.list;
  if (!l) return [];
  const have = extractTags(input.value).tags;
  const tags = knownTags().filter((x) => !have.includes(x)).map((name) => ({ kind: 'tag', name }));
  if (l.kind === 'shopping') {
    const on = splitStores(S.chip || autoStore()).map((k) => k.toLowerCase());
    return [...storeNames().filter((k) => !on.includes(k.toLowerCase())).map((name) => ({ kind: 'store', name })), ...tags];
  }
  const out = [];
  if (!simple()) {
    out.push(...contextList().filter((c) => c.key !== S.pend.context).map((c) => ({ kind: 'context', name: c.name, key: c.key })));
    if (!t.project) out.push(...areaList().filter((a) => a.key !== S.pend.area).map((a) => ({ kind: 'area', name: a.name, key: a.key })));
    if (showProjects()) out.push(...proj.projects().filter((p) => p.id !== t.project?.id).map((p) => ({ kind: 'project', name: proj.name(p), id: p.id })));
  }
  out.push(...tags);
  out.push(...targetLists().filter((x) => x.kind === 'tasks' && x.id !== S.pend.listId && (t.project || x.id !== l.id)).map((x) => ({ kind: 'list', name: listLabel(x), id: x.id })));
  if (!simple()) out.push(...STATE_CANDS.filter((c) => c.value !== S.pend.state));
  return out;
}

/** Take a suggestion in the add box: the word leaves the text and the value is set as its chip would. */
function takeAdd(c, w) {
  const r = swapWord(input.value, w, c.kind === 'tag' ? `#${c.name}` : '');
  input.value = r.text;
  input.setSelectionRange(r.caret, r.caret);
  if (c.kind === 'context') S.pend.context = c.key;
  else if (c.kind === 'area') S.pend.area = c.key;
  else if (c.kind === 'state') S.pend.state = c.value;
  else if (c.kind === 'list') { S.pend.listId = c.id; S.pend.projectId = null; }
  else if (c.kind === 'project') { S.pend.projectId = c.id; S.pend.listId = null; }
  else if (c.kind === 'store') S.chip = joinStores([...splitStores(S.chip || autoStore()), c.name]);
  input.dispatchEvent(new Event('input'));
  renderChips(currentList());
  updateHint();
}

/** `text` without the date and repeat phrases (each may be null); spaces collapsed. */
function stripMatches(text, ...ms) {
  let s = text;
  for (const m of ms.filter(Boolean).sort((a, b) => b.start - a.start)) s = `${s.slice(0, m.start)} ${s.slice(m.end)}`;
  s = s.replace(/\s+/g, ' ').trim();
  return s || text.trim();
}

/**
 * Date phrase in the add box (tasks only): find it, fill S.pend from it and paint the highlight.
 * Values the parser set earlier are replaced; values the user set by hand are kept.
 * Returns true when the chips need a redraw.
 */
function syncDates() {
  const before = JSON.stringify([S.pend, S.auto]);
  const l = currentList();
  const text = input.value;
  const tasks = l?.kind === 'tasks' && text;
  const rfound = tasks ? findRepeat(text, S.dropped) : null;
  const found = tasks ? findOne(text, rfound) : null;
  if (S.auto) {
    if (S.pend.due === S.auto.due) S.pend.due = null;
    if (S.pend.remind === S.auto.remind) S.pend.remind = null;
    if (S.pend.repeat === S.auto.repeat) S.pend.repeat = null;
    S.auto = null;
  }
  S.match = found;
  S.rmatch = rfound;
  if (found || rfound) {
    const auto = { due: null, remind: null, repeat: null };
    if (found) {
      const remind = found.remind ? toUtcIso(found.remind.getTime()) : null;
      if (S.pend.due == null) S.pend.due = auto.due = found.due;
      if (remind && S.pend.remind == null) S.pend.remind = auto.remind = remind;
    }
    if (rfound && S.pend.repeat == null) {
      S.pend.repeat = auto.repeat = rfound.rule;
      if (S.pend.due == null) S.pend.due = auto.due = firstOccurrence(rfound.rule, ymd(new Date()));
    }
    S.auto = auto;
  }
  paintHighlight();
  return before !== JSON.stringify([S.pend, S.auto]);
}

function findOne(text, rfound, dropped = S.dropped) {
  // blank out the repeat phrase so "every monday" is not read as the date "monday"
  const masked = rfound ? text.slice(0, rfound.start) + ' '.repeat(rfound.end - rfound.start) + text.slice(rfound.end) : text;
  const m = parseDate(masked, new Date(), dropped);
  // forget drops whose phrase is gone from the text
  const low = text.toLowerCase();
  for (const p of [...dropped]) if (!low.includes(p)) dropped.delete(p);
  return m;
}

/** Drop the current date phrase: it stays as plain text and is not parsed again until it changes. */
function dropMatch() {
  if (!S.match) return;
  S.dropped.add(S.match.phrase.toLowerCase());
  syncDates();
  renderChips(currentList());
}

function paintHighlight() {
  const el = $('#add-hl-in');
  if (!el) return;
  const v = input.value;
  const parts = [];
  let at = 0;
  for (const m of [S.match, S.rmatch].filter(Boolean).sort((a, b) => a.start - b.start)) {
    parts.push(document.createTextNode(v.slice(at, m.start)), h('mark', { text: v.slice(m.start, m.end) }));
    at = m.end;
  }
  parts.push(document.createTextNode(v.slice(at)));
  el.replaceChildren(...parts);
  growAdd();
  el.style.transform = `translateY(${-input.scrollTop}px)`;
}

/** Size the add field to its wrapped text (the CSS caps it at 5 lines). */
function growAdd() {
  input.style.height = 'auto';
  if (input.scrollHeight) document.body.classList.toggle('add-multi', input.scrollHeight > 44); // the hint pill would cover wrapped text
  if (input.scrollHeight) input.style.height = `${input.scrollHeight}px`; // 0 while the field is hidden
}

/** Remembered store for the typed text, when nothing else decides the store and it is not switched off. */
function autoStore() {
  const l = currentList();
  const v = $('#add-input').value;
  if (l?.kind !== 'shopping' || !v.trim() || S.chip) return null;
  const p = parseQuickAdd(v, storeInfo().known);
  if (!p || p.store) return null;
  const key = p.text.toLowerCase();
  if (S.noAuto === key) return null;
  return storeInfo().last.get(key)?.store || null;
}

/** The unfinished `@word` at the very end of the add box ("carrots @ho" -> "ho", "@" -> ""), else null. */
function partialStore() {
  const m = /(?:^|\s)@([^\s,@]*)$/.exec($('#add-input').value);
  return m ? m[1] : null;
}

/** The last plain word of the add box when it starts a known store name ("milk ho" -> {word: "ho",
 *  stores: ["Hofer"]}); needs another word before it and at least 2 letters. Else null. */
function bareStore() {
  if (partialStore() != null) return null;
  const m = /\S\s+([^\s,@#]{2,})$/.exec($('#add-input').value);
  if (!m) return null;
  const w = m[1].toLowerCase();
  const have = new Set(S.storeSet.map((k) => k.toLowerCase()));
  const all = [...S.storeSet, ...storeInfo().known.filter((k) => !have.has(k.toLowerCase()))];
  const stores = all.filter((k) => k.toLowerCase().startsWith(w) && k.toLowerCase() !== w);
  return stores.length ? { word: m[1], stores } : null;
}

/** Tags parsed from the add box, shown as chips; a tap takes the tag out of the text. */
function tagChips() {
  const tags = extractTags($('#add-input').value).tags;
  S.tagsShown = tags.join(' ');
  return tags.map((t) => h('button', { type: 'button', class: 'chip tag-chip', 'aria-pressed': 'true', 'data-tagchip': t },
    `#${t}`, h('span', { class: 'chip-x', 'aria-hidden': 'true', text: '×' })));
}

let addSug = null;  // the suggestions of the add box (set where the add box events are)

function renderChips(l) {
  const box = $('#chips');
  if (!l) { box.hidden = true; return; }
  const more = h('button', { type: 'button', class: 'chip', 'data-more': '1' }, 'More…');
  if (l.kind !== 'shopping') {
    box.hidden = false;
    if (S.remindOpen) { fill(box, ...remindPickChips()); return; }
    const chip = (key, label, on) => h('button', { type: 'button', class: 'chip', 'aria-pressed': String(on), 'data-task': key },
      on && icon('check'), label, on && key !== 'remind' && S.auto?.due != null && S.pend.due === S.auto.due && h('span', { class: 'chip-x', 'aria-hidden': 'true', text: '×' }));
    const pn = pendNow();
    const pendChip = (key, label) => h('button', { type: 'button', class: 'chip', 'aria-pressed': 'true', 'data-pend': key },
      icon('check'), label, h('span', { class: 'chip-x', 'aria-hidden': 'true', text: '×' }));
    fill(box,
      ...tagChips(),
      pn.context && pendChip('context', contextName(pn.context)),
      pn.area && pendChip('area', areaName(pn.area)),
      pn.state && pendChip('state', pn.state === 'waiting' ? 'Waiting' : 'Someday'),
      pn.project && pendChip('project', clip(proj.name(pn.project), 24)),
      pn.list && pendChip('list', clip(listLabel(pn.list), 24)),
      chip('today', 'Today', S.pend.due === dayYmd(0)),
      chip('tomorrow', 'Tomorrow', S.pend.due === dayYmd(1)),
      S.pend.due && S.pend.due !== dayYmd(0) && S.pend.due !== dayYmd(1) && chip('due', dueInfo(S.pend.due)[0], true),
      h('button', { type: 'button', class: 'chip', 'aria-pressed': String(!!S.pend.remind), 'data-task': 'remind' },
        icon('bell'), S.pend.remind ? remindLabel(S.pend.remind) : 'Remind',
        S.auto?.remind && S.pend.remind === S.auto.remind && h('span', { class: 'chip-x', 'aria-hidden': 'true', text: '×' })),
      S.pend.repeat && h('button', { type: 'button', class: 'chip', 'aria-pressed': 'true', 'data-task': 'repeat' },
        icon('repeat'), describeRepeat(S.pend.repeat),
        S.auto?.repeat && S.pend.repeat === S.auto.repeat && h('span', { class: 'chip-x', 'aria-hidden': 'true', text: '×' })),
      more);
    return;
  }
  S.chipsText = !!$('#add-input').value.trim();
  if (!S.chipsText) { box.hidden = true; return; }
  const fixed = S.storeSet;
  const have = new Set(fixed.map((k) => k.toLowerCase()));
  let known = [...fixed, ...storeInfo().known.filter((k) => !have.has(k.toLowerCase())).slice(0, 8)];
  const part = partialStore();
  S.partialShown = part;
  if (part) {
    const w = part.toLowerCase();
    const all = [...fixed, ...storeInfo().known.filter((k) => !have.has(k.toLowerCase()))];
    const hit = all.filter((k) => k.toLowerCase().includes(w));
    known = [...hit.filter((k) => k.toLowerCase().startsWith(w)), ...hit.filter((k) => !k.toLowerCase().startsWith(w))];
  } else if (part === '') known = [...fixed, ...storeInfo().known.filter((k) => !have.has(k.toLowerCase()))];
  const bare = bareStore();
  S.bareShown = bare?.word.toLowerCase() || null;
  if (bare) known = bare.stores;
  box.hidden = false;
  const auto = autoStore();
  S.autoShown = auto;
  const chosen = splitStores(S.chip || auto);
  if (part == null) for (const c of chosen) if (!known.some((k) => k.toLowerCase() === c.toLowerCase())) known.splice(fixed.length, 0, c);
  const chosenKeys = new Set(chosen.map((c) => c.toLowerCase()));
  const inRow = new Set(addSug?.items().filter((c) => c.kind === 'store').map((c) => c.name.toLowerCase()));  // the suggestion row shows these
  S.sugShown = [...inRow].join('|');
  known = known.filter((k) => !inRow.has(k.toLowerCase()));
  fill(box, ...tagChips(), ...known.map((name) => {
    const on = chosenKeys.has(name.toLowerCase());
    return h('button', { type: 'button', class: 'chip', 'aria-pressed': String(on), 'data-store': name },
      on && icon('check'), name);
  }), more);
}

/** True when the task's reminder has fired and the task is still open. */
const reminderFired = (i) => !!i && !i.deleted && !i.done && !!i.remind_at && new Date(i.remind_at).getTime() <= Date.now();

/** Notification tap: show the task itself (its list, scrolled to and flashed), then its postpone or edit sheet.
 *  Tries again for a few seconds when the task has not synced to this device yet. */
function goToItem(id, tries = 10) {
  const i = S.items.get(id);
  if (!i || i.deleted) { if (tries > 0) setTimeout(() => goToItem(id, tries - 1), 500); return; }
  if (S.lists.has(i.list_id) && S.current !== i.list_id) switchList(i.list_id);
  const par = parentOf(i);
  if (par && !EXPANDED.has(par.id)) { EXPANDED.add(par.id); saveExpanded(); render(); }
  requestAnimationFrame(() => {
    const row = document.querySelector(`.row[data-id="${CSS.escape(id)}"]`);
    if (row) {
      row.scrollIntoView({ block: 'center', behavior: 'smooth' });
      row.classList.remove('flash'); void row.offsetWidth; row.classList.add('flash');
    }
    if (document.querySelector('dialog[open]')) return;
    if (reminderFired(i)) openPostpone(id); else if (!i.done) openEdit(id);
  });
}

/** "Remind me again" sheet for a task whose reminder has fired. Sets only remind_at; the toast can undo it. */
function openPostpone(id) {
  const i = S.items.get(id);
  if (!reminderFired(i)) return false;
  const prev = i.remind_at;
  const set = async (t) => {
    $('#dlg-lists').close();
    const iso = toUtcIso(t);
    await commit([{ entity: 'item', id, fields: { remind_at: iso } }]);
    const lbl = remindLabel(iso);
    toast(`Reminder ${lbl.startsWith('Today ') ? lbl.slice(6) : lbl}`,
      { label: 'Undo', run: () => commit([{ entity: 'item', id, fields: { remind_at: prev } }]) });
  };
  const now = Date.now();
  const btn = (label, key, run) => h('li', null, h('button', { type: 'button', class: 'menu-btn', 'data-postpone': key, onclick: run }, h('span', { class: 'name', text: label })));
  const pick = h('input', { type: 'datetime-local', name: 'postpone-pick', 'aria-label': 'Reminder date and time', hidden: true,
    onchange: (e) => { if (e.target.value) set(new Date(e.target.value).getTime()); } });
  openSheet('#dlg-lists', (body) => fill(body,
    h('h2', { class: 'pp-title', text: i.text }),
    h('p', { class: 'hint-txt', text: 'Remind me again' }),
    h('ul', { class: 'menu', id: 'postpone-menu' },
      btn('In 30 min', '30m', () => set(now + 30 * 6e4)),
      btn('In 1 hour', '1h', () => set(now + 36e5)),
      btn('In 3 hours', '3h', () => set(now + 3 * 36e5)),
      btn('Tomorrow 9:00', 'tomorrow', () => set(atLocal(1, 9))),
      btn('Pick…', 'pick', () => {
        pick.value = toLocalInput(now + 36e5);
        pick.hidden = false; pick.focus(); pick.showPicker?.();
      }),
      btn('Not now', 'close', () => $('#dlg-lists').close())),
    pick));
  return true;
}

/** The reminder quick picks shown in the dock while the bell chip is open. */
function remindPickChips() {
  const now = Date.now();
  const set = (t) => { S.pend.remind = t == null ? null : toUtcIso(t); S.remindOpen = false; renderChips(currentList()); };
  const btn = (label, key, run) => h('button', { type: 'button', class: 'chip', 'data-remind': key, onclick: run }, label);
  const pick = h('input', { type: 'datetime-local', class: 'chip-pick', 'aria-label': 'Reminder date and time', hidden: true });
  pick.addEventListener('change', () => { if (pick.value) set(new Date(pick.value).getTime()); });
  return [
    btn('‹', 'back', () => { S.remindOpen = false; renderChips(currentList()); }),
    btn('In 1 hour', '1h', () => set(now + 36e5)),
    atLocal(0, 18) > now && btn('Today 18:00', 'today', () => set(atLocal(0, 18))),
    btn('Tomorrow 9:00', 'tomorrow', () => set(atLocal(1, 9))),
    btn('Pick…', 'pick', () => {
      pick.value = toLocalInput(S.pend.remind ? new Date(S.pend.remind).getTime() : atLocal(1, 9));
      pick.hidden = false;
      pick.focus();
      pick.showPicker?.();
    }),
    S.pend.remind && btn('Clear', 'clear', () => set(null)),
    pick,
  ];
}

function renderPick(l) {
  const box = $('#share-pick');
  if (!S.shareText || !l) { box.hidden = true; return; }
  box.hidden = false;
  fill(box, h('span', { class: 'pick-label', text: 'Add to' }), ...visibleLists().filter((x) => x.id !== S.tasksId).map((x) =>
    h('button', { type: 'button', class: 'chip', 'data-c': colorOf(x), 'data-list': x.id,
      'aria-pressed': String(x.id === l.id) }, x.id === l.id && icon('check'), x.name)));
}

const fmtDate = (d) => d.toLocaleDateString(undefined, { weekday: 'short', day: 'numeric', month: 'short' });
function dueInfo(due) {
  const [y, m, d] = due.split('-').map(Number);
  const dt = new Date(y, m - 1, d);
  const today = new Date(); today.setHours(0, 0, 0, 0);
  const diff = Math.round((dt - today) / 864e5);
  if (diff === 0) return ['Today', 'due today'];
  if (diff === 1) return ['Tomorrow', 'due'];
  if (diff === -1) return ['Yesterday', 'due late'];
  return [fmtDate(dt), diff < 0 ? 'due late' : 'due'];
}

const hm = (d) => `${d.getHours()}:${String(d.getMinutes()).padStart(2, '0')}`;
/** "Today 17:00", "Tomorrow 9:00", "Tue 9:00" (within a week) or "Tue 24 Nov 9:00", in local time. */
function remindLabel(iso) {
  const d = new Date(iso);
  const day = new Date(d); day.setHours(0, 0, 0, 0);
  const today = new Date(); today.setHours(0, 0, 0, 0);
  const diff = Math.round((day - today) / 864e5);
  let when;
  if (diff === 0) when = 'Today';
  else if (diff === 1) when = 'Tomorrow';
  else if (diff > 1 && diff < 7) when = d.toLocaleDateString(undefined, { weekday: 'short' });
  else when = fmtDate(d);
  return `${when} ${hm(d)}`;
}
/** UTC timestamp as the contract wants it: whole seconds, trailing Z. */
const toUtcIso = (t) => new Date(Math.floor(t / 1000) * 1000).toISOString().replace('.000Z', 'Z');
const atLocal = (days, hour) => { const d = new Date(); d.setDate(d.getDate() + days); d.setHours(hour, 0, 0, 0); return d.getTime(); };
const toLocalInput = (t) => {
  const d = new Date(t), p = (n) => String(n).padStart(2, '0');
  return `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())}T${p(d.getHours())}:${p(d.getMinutes())}`;
};

// ---------- push notifications ----------
const pushSupported = () => 'serviceWorker' in navigator && 'PushManager' in window && 'Notification' in window;
const b64ToBytes = (b64) => Uint8Array.from(atob(b64.replace(/-/g, '+').replace(/_/g, '/').padEnd(Math.ceil(b64.length / 4) * 4, '=')), (c) => c.charCodeAt(0));

/** 'on' | 'off' | 'denied' | 'unsupported': what this browser would do with a reminder right now. */
async function pushState() {
  if (!pushSupported()) return 'unsupported';
  if (Notification.permission === 'denied') return 'denied';
  if (Notification.permission !== 'granted') return 'off';
  const sub = await (await navigator.serviceWorker.ready).pushManager.getSubscription();
  return sub ? 'on' : 'off';
}

/** Ask for permission if needed, subscribe and register the subscription with the server. Returns the new pushState. */
async function enablePush() {
  if (!pushSupported()) return 'unsupported';
  if (Notification.permission === 'default') await Notification.requestPermission();
  if (Notification.permission !== 'granted') return pushState();
  const reg = await navigator.serviceWorker.ready;
  let sub = await reg.pushManager.getSubscription();
  if (!sub) {
    const { key } = await api('api/push/key');
    sub = await reg.pushManager.subscribe({ userVisibleOnly: true, applicationServerKey: b64ToBytes(key) });
  }
  await api('api/push/subscribe', { method: 'POST', body: { ...sub.toJSON(), app: 'todo' } });
  return 'on';
}

/** All tags in use, for suggestions. */
function knownTags() {
  const n = new Map();
  for (const i of S.items.values()) if (!i.deleted) for (const t of i.tags || []) n.set(t, (n.get(t) || 0) + 1);
  return [...n.keys()].sort((a, b) => n.get(b) - n.get(a) || a.localeCompare(b));
}

// Collapsed tag groups, remembered per device as "listId|tag".
const COLLAPSED = new Set();
try { for (const k of JSON.parse(localStorage.getItem('todo-tags-collapsed') || '[]')) COLLAPSED.add(k); } catch { /* none */ }
function toggleTagGroup(listId, tag) {
  const k = `${listId}|${tag}`;
  if (!COLLAPSED.delete(k)) COLLAPSED.add(k);
  try { localStorage.setItem('todo-tags-collapsed', JSON.stringify([...COLLAPSED])); } catch { /* private mode */ }
  render();
}

/** Text as DOM nodes: links become <a> (new tab), everything else stays text. */
function linkNodes(text) {
  return splitLinks(text).map((p) => p.href
    ? h('a', { class: 'lnk', href: p.href, target: '_blank', rel: 'noopener noreferrer', text: p.text })
    : p.text);
}

/**
 * One row. `o.sub`: a subtask row inside an expanded project. `o.crumb`: show "Parent › text" (a subtask in a
 * Focus, Waiting or Today view). `o.next`: a project in such a view: "Project → next step"; the tick completes the step.
 */
function itemRow(i, l, group = '', showList = false, o = {}) {
  const meta = [];
  const kids = KIDS.get(i.id);
  const doneKids = kids ? kids.filter((k) => k.done).length : 0;
  const inView = !!(o.next || o.crumb || l.virtual || showList);
  if (kids && inView) meta.push(h('span', { class: 'prog-n', text: `${doneKids}/${kids.length}` }));
  if (showList && l.id !== S.tasksId) meta.push(h('span', { class: 'rlist', text: l.name }));
  if (showFocus() && l.kind === 'tasks' && !i.done && (S.focus.has(i.id) || o.projFocus) && stateOf(i) === 'normal') meta.push(h('span', { class: 'focusmark', 'data-focus': '1', title: 'In your Focus', 'aria-label': 'In your Focus', text: '★' }));
  if (l.kind === 'tasks' && !i.done && stateOf(i) === 'waiting') {
    meta.push(h('span', { class: 'statelbl waiting', 'data-state': 'waiting', text: i.waiting_for ? `Waiting: ${i.waiting_for}` : 'Waiting' }));
    if (i.state_date) {
      const [t, c] = dueInfo(i.state_date);
      meta.push(h('span', { class: `statedate${!showToday() && c !== 'due' ? ` ${c}` : ''}`, text: `follow up ${t}` }));  // a follow-up that is due stands out where there is no Today
    }
  }
  if (l.kind === 'tasks' && !i.done && stateOf(i) === 'later') {
    meta.push(h('span', { class: 'statelbl later', 'data-state': 'later', text: i.state_date ? `Later: ${dueInfo(i.state_date)[0]}` : 'Someday' }));
  }
  if (l.kind === 'tasks' && !i.done && hasContexts() && contextName(i.context) && !(scopeContext() && isNextTab(currentList()?.id))) {
    meta.push(h('span', { class: 'tag ctx-tag', 'data-context': i.context, text: contextName(i.context) }));  // a picked place on Next already says it
  }
  if (l.kind === 'tasks' && i.due) { const [t, c] = dueInfo(i.due); meta.push(h('span', { class: c, text: t })); }
  if (l.kind === 'tasks' && i.repeat && !i.done) meta.push(h('span', { class: 'rep', title: describeRepeat(i.repeat), 'aria-label': describeRepeat(i.repeat) }, icon('repeat')));
  if (l.kind === 'tasks' && i.remind_at && !i.done) {
    const late = new Date(i.remind_at).getTime() <= Date.now();
    meta.push(h('span', { class: `remind${late ? ' late' : ''}`, ...(late ? { 'data-act': 'postpone', role: 'button', title: 'Remind me again', 'aria-label': 'Remind me again' } : {}) }, icon('bell'), remindLabel(i.remind_at),
      i.remind_email && h('span', { class: 'rmail', 'data-mail': 'on', title: 'Also by email', 'aria-label': 'Also by email', text: '✉️' })));
  }
  if (i.done && i.store && l.kind === 'shopping') meta.push(h('span', { text: splitStores(i.store).join(', ') }));
  for (const t of i.tags || []) meta.push(h('span', { class: 'tagpill', 'data-act': 'tag-toggle', 'data-tag': t, text: `#${t}` }));
  if (i.notes) meta.push(h('span', { class: 'note' }, linkNodes(i.notes.split('\n')[0])));
  const parent = o.crumb && parentOf(i);
  const tickLabel = o.next ? `Complete next step "${o.next.text}"` : i.done ? `Mark "${i.text}" not done` : `Mark "${i.text}" done`;
  const project = parent && proj.isProject(parent) ? parent : null;  // a plain task with subtasks (shared list) is no project: its name stays text
  const text = o.next
    ? [linkNodes(i.text), h('span', { class: 'arrow', text: ' → ' }), h('span', { class: 'nextstep' }, linkNodes(o.next.text))]
    : parent ? [h('span', { class: 'crumb' }, project
      ? h('span', { class: 'crumb-p', 'data-act': 'go-project', 'data-pid': project.id, role: 'link', title: 'Open the project (g p)', text: proj.name(project) })
      : parent.name || parent.text, ' › '), linkNodes(i.text)] : linkNodes(i.text);
  const expanded = !!kids && EXPANDED.has(i.id);
  return h('li', { class: `row${o.sub ? ' subrow' : ''}${kids ? ' proj' : ''}${o.sub && i.done ? ' is-done' : ''}${S.pending.has(i.id) ? ' pending' : ''}${S.sel?.has(i.id) ? ' selected' : ''}`, 'data-id': i.id, 'data-k': group && splitStores(i.store).length > 1 ? `${i.id}|${group}` : i.id,
    ...(quickSwipe(i, l) ? { 'data-quick': '1' } : {}), ...(o.next ? { 'data-next': o.next.id } : {}), ...(o.sub ? { 'data-parent': i.parent_id } : {}) },
    h('div', { class: 'swipe-bg', 'aria-hidden': 'true' },
      h('span', { class: 'l' }, icon('check'), i.done ? 'Undo' : 'Done'),
      quickSwipe(i, l) ? h('span', { class: 'r' }, 'Later, Waiting…', icon('more')) : h('span', { class: 'r' }, 'Delete', icon('trash'))),
    h('div', { class: 'row-in' },
      h('button', { type: 'button', class: `tick${o.next ? ' tick-next' : ''}`, 'data-act': 'tick', 'aria-label': tickLabel, title: o.next ? tickLabel : null }, icon('check')),
      h('button', { type: 'button', class: 'body', 'data-act': 'edit' },
        h('span', { class: 't' }, text),
        meta.length > 0 && h('span', { class: 'meta' }, meta)),
      kids && !inView && h('button', { type: 'button', class: 'prog', 'data-act': 'expand', 'aria-expanded': String(expanded),
        'aria-label': `${doneKids} of ${kids.length} subtasks done, ${expanded ? 'hide' : 'show'}` }, icon('chev'), h('span', { text: `${doneKids}/${kids.length}` }))));
}

/** The row of a task and, when it is an expanded project, its subtasks and the "Add subtask" row. */
function rowsFor(i, l, group = '') {
  const out = [itemRow(i, l, group)];
  const kids = KIDS.get(i.id);
  if (S.addSub === i.id || (kids && EXPANDED.has(i.id))) {
    for (const k of kids || []) out.push(itemRow(k, l, '', false, { sub: true }));
    if (l.kind === 'tasks' && !(isOwnList(l) && !proj.isProject(i))) out.push(addSubRow(i));
  }
  return out;
}

function addSubRow(p) {
  return h('li', { class: 'row-add', 'data-k': `addsub:${p.id}` }, S.addSub === p.id
    ? h('input', { class: 'addsub-in', name: 'subtask', autocomplete: 'off', placeholder: 'Add subtask…', 'aria-label': 'Add subtask', 'data-parent': p.id })
    : h('button', { type: 'button', class: 'addsub-btn', 'data-act': 'addsub', 'data-parent': p.id }, icon('plus'), 'Add subtask'));
}

/** "Make it a project": a plain task of the Inbox or Tasks list becomes a project (in Tasks) and opens, so steps can be added. */
async function makeProject(id) {
  const i = S.items.get(id);
  if (!i || i.deleted || parentOf(i) || proj.isProject(i) || S.lists.get(i.list_id)?.kind !== 'tasks') return;
  const T = await clarify.ensureTasks();
  if (!T) { toast('Single tasks could not be set up. Connect to the server once, then try again.'); return; }
  const was = { kind: i.kind || 'task', name: i.name ?? null, list_id: i.list_id };
  await commit([{ entity: 'item', id, fields: { kind: 'project', name: (i.name || i.text).slice(0, 200), list_id: T } }]);
  toast(`Project: ${clip(i.text)}`, { label: 'Undo', run: () => commit([{ entity: 'item', id, fields: was }]) });
  switchList(PROJECT_PREFIX + id, 1);
  S.addSubFocus = true;
  setTimeout(() => $('#items .step-add .addsub-in')?.focus({ preventScroll: true }), 60);
}

/** Start typing a subtask under a task: opens its project in the list. A plain task of the Inbox or Tasks list becomes a project instead. */
function startAddSub(id) {
  const i = S.items.get(id);
  if (!i || i.deleted || parentOf(i) || S.lists.get(i.list_id)?.kind !== 'tasks') return;
  if (isOwnList(S.lists.get(i.list_id)) && !proj.isProject(i)) { if (!i.done) makeProject(id); return; }
  if (currentList()?.id !== i.list_id) switchList(i.list_id);
  if (i.done) S.doneOpen = true;
  if (stateOf(i) === 'later') S.laterOpen = true;
  EXPANDED.add(id);
  saveExpanded();
  S.addSub = id;
  S.addSubFocus = true;
  render();
}

async function addSubtask(p, raw) {
  const { text, tags } = extractTags(raw.trim());
  if (!text) return;
  const id = uuid();
  const ts = nextTs();
  const fields = { list_id: p.list_id, text, parent_id: p.id };
  if (tags.length) fields.tags = tags;
  const base = { id, list_id: p.list_id, text, store: null, tags: tags.length ? tags : null, notes: '', done: false, done_at: null, due: null,
    remind_at: null, repeat: null, parent_id: p.id, position: ts, deleted: false, created_by: S.user?.id ?? null, created_at: ts };
  EXPANDED.add(p.id);
  saveExpanded();
  S.fresh.add(id);
  S.addSubFocus = true;
  // A task of the Inbox or Tasks list that gets its first subtask becomes a project (the server does the same);
  // in any other list (shopping, checklists, shared lists) the subtasks stay plain subtasks.
  const promote = p.kind === 'project' || !isOwnList(S.lists.get(p.list_id)) ? [] : [{ entity: 'item', id: p.id, fields: { kind: 'project', ...(p.name ? {} : { name: p.text.slice(0, 200) }) } }];
  commit([...promote, { entity: 'item', id, fields, base }], { ts }).catch(() => {});  // shown at once; commit reports a failed write
}

/** Keys o, Right and Left on a row: open or close a project. Returns false when the row has nothing to open, or the id to move the cursor to. */
function expandKey(id, want) {
  const i = S.items.get(id);
  if (!i || currentList()?.virtual) return false;
  const p = parentOf(i);
  if (p) { if (want === true) return true; setExpanded(p.id, false); return p.id; }
  if (!KIDS.get(id)?.length) return false;
  setExpanded(id, want ?? !EXPANDED.has(id));
  return true;
}

/** A keyboard key shown on a button; the CSS shows it on laptops only. */
const keyHint = (text) => h('kbd', { class: 'kh', 'aria-hidden': 'true', text });

/** The letter after `c` for each context: the first letter of its name not taken yet (`a` is All). */
function contextKeys() {
  const used = new Set(['a']);
  return new Map(contextList().map((c) => {
    const letter = [...fold(c.name)].find((ch) => /[a-z0-9]/.test(ch) && !used.has(ch));
    if (letter) used.add(letter);
    return [c.key, letter];
  }));
}

/** The items of one tab of Next, with the area switch applied, before the context filter. */
const tabItems = (id) => scoped({ [NEXT_ID]: () => proj.nextItems(), [WAITING_ID]: waitingItems, [SOMEDAY_ID]: somedayItems }[id]());

/** Tabs of Next: All and one chip per place; a picked place also shows the tasks that fit anywhere. Hidden without contexts. */
function contextBar(tab) {
  const cur = scopeContext();
  const its = tabItems(tab);
  const keys = contextKeys();
  return h('div', { class: 'area-sw ctx-sw', role: 'group', 'aria-label': 'Context', 'data-k': 'ctxbar' },
    [['', 'All'], ...contextList().map((c) => [c.key, c.name])].map(([k, n]) => {
      const letter = k ? keys.get(k) : 'a';
      return h('button', { type: 'button', class: 'asw-b', 'data-ctx': k, 'aria-pressed': String(cur === k),
        title: k ? `Show ${n} and tasks that fit anywhere` : 'Show every place', onclick: () => setPref('context', k) },
      h('span', { class: 'ctx-n', text: n }), h('b', { class: 'count', text: String(k ? its.filter((i) => !i.context || i.context === k).length : its.length) }),
      letter && keyHint(`c ${letter}`));
    }));
}

/** The three tabs at the top of Next: the same tasks and project steps, grouped by state. */
function nextTabs(cur) {
  return h('div', { class: 'ntabs', role: 'tablist', 'aria-label': 'Next, Waiting, Someday', 'data-k': 'ntabs' }, NEXT_TABS.map(([id, name]) =>
    h('button', { type: 'button', class: 'ntab', role: 'tab', 'data-ntab': id, 'aria-selected': String(id === cur),
      onclick: () => { if (id !== currentList()?.id) switchList(id); } },
    h('span', { text: name }), h('b', { class: 'count', text: String(tabItems(id).length) }), keyHint(`g ${name[0].toLowerCase()}`))));
}

const viewOpts = (i) => ({ next: KIDS.has(i.id) ? nextStep(i) : null, crumb: !!i.parent_id });

function buildItems(l) {
  const frag = document.createDocumentFragment();
  if (!l) {
    frag.append(h('div', { class: 'empty' }, icon('sun'), h('h2', { text: 'Loading your lists' }),
      h('p', { text: 'This takes a moment the first time.' })));
    return frag;
  }
  if (l.id === FOCUS_ID) {
    const its = scoped(focusItems());
    if (!its.length) frag.append(h('div', { class: 'empty' }, icon('sun'), h('h2', { text: 'Nothing in Focus' }),
      h('p', null, ['Select a task and press ', h('kbd', { text: 'f' }), ' to put it here.'])));
    for (const x of visibleLists()) {
      const mine = its.filter((i) => i.list_id === x.id);
      if (!mine.length) continue;
      frag.append(h('section', { class: 'group focus-group', 'data-list': x.id },
        h('h2', { class: 'ghead', 'data-k': `fl:${x.id}` }, h('span', { text: x.id === S.tasksId ? 'Single tasks' : x.name }), h('span', { class: 'count', text: String(mine.length) })),
        h('ul', { class: 'card' }, mine.map((i) => itemRow(i, x, '', false, viewOpts(i))))));
    }
    return frag;
  }
  if (isNextTab(l.id)) frag.append(nextTabs(l.id));
  if (isNextTab(l.id) && hasContexts()) frag.append(contextBar(l.id));
  if (l.id === WAITING_ID) {
    const its = inContext(tabItems(WAITING_ID));
    if (!its.length) frag.append(h('div', { class: 'empty' }, icon('sun'), h('h2', { text: 'Nothing waiting' }), h('p', { text: 'Tasks you wait on someone for show here, with the follow-up date.' })));
    else frag.append(h('section', { class: 'group', 'data-group': 'waiting' }, h('ul', { class: 'card' }, its.map((i) => itemRow(i, S.lists.get(i.list_id), '', true, viewOpts(i))))));
    return frag;
  }
  if (l.id === SOMEDAY_ID) {
    const its = inContext(tabItems(SOMEDAY_ID));
    if (!its.length) frag.append(h('div', { class: 'empty' }, icon('sun'), h('h2', { text: 'Nothing in Someday' }), h('p', { text: 'Tasks and projects you park for later show here.' })));
    else frag.append(h('section', { class: 'group', 'data-group': 'someday' }, h('ul', { class: 'card' }, its.map((i) => itemRow(i, S.lists.get(i.list_id), '', true, viewOpts(i))))));
    return frag;
  }
  if (l.id === NEXT_ID) { proj.buildNext(frag); return frag; }
  if (l.id === LISTS_ID) { buildListsScreen(frag); return frag; }
  if (l.id === PROJECTS_ID) { proj.buildProjects(frag); return frag; }
  if (l.project) { proj.buildProject(frag, l.project); return frag; }
  if (l.id === REFERENCE_ID) {
    const its = scoped(referenceItems());
    if (!its.length) frag.append(h('div', { class: 'empty' }, icon('sun'), h('h2', { text: 'No reference yet' }), h('p', { text: 'Clarify keeps notes here that are not tasks.' })));
    else frag.append(h('section', { class: 'group', 'data-group': 'reference' }, h('ul', { class: 'card' }, its.map((i) => itemRow(i, S.lists.get(i.list_id), '', false, viewOpts(i))))));
    return frag;
  }
  if (l.virtual) {
    const t0 = todayParts();
    const t = { focus: scoped(t0.focus), rest: scoped(t0.rest) };
    if (!t.focus.length && !t.rest.length) frag.append(h('div', { class: 'empty' }, icon('sun'), h('h2', { text: 'Nothing due' }),
      h('p', null, [addHow(), ' to add a task to your Inbox for today.'])));
    else {
      const card = (its) => h('ul', { class: 'card' }, its.map((i) => itemRow(i, S.lists.get(i.list_id), '', true, viewOpts(i))));
      if (t.focus.length) frag.append(h('section', { class: 'group today-focus' },
        t.rest.length > 0 && h('h2', { class: 'ghead', 'data-k': 'today-focus' }, h('span', { text: 'Focus' }), h('span', { class: 'count', text: String(t.focus.length) })), card(t.focus)));
      if (t.rest.length) frag.append(h('section', { class: 'group' },
        t.focus.length > 0 && h('h2', { class: 'ghead', 'data-k': 'today-due' }, h('span', { text: 'Due' }), h('span', { class: 'count', text: String(t.rest.length) })), card(t.rest)));
    }
    return frag;
  }
  const all = itemsOf(l.id).filter((i) => !parentOf(i) && i.kind !== 'reference');  // subtasks show under their project; Reference has its own screen
  if (l.id === inbox()?.id) { const bar = clarify.inboxBar(); if (bar) frag.append(bar); }
  const byPos = byPosition;
  // Waiting tasks sort below Normal ones; Later tasks are behind the "Later (n)" row.
  const open = all.filter((i) => !i.done && stateOf(i) !== 'later').sort((a, b) => (stateOf(a) === 'waiting') - (stateOf(b) === 'waiting') || byPos(a, b));
  const later = l.kind === 'tasks' ? all.filter((i) => !i.done && stateOf(i) === 'later').sort((a, b) => (a.state_date || '9999').localeCompare(b.state_date || '9999') || byPos(a, b)) : [];
  const done = all.filter((i) => i.done).sort((a, b) => (b.done_at || 0) - (a.done_at || 0));

  if (!open.length && l.checklist && done.length) {
    frag.append(h('div', { class: 'empty' }, icon(l.kind === 'shopping' ? 'bag' : 'sun'),
      h('p', { class: 'all-done' }, 'All done · ',
        h('button', { type: 'button', class: 'link-btn', 'data-act': 'reset-list', text: 'Reset' }))));
  } else if (!open.length && !later.length) {
    const shop = l.kind === 'shopping';
    frag.append(h('div', { class: 'empty' }, icon(shop ? 'bag' : 'sun'),
      h('h2', { text: shop ? (done.length ? 'All bought' : 'Nothing to buy') : (done.length ? 'All done' : 'All clear') }),
      h('p', null, shop
        ? [addHow(), ' to add. Put ', h('kbd', { text: '@store' }), ' at the end to file it under a store, or ', h('kbd', { text: '#tag' }), ' to group items.']
        : [addHow(), ' to add a task. Tap a task to set a due date or notes.'])));
  } else {
    const byTag = new Map();
    const rest = [];
    for (const i of open) {
      const t = i.tags?.[0];
      if (!t) { rest.push(i); continue; }
      if (!byTag.has(t)) byTag.set(t, []);
      byTag.get(t).push(i);
    }
    for (const t of [...byTag.keys()].sort((a, b) => a.localeCompare(b))) {
      const its = byTag.get(t);
      const closed = COLLAPSED.has(`${l.id}|${t}`);
      frag.append(h('section', { class: 'group tag-group', 'data-tag': t },
        h('h2', { class: 'ghead taghead', 'data-k': `t:${t}` },
          h('button', { type: 'button', class: 'ghead-btn', 'data-act': 'tag-toggle', 'data-tag': t, 'aria-expanded': String(!closed) },
            icon('chev'), h('span', { text: `#${t}` }), h('span', { class: 'count', text: String(its.length) }))),
        !closed && h('ul', { class: 'card' }, its.flatMap((i) => rowsFor(i, l)))));
    }
    if (l.kind === 'shopping') {
      const groups = new Map();
      for (const i of rest) {
        const names = splitStores(i.store);
        for (const name of names.length ? names : ['']) {
          const k = name.toLowerCase();
          if (!groups.has(k)) groups.set(k, { name: name || 'No store', items: [] });
          groups.get(k).items.push(i);
        }
      }
      const keys = [...groups.keys()].sort((a, b) => (a === '') - (b === '') || a.localeCompare(b));
      for (const k of keys) {
        const g = groups.get(k);
        frag.append(h('section', { class: 'group', 'data-store': g.name },
          h('h2', { class: `ghead${k ? '' : ' nostore'}`, 'data-k': `g:${k}` },
            h('span', { text: g.name }), h('span', { class: 'count', text: String(g.items.length) })),
          h('ul', { class: 'card' }, g.items.map((i) => itemRow(i, l, k)))));
      }
    } else if (rest.length) {
      frag.append(h('section', { class: 'group' }, h('ul', { class: 'card' }, rest.flatMap((i) => rowsFor(i, l)))));
    }
  }

  if (later.length) {
    frag.append(h('div', { class: 'later-head', 'data-k': 'later-head' },
      h('button', { type: 'button', class: 'done-toggle', 'data-act': 'later-toggle', 'aria-expanded': String(S.laterOpen) },
        icon('chev'), `Later (${later.length})`)));
    if (S.laterOpen) frag.append(h('section', { class: 'group later' }, h('ul', { class: 'card later-card' }, later.flatMap((i) => rowsFor(i, l)))));
  }
  if (done.length) {
    frag.append(h('div', { class: 'done-head', 'data-k': 'done-head' },
      h('button', { type: 'button', class: 'done-toggle', 'data-act': 'done-toggle', 'aria-expanded': String(S.doneOpen) },
        icon('chev'), `Done · ${done.length}`)));
    if (S.doneOpen) frag.append(h('section', { class: 'group done' },
      h('ul', { class: 'card done-card' }, done.flatMap((i) => rowsFor(i, l))),
      h('div', { class: 'done-foot' },
        h('button', { type: 'button', class: 'link-btn', 'data-act': l.checklist ? 'reset-list' : 'clear-done',
          text: l.checklist ? 'Reset' : 'Clear done' }))));
  }
  return frag;
}

/** Re-render the list; rows that stay animate to their new place (FLIP, transform only). */
function renderItems(l) {
  const box = $('#items');
  if (l?.id === LISTS_ID && box.querySelector('#new-list')) return;  // the new-list form is open: leave it alone
  const before = new Map();
  if (!REDUCED && box.childElementCount) {
    for (const el of box.querySelectorAll('[data-k]')) before.set(el.dataset.k, el.getBoundingClientRect().top);
  }
  const prevSub = box.querySelector('.addsub-in');
  const keep = prevSub && { v: prevSub.value, focus: document.activeElement === prevSub };
  fill(box, buildItems(l));
  const sin = box.querySelector('.addsub-in');
  if (sin) {
    if (keep && keep.v && !S.addSubFocus) sin.value = keep.v;
    if (S.addSubFocus || keep?.focus) { sin.focus({ preventScroll: true }); sin.scrollIntoView({ block: 'nearest' }); }
    S.addSubFocus = false;
  }
  if (!before.size) { S.fresh.clear(); return; }
  for (const el of box.querySelectorAll('[data-k]')) {
    const t0 = before.get(el.dataset.k);
    if (t0 == null) {
      if (S.fresh.has(el.dataset.id || el.dataset.k)) {
        el.animate([{ opacity: 0, transform: 'translateY(12px) scale(.98)' }, { opacity: 1, transform: 'none' }],
          { duration: 280, easing: 'cubic-bezier(.2,.8,.2,1)' });
      }
      continue;
    }
    const d = t0 - el.getBoundingClientRect().top;
    if (Math.abs(d) > 1) {
      el.animate([{ transform: `translateY(${d}px)` }, { transform: 'none' }],
        { duration: 280, easing: 'cubic-bezier(.2,.8,.2,1)' });
    }
  }
  S.fresh.clear();
}

function updateHint() {
  const hint = $('#add-hint');
  const l = currentList();
  const v = $('#add-input').value;
  let store = null;
  let tags = [];
  if (l && v.trim()) {
    const p = l.kind === 'shopping' ? parseQuickAdd(v, storeInfo().known) : null;
    if (p) store = p.store || S.chip || autoStore();
    tags = extractTags(v).tags;
  }
  const label = [store && `@ ${store}`, ...tags.map((t) => `#${t}`)].filter(Boolean).join('  ');
  hint.hidden = !label;
  if (label && hint.textContent !== label) hint.textContent = label;
}

// ---------- item actions ----------
/** Where a new item goes: the open list, or the Inbox while Today is open. */
const targetList = () => { const l = currentList(); return l?.virtual ? inbox() : l; };

async function addFromInput() {
  const input = $('#add-input');
  const raw = input.value;
  const inToday = currentList()?.id === TODAY_ID;
  const pn = pendNow();
  const { project, list: l } = pendTarget();  // a picked project or list, else the open project (a step) or list
  if (!l || !raw.trim()) return;
  let text = raw.trim(), store = null, tags = [];
  if (l.kind === 'shopping') {
    const p = parseQuickAdd(raw, storeInfo().known);
    if (!p) return; // only "@store" or "#tag": ignored, as in the contract
    text = p.text;
    tags = p.tags;
    store = p.store || S.chip || autoStore();
  }
  if (l.kind === 'tasks') {
    ({ text, tags } = extractTags(stripMatches(raw, S.match, S.rmatch)));
    if (!text) return;
  }
  const repeat = l.kind === 'tasks' ? S.pend.repeat : null;
  const due = l.kind === 'tasks' ? (S.pend.due || (inToday ? dayYmd(0) : null)) : null;
  const remind = l.kind === 'tasks' ? S.pend.remind : null;
  const context = l.kind === 'tasks' ? pn.context : null;
  const state = l.kind === 'tasks' ? pn.state : null;
  const picked = !!(pn.project || pn.list);
  input.value = '';
  S.noAuto = null;
  openAdd();
  resetPend();
  S.remindOpen = false;
  addSug.update();  // the field is empty now: hide the row (the arrow button sends no key)
  renderChips(l);
  updateDock();
  if (S.shareText) S.shareText = null;
  const id = uuid();
  const fields = { list_id: l.id, text };
  if (store) fields.store = store;
  if (tags.length) fields.tags = tags;
  if (due) fields.due = due;
  if (remind) fields.remind_at = remind;
  if (repeat) fields.repeat = repeat;
  if (project) fields.parent_id = project.id;
  const area = project ? null : (l.kind === 'tasks' && pn.area) || newArea(l);  // with an area in view, a new task joins it (else it would vanish from view)
  if (area) fields.area = area;
  if (context) fields.context = context;
  if (state) Object.assign(fields, { state, waiting_for: null, state_date: null });
  if (pn.project) { EXPANDED.add(project.id); saveExpanded(); }
  const ts = nextTs(); // the server uses the change ts as position and created_at
  const base = { id, list_id: l.id, text, store, tags: tags.length ? tags : null, notes: '', done: false, done_at: null, due, remind_at: remind, repeat,
    parent_id: project?.id ?? null, area, context, ...(state ? { state, waiting_for: null, state_date: null } : {}), position: ts, deleted: false, created_by: S.user?.id ?? null, created_at: ts };
  S.fresh.add(id);
  const saved = commit([{ entity: 'item', id, fields, base }], { ts });  // shown at once, written in the background
  const row = document.querySelector(`.row[data-id="${id}"]`);
  row?.scrollIntoView({ block: 'nearest', behavior: REDUCED ? 'auto' : 'smooth' });
  saved.then(() => { if (remind) ensureReminderPush(); }, () => { if (!input.value) input.value = raw; });  // commit toasts "Not saved"
  if (picked) toast(`Added to ${clip(pn.project ? proj.name(pn.project) : l.name)}`);
}

/** Fields that move a repeating item to its next occurrence (due, and remind_at when set), else null. */
function advanceFields(i, due = i.due, remind = i.remind_at) {
  const nx = i.repeat && !i.done ? nextOccurrence(i.repeat, due || null, remind || null, ymd(new Date())) : null;
  if (!nx) return null;
  const f = { due: nx.due };
  if (remind) f.remind_at = nx.remind_at;
  return f;
}

/** Toast "Next: Mon 23 Nov" with Undo, which puts the old due and reminder back. */
function toastAdvanced(i, f, prev) {
  const [y, m, d] = f.due.split('-').map(Number);
  const dt = new Date(y, m - 1, d);
  const label = `${dt.toLocaleDateString(undefined, { weekday: 'short' })} ${d} ${dt.toLocaleDateString(undefined, { month: 'short' })}`;
  toast(`Next: ${label}`, { label: 'Undo', run: () => commit([{ entity: 'item', id: i.id, fields: prev }]) });
}

/** "Also complete N open subtasks?" Resolves to 'all', 'only' (the project alone) or null (cancel). */
function askCompleteKids(n) {
  return new Promise((resolve) => {
    let answer = null;
    const pick = (a) => () => { answer = a; $('#dlg-lists').close(); };
    openSheet('#dlg-lists', (b) => fill(b, h('h2', { text: `Also complete ${plural(n, 'open subtask', 'open subtasks')}?` }),
      h('div', { class: 'row-btns', 'data-form': 'complete-kids' },
        h('button', { type: 'button', class: 'btn primary', 'data-act': 'complete-all', onclick: pick('all'), text: 'Complete all' }),
        h('button', { type: 'button', class: 'btn', 'data-act': 'complete-only', onclick: pick('only'), text: 'Only the project' }),
        h('button', { type: 'button', class: 'btn', 'data-act': 'complete-cancel', onclick: pick(null), text: 'Cancel' }))));
    $('#dlg-lists').querySelector('[data-act=complete-all]')?.focus({ preventScroll: true });
    $('#dlg-lists').addEventListener('close', () => resolve(answer), { once: true });
  });
}

async function toggleDone(id, row) {
  if (row?.dataset.next) { id = row.dataset.next; row = null; }  // a project in Focus or Today: the tick completes its next step
  const i = S.items.get(id);
  if (!i) return;
  const adv = S.lists.get(i.list_id)?.kind === 'tasks' ? advanceFields(i) : null;
  if (adv) {
    const prev = { due: i.due || null };
    if ('remind_at' in adv) prev.remind_at = i.remind_at || null;
    await commit([{ entity: 'item', id, fields: adv }]);
    toastAdvanced(i, adv, prev);
    return;
  }
  const done = !i.done;
  const open = done ? openKids(id) : [];
  if (open.length) {
    const choice = await askCompleteKids(open.length);
    if (!choice) return;
    const ts = nextTs();
    const ids = [id, ...(choice === 'all' ? open.map((k) => k.id) : [])];
    await commit(ids.map((x) => ({ entity: 'item', id: x, fields: { done: true, done_at: ts } })), { ts });
    toast(`Done: ${clip(i.text)}${ids.length > 1 ? ` and ${plural(ids.length - 1, 'subtask', 'subtasks')}` : ''}`, { label: 'Undo',
      run: () => commit(ids.map((x) => ({ entity: 'item', id: x, fields: { done: false, done_at: null } }))) });
    return;
  }
  const before = { done: i.done, done_at: i.done_at ?? null };
  if (row && !REDUCED) row.classList.toggle('checked', done);
  if (row && !done) row.classList.remove('checked');
  const ts = nextTs();
  await commit([{ entity: 'item', id, fields: { done, done_at: done ? ts : null } }], { render: false, ts });
  setTimeout(render, row && !REDUCED && done ? 420 : 0);
  if (done && PREFS.undoTick) toast(`Done: ${clip(i.text)}`, { label: 'Undo', run: () => commit([{ entity: 'item', id, fields: before }]) });
}

async function deleteItem(id, row) {
  if (row && !REDUCED) {
    await row.animate([{ transform: 'none', opacity: 1 }, { transform: 'translateX(-100%)', opacity: 0 }],
      { duration: 200, easing: 'ease-in', fill: 'forwards' }).finished.catch(() => {});
  }
  const kids = subtasksOf(id);  // they go with the project, and come back with it
  const ids = [id, ...kids.map((k) => k.id)];
  await commit(ids.map((x) => ({ entity: 'item', id: x, fields: { deleted: true } })));
  const i = S.items.get(id);
  toast(`Deleted "${clip(i.text)}"${kids.length ? ` and ${plural(kids.length, 'subtask', 'subtasks')}` : ''}`, { label: 'Undo',
    run: () => { S.fresh.add(id); commit(ids.map((x) => ({ entity: 'item', id: x, fields: { deleted: false } }))); } });
}

async function clearDone() {
  const l = currentList();
  const done = withKids(itemsOf(l.id).filter((i) => i.done && !parentOf(i)));
  if (!done.length) return;
  await commit(done.map((i) => ({ entity: 'item', id: i.id, fields: { deleted: true } })));
  toast(`Cleared ${plural(done.length, 'item', 'items')}`, { label: 'Undo',
    run: () => commit(done.map((i) => ({ entity: 'item', id: i.id, fields: { deleted: false } }))) });
}

/** Checklist lists: untick every done item in one go (items stay). */
async function resetList() {
  const l = currentList();
  const done = itemsOf(l.id).filter((i) => i.done);
  if (!done.length) return;
  const ts = nextTs();
  await commit(done.map((i) => ({ entity: 'item', id: i.id, fields: { done: false, done_at: null } })), { ts });
  toast(`Reset ${plural(done.length, 'item', 'items')}`, { label: 'Undo',
    run: () => commit(done.map((i) => ({ entity: 'item', id: i.id, fields: { done: true, done_at: i.done_at } }))) });
}

// ---------- context menus ----------
const ctxMenu = createMenu({ h, fill });

// ---------- task states and Focus ----------
const focusChanges = (ids, on) => ids.map((id) => ({ entity: 'focus', id, fields: { on } }));
const stateFields = (i) => ({ state: stateOf(i), waiting_for: i.waiting_for ?? null, state_date: i.state_date ?? null });

/** Put tasks in a state (Normal, Waiting or Later). Leaving Normal takes them out of Focus (commit does that); Undo puts both back. */
async function setState(items, patch, msg) {
  items = items.filter((i) => taskItem(i) && !i.done);
  if (!items.length) return;
  const fields = { state: 'normal', waiting_for: null, state_date: null, ...patch };
  const wasFocus = items.filter((i) => S.focus.has(i.id)).map((i) => i.id);
  S.sel = null;
  await commit(items.map((i) => ({ entity: 'item', id: i.id, fields })));
  toast(`${msg}: ${items.length === 1 ? clip(items[0].text) : plural(items.length, 'task', 'tasks')}`, { label: 'Undo',
    run: () => commit([...items.map((i) => ({ entity: 'item', id: i.id, fields: stateFields(i) })), ...focusChanges(wasFocus, true)]) });
}

const laterMsg = (d) => (d ? `Later until ${dueInfo(d)[0]}` : 'Someday');
const setLater = (items, date) => setState(items, { state: 'later', state_date: date || null }, laterMsg(date));
const setNormal = (items) => setState(items, {}, 'Back to normal');

/** Sheet with a date field; `done(ymd)` runs with the chosen date. */
function datePrompt(title, done) {
  const input = h('input', { type: 'date', name: 'state-date', 'aria-label': title, min: dayYmd(0), value: dayYmd(1) });
  const form = h('form', { class: 'email-form', 'data-form': 'state-date' }, h('label', { class: 'field' }, title, input),
    h('button', { type: 'submit', class: 'btn primary', text: 'Save' }));
  form.addEventListener('submit', (e) => { e.preventDefault(); if (!input.value) return; $('#dlg-lists').close(); done(input.value); });
  openSheet('#dlg-lists', (b) => fill(b, h('h2', { text: title }), form));
  input.focus({ preventScroll: true });
}

/** "Who are you waiting for?" and an optional follow-up date. */
function waitingSheet(items) {
  items = items.filter((i) => taskItem(i) && !i.done);
  if (!items.length) return;
  const first = items[0];
  const who = h('input', { name: 'waiting-for', autocomplete: 'off', placeholder: 'Who or what? (optional)', 'aria-label': 'Waiting for', value: first.waiting_for || '', maxlength: 200 });
  const when = h('input', { type: 'date', name: 'follow-up', 'aria-label': 'Follow-up date', value: first.state_date || '' });
  const form = h('form', { class: 'email-form', 'data-form': 'waiting' },
    h('label', { class: 'field' }, 'Waiting for', who), h('label', { class: 'field' }, 'Follow up on', when),
    h('button', { type: 'submit', class: 'btn primary', text: 'Save' }));
  form.addEventListener('submit', (e) => {
    e.preventDefault();
    $('#dlg-lists').close();
    const patch = { state: 'waiting', waiting_for: who.value.trim() || null, state_date: when.value || null };
    setState(items, patch, 'Waiting');
  });
  openSheet('#dlg-lists', (b) => fill(b, h('h2', { text: items.length === 1 ? 'Waiting' : `Waiting: ${plural(items.length, 'task', 'tasks')}` }), form));
  who.focus({ preventScroll: true });
}

/** Focus is full: choose which Focus task makes room for `item`. */
function focusFullSheet(item, cur) {
  const ul = h('ul', { class: 'menu', id: 'focus-drop' }, cur.map((x) => h('li', null,
    h('button', { type: 'button', class: 'menu-btn', 'data-act': 'focus-drop', 'data-id': x.id, onclick: async () => {
      $('#dlg-lists').close();
      await commit([...focusChanges([x.id], false), ...focusChanges([item.id], true)]);
      toast(`In Focus: ${clip(item.text)}`, { label: 'Undo', run: () => commit([...focusChanges([item.id], false), ...focusChanges([x.id], true)]) });
    } }, h('span', { class: 'name', text: x.text }), h('span', { class: 'n', text: x.list_id === S.tasksId ? '' : S.lists.get(x.list_id)?.name || '' })))));
  openSheet('#dlg-lists', (b) => fill(b, h('h2', { text: `Focus is full (${S.focusLimit})` }),
    h('p', { class: 'hint-txt', text: `Drop one to make room for "${clip(item.text)}".` }), ul));
  ul.querySelector('.menu-btn')?.focus({ preventScroll: true });
}

async function toggleFocus(id) {
  if (!showFocus()) return;
  const i = S.items.get(id);
  if (!i || i.done || !taskItem(i)) return;
  if (S.focus.has(id)) {
    await commit(focusChanges([id], false));
    toast(`Out of Focus: ${clip(i.text)}`, { label: 'Undo', run: () => commit(focusChanges([id], true)) });
    return;
  }
  if (stateOf(i) !== 'normal') { toast('Waiting and Later tasks cannot be in Focus.'); return; }
  const cur = focusItems();
  if (S.focusLimit > 0 && cur.length >= S.focusLimit) { focusFullSheet(i, cur); return; }
  await commit(focusChanges([id], true));
  toast(`In Focus: ${clip(i.text)}`, { label: 'Undo', run: () => commit(focusChanges([id], false)) });
}

/** The Later choices as menu entries (Tomorrow, Next week, Pick date…, Someday). */
const laterEntries = (items) => [
  { label: 'Tomorrow', run: () => setLater(items, dayYmd(1)) },
  { label: 'Next week (Monday)', run: () => setLater(items, nextMondayYmd()) },
  { label: 'Pick date…', run: () => datePrompt('Later until', (d) => setLater(items, d)) },
  { label: 'Someday (no date)', run: () => setLater(items, null) },
];

/** Keys f, w and L on a row: act on the row's task, or on the selection when the row is in it. */
function stateKey(kind, id, row) {
  const i = S.items.get(id);
  if (!i || i.deleted || !taskItem(i) || i.done) return;
  const items = S.sel?.has(id) ? selItems().filter((x) => taskItem(x) && !x.done) : [i];
  if (kind === 'focus') toggleFocus(id);
  else if (kind === 'waiting') waitingSheet(items);
  else {
    const b = row?.getBoundingClientRect();
    ctxMenu.open(laterEntries(items), b ? b.left + 40 : 80, b ? b.bottom - 4 : 80, { returnFocus: row, focusFirst: true });
  }
}

/** Set the due date of tasks (date only; reminders stay as they are). Undo puts the old dates back. */
async function postponeItems(items, due) {
  items = items.filter((i) => S.lists.get(i.list_id)?.kind === 'tasks');
  if (!items.length) return;
  S.sel = null;
  await commit(items.map((i) => ({ entity: 'item', id: i.id, fields: { due } })));
  toast(`Due ${dueInfo(due)[0]}: ${items.length === 1 ? clip(items[0].text) : plural(items.length, 'task', 'tasks')}`, { label: 'Undo',
    run: () => commit(items.map((i) => ({ entity: 'item', id: i.id, fields: { due: i.due || null } }))) });
}

/** Set (or clear, with null) the context of items, with an undo toast. */
async function setContext(items, key) {
  const todo = items.filter((it) => (it.context || null) !== key);
  if (!todo.length) return;
  S.sel = null;
  await commit(todo.map((it) => ({ entity: 'item', id: it.id, fields: { context: key } })));
  toast(`${key ? contextName(key) || key : 'No context'}: ${todo.length === 1 ? clip(todo[0].text) : plural(todo.length, 'task', 'tasks')}`, { label: 'Undo',
    run: () => commit(todo.map((it) => ({ entity: 'item', id: it.id, fields: { context: it.context || null } }))) });
}

/**
 * Right-click (or Shift+F10) menu of a task row. When a selection is active and the row is in it,
 * the menu acts on the whole selection through the selection actions.
 */
function openTaskMenu(id, x, y, opts = {}) {
  const i = S.items.get(id);
  if (!i || i.deleted) return;
  const multi = !!S.sel && S.sel.has(id) && S.sel.size > 1;
  const inSel = !!S.sel && S.sel.has(id);
  const items = inSel ? selItems() : [i];
  if (!items.length) return;
  const tasks = items.every((it) => S.lists.get(it.list_id)?.kind === 'tasks');
  const allDone = items.every((it) => it.done);
  const act = (single, many) => () => (inSel ? many() : single());
  const postpone = tasks && !allDone ? [{ label: 'Postpone', items: [
    { label: 'Tomorrow', run: () => postponeItems(items, dayYmd(1)) },
    { label: 'Next week (Monday)', run: () => postponeItems(items, nextMondayYmd()) },
    ...(multi ? [] : [{ label: 'Pick date…', run: () => openEdit(id, { date: true, pick: true }) }]),
  ] }] : [];
  const open = tasks && !allDone;
  const states = open && !simple() ? [
    showFocus() && !multi && { label: S.focus.has(id) ? 'Unfocus' : 'Focus', hint: 'f', key: 'f', run: () => toggleFocus(id) },
    { label: 'Waiting…', hint: 'w', key: 'w', run: () => waitingSheet(items) },
    { label: 'Later', hint: 'L', items: laterEntries(items) },
    items.some((it) => stateOf(it) !== 'normal') && { label: 'Back to normal', run: () => setNormal(items) },
  ].filter(Boolean) : [];
  const isSub = !!parentOf(i);
  const own = isOwnList(S.lists.get(i.list_id));
  const plainOwn = own && !proj.isProject(i);
  const subs = tasks && !multi && !allDone ? [
    !isSub && { label: plainOwn ? 'Make it a project' : proj.isProject(i) ? 'Add step' : 'Add subtask', hint: 'A', key: 'a', run: () => startAddSub(id) },
    isSub && { label: 'Make top-level', run: () => makeTopLevel(i) },
    !isSub && !own && !KIDS.get(id)?.length && { label: 'Make subtask of…', run: () => parentSheet(i) },
  ].filter(Boolean) : [];
  const contextEntry = open && hasContexts() ? [{ label: 'Context', hint: 'c', key: 'c', items: [
    { label: 'No context', run: () => setContext(items, null) },
    ...contextList().map((c) => ({ label: c.name, run: () => setContext(items, c.key) })),
  ] }] : [];
  const list = [
    !multi && { label: 'Edit', hint: 'Enter', run: () => openEdit(id) },
    { label: allDone ? 'Not done' : 'Complete', hint: 'x', key: 'x', run: act(() => toggleDone(id, null), selDone) },
    ...postpone,
    ...states,
    ...subs,
    ...contextEntry,
    { label: 'Move to…', hint: 'l', key: 'l', run: act(() => moveSheet([i]), selMove) },
    tasks && !allDone && items.some(projectable) && { label: 'Move to project…', hint: 'p', key: 'p', run: act(() => projectSheet([i]), selProject) },
    { sep: true },
    { label: 'Delete', hint: 'Del', key: 'Delete', danger: true, run: act(() => deleteItem(id, null), selDelete) },
  ].filter(Boolean);
  ctxMenu.open(list, x, y, opts);
}

/** Subtask to top-level task, at the end of the list. Undo puts it back under its project. */
async function makeTopLevel(i) {
  const ts = nextTs();
  await commit([{ entity: 'item', id: i.id, fields: { parent_id: null, position: ts } }], { ts });
  toast(`Top-level: ${clip(i.text)}`, { label: 'Undo', run: () => commit([{ entity: 'item', id: i.id, fields: { parent_id: i.parent_id, position: i.position } }]) });
}

/** "Make subtask of": pick one of the other top-level open tasks of the same list. */
function parentSheet(i) {
  const targets = [...S.items.values()].filter((x) => x.list_id === i.list_id && x.id !== i.id && !x.deleted && !x.done && !parentOf(x)).sort(byPosition);
  const ul = h('ul', { class: 'menu', id: 'parent-pick' }, targets.map((x) => h('li', null,
    h('button', { type: 'button', class: 'menu-btn', 'data-id': x.id, onclick: async () => {
      $('#dlg-lists').close();
      const ts = nextTs();
      EXPANDED.add(x.id);
      saveExpanded();
      await commit([{ entity: 'item', id: i.id, fields: { parent_id: x.id, position: ts } }], { ts });
      toast(`Subtask of ${clip(x.text)}`, { label: 'Undo', run: () => commit([{ entity: 'item', id: i.id, fields: { parent_id: null, position: i.position } }]) });
    } }, h('span', { class: 'name', text: x.text })))));
  ul.addEventListener('keydown', (e) => {
    const bs = [...ul.querySelectorAll('.menu-btn')];
    const k = bs.indexOf(document.activeElement);
    const d = e.key === 'ArrowDown' || e.key === 'j' ? 1 : e.key === 'ArrowUp' || e.key === 'k' ? -1 : 0;
    if (!d || !bs.length) return;
    e.preventDefault();
    bs[(k + d + bs.length) % bs.length].focus();
  });
  openSheet('#dlg-lists', (b) => fill(b, h('h2', { text: `Make "${clip(i.text, 30)}" a subtask of` }),
    targets.length ? ul : h('p', { class: 'hint-txt', text: 'No other open task in this list.' })));
  if (LAPTOP.matches) ul.querySelector('.menu-btn')?.focus({ preventScroll: true });
}

/** Right-click menu of a list in the sidebar: the actions of its Manage sheet, plus open and pin. */
function openListMenu(listId, x, y, opts = {}) {
  const l = viewList(listId);
  if (!l) return;
  const colours = { label: 'Colour', items: Array.from({ length: NCOLORS }, (_, c) => ({ label: `Colour ${c + 1}`, dot: c, checked: colorOf(l) === c,
    run: () => (l.virtual ? setPref('todayColor', c) : commit([{ entity: 'list', id: l.id, fields: { color: c } }])) })) };
  const items = [FOCUS_ID, NEXT_ID, PROJECTS_ID, REFERENCE_ID].includes(l.id) ? [{ label: 'Open', run: () => switchList(l.id) },
    { label: `Hide ${l.name}`, run: () => (l.id === FOCUS_ID ? setScreen('focus_on', false) : setPref(l.id, false)) }] : l.virtual ? [
    { label: 'Open', run: () => switchList(l.id) },
    colours,
    { label: 'Hide Today', run: () => setScreen('today_on', false) },
    { sep: true },
    { label: 'Manage…', run: () => openManageToday() },
  ] : [
    { label: 'Open', run: () => switchList(l.id) },
    { label: 'Rename…', run: () => renameList(l, false) },
    colours,
    { label: 'Share…', run: () => openShare(l.id) },
    ...(keptLists().includes(l) ? [{ label: PREFS.tabList === l.id ? 'Unpin from the bottom bar' : 'Pin to the bottom bar', run: () => setTabList(l, PREFS.tabList !== l.id) }] : []),
    { label: l.checklist ? 'Checklist: turn off' : 'Checklist: turn on', run: () => commit([{ entity: 'list', id: l.id, fields: { checklist: !l.checklist } }]) },
    { sep: true },
    { label: 'Manage…', run: () => openManage(l.id) },
    ...(l.id !== inbox()?.id ? [{ label: 'Delete', danger: true, run: () => deleteList(l) }] : []),
  ];
  ctxMenu.open(items, x, y, opts);
}
$('#side-lists').addEventListener('contextmenu', (e) => {
  const li = e.target.closest('.menu-li[data-list]');
  if (!li) return;
  e.preventDefault();
  openListMenu(li.dataset.list, e.clientX, e.clientY);
});

// ---------- multi-select ----------
// S.sel is null, or the Set of selected item ids (selection mode). Changes go through commit() like single edits.
function selItems() { return [...(S.sel || [])].map((id) => S.items.get(id)).filter((i) => i && !i.deleted); }

/** Paint the selection bar and mode class; drop ids that vanished; leave the mode if the list changed or nothing is left. */
function selValidate(l = currentList()) {
  if (S.sel) {
    if (S.selList !== l?.id) S.sel = null;
    else {
      for (const id of [...S.sel]) { const i = S.items.get(id); if (!i || i.deleted) S.sel.delete(id); }
      if (!S.sel.size) S.sel = null;
    }
  }
  // Any way out of selection (bulk action, Cancel, Esc) drops its history entry, so Back isn't spent twice.
  if (!S.sel && history.state?.sel) history.back();
  const on = !!S.sel;
  $('#app').classList.toggle('sel-mode', on);
  $('.dock').classList.toggle('selecting', on);
  $('#selbar').hidden = !on;
  $('#selbar [data-sel=focus]').hidden = !showFocus();
  const store = on && selStoreable();
  $('#selbar [data-sel=store]').hidden = !store;
  if (store) { $('#selbar [data-sel=focus]').hidden = true; $('#selbar [data-sel=project]').hidden = true; }  // not for shopping items; keeps the bar narrow
  else $('#selbar [data-sel=project]').hidden = false;
  if (on) {
    $('#sel-n').textContent = `${S.sel.size} selected`;
    const items = selItems();
    const allDone = items.length > 0 && items.every((i) => i.done);
    $('#selbar [data-sel=done] span').textContent = allDone ? 'Not done' : 'Done';
    const foc = items.filter((i) => taskItem(i) && !i.done && stateOf(i) === 'normal');
    $('#selbar [data-sel=focus] span').textContent = foc.length && foc.every((i) => S.focus.has(i.id)) ? 'Unfocus' : 'Focus';
  }
}

function enterSel(id) {
  const l = currentList();
  if (!l || S.sel) return;
  S.sel = new Set([id]);
  S.selAt = id;  // a later Shift+click counts from here
  S.selList = l.id;
  document.activeElement?.blur?.();
  try { history.pushState({ sel: 1 }, '', location.href); } catch { /* ignore */ }
  render();
}

function exitSel() {
  if (!S.sel) return;
  S.sel = null;
  render();
}

function toggleSel(id) {
  if (!S.sel) return;
  if (!S.sel.delete(id)) S.sel.add(id);
  S.selAt = id;
  for (const r of $('#items').querySelectorAll(`.row[data-id="${id}"]`)) r.classList.toggle('selected', S.sel.has(id));
  selValidate();
}

/** Ctrl/Cmd+click: add or remove one row. Shift+click: add all shown rows from the last clicked one to this one. */
function clickSel(id, range) {
  if (!S.sel) { enterSel(id); return; }
  if (!range) { toggleSel(id); return; }
  const ids = [...$('#items').querySelectorAll('.row[data-id]')].filter((r) => r.offsetParent).map((r) => r.dataset.id);
  const from = ids.indexOf(S.selAt), to = ids.indexOf(id);
  const part = from < 0 || to < 0 ? [id] : ids.slice(Math.min(from, to), Math.max(from, to) + 1);
  for (const i of part) S.sel.add(i);
  render();
}

async function selDone() {
  const items = selItems();
  if (!items.length) return;
  const untick = items.every((i) => i.done);
  const picked = new Set(items.map((i) => i.id));
  const kids = untick ? [] : items.filter((i) => !i.done && !(i.repeat && advanceFields(i)))
    .flatMap((i) => openKids(i.id)).filter((k) => !picked.has(k.id));
  let completeKids = false;
  if (kids.length) {
    const choice = await askCompleteKids(kids.length);
    if (!choice) return;
    completeKids = choice === 'all';
  }
  const ts = nextTs();
  const changes = [], undo = [];
  for (const i of items) {
    if (untick) {
      changes.push({ entity: 'item', id: i.id, fields: { done: false, done_at: null } });
      undo.push({ entity: 'item', id: i.id, fields: { done: true, done_at: i.done_at || ts } });
      continue;
    }
    if (i.done) continue;
    const adv = S.lists.get(i.list_id)?.kind === 'tasks' ? advanceFields(i) : null;
    if (adv) {
      changes.push({ entity: 'item', id: i.id, fields: adv });
      undo.push({ entity: 'item', id: i.id, fields: { due: i.due || null, ...('remind_at' in adv ? { remind_at: i.remind_at || null } : {}) } });
    } else {
      changes.push({ entity: 'item', id: i.id, fields: { done: true, done_at: ts } });
      undo.push({ entity: 'item', id: i.id, fields: { done: false, done_at: null } });
    }
  }
  if (completeKids) for (const k of kids) {
    changes.push({ entity: 'item', id: k.id, fields: { done: true, done_at: ts } });
    undo.push({ entity: 'item', id: k.id, fields: { done: false, done_at: null } });
  }
  S.sel = null;
  await commit(changes, { ts });
  toast(`${untick ? 'Marked not done' : 'Marked done'}: ${plural(changes.length, 'item', 'items')}`, { label: 'Undo', run: () => commit(undo) });
}

/** Selection bar: put the selected open Normal tasks in Focus, or take them out when all are already in it. */
async function selFocus() {
  const items = selItems().filter((i) => taskItem(i) && !i.done && stateOf(i) === 'normal');
  if (!items.length) { toast('Only open Normal tasks can be in Focus.'); return; }
  const ids = items.map((i) => i.id);
  if (items.every((i) => S.focus.has(i.id))) {
    S.sel = null;
    await commit(focusChanges(ids, false));
    toast(`Out of Focus: ${items.length === 1 ? clip(items[0].text) : plural(items.length, 'task', 'tasks')}`, { label: 'Undo', run: () => commit(focusChanges(ids, true)) });
    return;
  }
  const add = items.filter((i) => !S.focus.has(i.id));
  const room = S.focusLimit > 0 ? S.focusLimit - focusItems().length : Infinity;
  if (add.length > room) {
    if (add.length === 1) { S.sel = null; render(); focusFullSheet(add[0], focusItems()); return; }  // the usual "which one to drop" prompt
    toast(`Focus limit is ${S.focusLimit}: ${room > 0 ? `room for ${room} more` : 'it is full'}.`);
    return;
  }
  const addIds = add.map((i) => i.id);
  S.sel = null;
  await commit(focusChanges(addIds, true));
  toast(`In Focus: ${add.length === 1 ? clip(add[0].text) : plural(add.length, 'task', 'tasks')}`, { label: 'Undo', run: () => commit(focusChanges(addIds, false)) });
}

async function selDelete() {
  const items = withKids(selItems());
  if (!items.length) return;
  S.sel = null;
  await commit(items.map((i) => ({ entity: 'item', id: i.id, fields: { deleted: true } })));
  toast(`Deleted ${plural(items.length, 'item', 'items')}`, { label: 'Undo', run: () => {
    for (const i of items) S.fresh.add(i.id);
    commit(items.map((i) => ({ entity: 'item', id: i.id, fields: { deleted: false } })));
  } });
}

/** The selection can get a store in one go: every selected item is in a shopping list (the lists grouped by store). */
const selStoreable = () => { const its = selItems(); return its.length > 0 && its.every((i) => S.lists.get(i.list_id)?.kind === 'shopping'); };

/** Selection bar, key s: pick one store (or "No store", or a new one) for every selected item. One change, one Undo. */
function selStore() {
  if (!selStoreable()) return;
  const items = selItems();
  const apply = async (name) => {
    $('#dlg-lists').close();
    const value = name ? joinStores([name]) : null;
    const todo = items.filter((i) => (joinStores(splitStores(i.store)) || null) !== value);
    S.sel = null;
    if (!todo.length) { render(); return; }
    await commit(todo.map((i) => ({ entity: 'item', id: i.id, fields: { store: value } })));
    const what = todo.length === 1 ? clip(todo[0].text) : plural(todo.length, 'item', 'items');
    toast(`${value ? `${value}: ` : 'No store: '}${what}`, { label: 'Undo', run: () => commit(todo.map((i) => ({ entity: 'item', id: i.id, fields: { store: i.store ?? null } }))) });
  };
  const known = storeInfo().known;
  const have = new Set(S.storeSet.map((k) => k.toLowerCase()));
  const names = [...S.storeSet, ...known.filter((k) => !have.has(k.toLowerCase())).slice(0, 8)];
  const ul = h('ul', { class: 'menu', id: 'sel-store-list' }, [
    h('li', null, h('button', { type: 'button', class: 'menu-btn', 'data-store-pick': '', onclick: () => apply(null) }, h('span', { class: 'name', text: 'No store' }))),
    ...names.map((n) => h('li', null, h('button', { type: 'button', class: 'menu-btn', 'data-store-pick': n, onclick: () => apply(n) }, h('span', { class: 'name', text: n })))),
  ]);
  const input = h('input', { name: 'store', class: 'sp-in', autocomplete: 'off', placeholder: 'New store\u2026', 'aria-label': 'New store' });
  input.addEventListener('keydown', (e) => {
    if (e.key !== 'Enter') return;
    e.preventDefault();
    const t = input.value.trim().replace(/^@+/, '').replace(/,/g, ' ').trim();
    if (t) apply(matchStore(t, known));
  });
  ul.addEventListener('keydown', (e) => {
    const bs = [...ul.querySelectorAll('.menu-btn')];
    const n = bs.indexOf(document.activeElement);
    const d = e.key === 'ArrowDown' || e.key === 'j' ? 1 : e.key === 'ArrowUp' || e.key === 'k' ? -1 : 0;
    if (!d) return;
    e.preventDefault();
    bs[(n + d + bs.length) % bs.length].focus();
  });
  openSheet('#dlg-lists', (body) => fill(body, h('h2', { text: `Store for ${plural(items.length, 'item', 'items')}` }), ul, h('div', { class: 'sel-store-new' }, input)));
  if (LAPTOP.matches) ul.querySelector('.menu-btn')?.focus({ preventScroll: true });
}

function selMove() {
  const items = selItems();
  if (!items.length) return;
  moveSheet(items, () => { S.sel = null; });
}

/** The "Move N items to" sheet. `before` runs just before the change is committed. Undo puts the items back. */
function moveSheet(items, before) {
  if (!items.length) return;
  const targets = targetLists().filter((x) => !items.every((i) => i.list_id === x.id));
  const ul = h('ul', { class: 'menu', id: 'sel-move-lists' }, targets.map((x) => h('li', { 'data-c': colorOf(x), 'data-list': x.id },
    h('button', { type: 'button', class: 'menu-btn', 'data-list': x.id, onclick: async () => {
      $('#dlg-lists').close();
      before?.();
      // A project takes its subtasks along; a subtask moved without its project becomes a top-level task there.
      const moving = withKids(items).sort((a, b) => !!a.parent_id - !!b.parent_id);  // projects first
      const ids = new Set(moving.map((i) => i.id));
      const solo = (i) => !!i.parent_id && !ids.has(i.parent_id);
      await commit(moving.map((i) => ({ entity: 'item', id: i.id, fields: { list_id: x.id, ...(solo(i) ? { parent_id: null } : {}) } })));
      toast(`Moved ${plural(items.length, 'item', 'items')} to ${clip(x.name)}`, { label: 'Undo',
        run: () => commit(moving.map((i) => ({ entity: 'item', id: i.id, fields: { list_id: i.list_id, ...(solo(i) ? { parent_id: i.parent_id } : {}) } }))) });
    } }, h('span', { class: 'ldot' }), h('span', { class: 'name', text: x.name }), isShared(x) && icon('users')))));
  ul.addEventListener('keydown', (e) => {  // arrow keys walk the lists
    const bs = [...ul.querySelectorAll('.menu-btn')];
    const i = bs.indexOf(document.activeElement);
    const d = e.key === 'ArrowDown' || e.key === 'j' ? 1 : e.key === 'ArrowUp' || e.key === 'k' ? -1 : 0;
    if (!d || !bs.length) return;
    e.preventDefault();
    bs[(i + d + bs.length) % bs.length].focus();
  });
  openSheet('#dlg-lists', (body) => fill(body, h('h2', { text: `Move ${plural(items.length, 'item', 'items')} to` }), ul));
  if (LAPTOP.matches) ul.querySelector('.menu-btn')?.focus({ preventScroll: true });
}

function selProject() {
  const items = selItems();
  if (!items.length) return;
  projectSheet(items, () => { S.sel = null; });
}

/** A task that can become a step: an open single task of a task list (a project, a task with subtasks, a shopping item or a reference cannot). */
const projectable = (i) => !!i && !i.deleted && !i.done && taskItem(i) && !proj.isProject(i) && !KIDS.get(i.id)?.length && i.kind !== 'reference'
  && S.lists.get(i.list_id)?.kind === 'tasks';

/**
 * "Move to project": pick an open project (or "+ New project…", or "Not in a project" for steps). The tasks become the
 * project's last steps and keep their state, notes and dates. Tasks with subtasks of their own are skipped. Undo restores
 * list, parent and position (and removes a project made here). `before` runs just before the change is committed.
 */
function projectSheet(items, before) {
  const ids = items.map((i) => i.id);
  const live = () => ids.map((id) => S.items.get(id)).filter(projectable);
  if (!live().length) { toast(items.some((i) => KIDS.get(i.id)?.length) ? 'Has steps of its own: make it a project instead' : 'Only open tasks can go into a project'); return; }
  const inProj = (i) => !!parentOf(i) && parentOf(i).kind === 'project';
  const all = proj.projects();
  const ps = scoped(all).length ? scoped(all) : all;
  const finish = async (p, label, newChanges, T) => {
    $('#dlg-lists').close();
    before?.();
    const its = live().sort(byPosition);
    const skipped = ids.length - its.length;
    if (!its.length) return;
    const ts = nextTs();
    const parentId = p ? p.id : newChanges.pid;
    let pos = p ? Math.max(ts, ...proj.steps(p).map((k) => k.position)) : ts + 1;
    const changes = [...(newChanges || []), ...its.map((i) => ({ entity: 'item', id: i.id, fields: { parent_id: parentId, list_id: p ? p.list_id : T, position: (pos += 1000) } }))];
    const was = its.map((i) => ({ entity: 'item', id: i.id, fields: { parent_id: i.parent_id || null, list_id: i.list_id, position: i.position } }));
    const made = newChanges ? newChanges.map((c) => ({ entity: 'item', id: c.id, fields: { deleted: true } })) : [];
    await commit(changes, { ts });
    if (p) { EXPANDED.add(p.id); saveExpanded(); }
    toast(`${its.length === 1 ? clip(its[0].text) : plural(its.length, 'task', 'tasks')} to ${label}${skipped ? ` (${skipped} skipped: not a plain open task)` : ''}`,
      { label: 'Undo', run: () => commit([...was, ...made]) });
  };
  const btn = (text, attrs, run, extra) => h('li', null, h('button', { type: 'button', class: 'menu-btn', ...attrs, onclick: run }, extra, h('span', { class: 'name', text })));
  const cur = new Set(live().map((i) => parentOf(i)?.id).filter(Boolean));
  const targets = ps.filter((p) => !(cur.size === 1 && cur.has(p.id) && live().every((i) => parentOf(i)?.id === p.id)));
  const ul = h('ul', { class: 'menu', id: 'proj-pick' },
    targets.map((p) => btn(proj.name(p), { 'data-proj': p.id }, () => finish(p, `"${clip(proj.name(p), 30)}"`), icon('proj'))),
    btn('+ New project…', { 'data-act': 'proj-new' }, () => newProjectForm()),
    live().some(inProj) && btn('Not in a project', { 'data-act': 'proj-none' }, async () => {
      const T = await clarify.ensureTasks();
      if (!T) { toast('Single tasks could not be set up. Connect to the server once, then try again.'); return; }
      $('#dlg-lists').close();
      before?.();
      const its = live().filter(inProj).sort(byPosition);
      const ts = nextTs();
      const was = its.map((i) => ({ entity: 'item', id: i.id, fields: { parent_id: i.parent_id, list_id: i.list_id, position: i.position } }));
      await commit(its.map((i, n) => ({ entity: 'item', id: i.id, fields: { parent_id: null, list_id: T, position: ts + n } })), { ts });
      toast(`${its.length === 1 ? clip(its[0].text) : plural(its.length, 'task', 'tasks')} out of the project`, { label: 'Undo', run: () => commit(was) });
    }));
  ul.addEventListener('keydown', (e) => {
    const bs = [...ul.querySelectorAll('.menu-btn')];
    const k = bs.indexOf(document.activeElement);
    const d = e.key === 'ArrowDown' || e.key === 'j' ? 1 : e.key === 'ArrowUp' || e.key === 'k' ? -1 : 0;
    if (!d || !bs.length) return;
    e.preventDefault();
    bs[(k + d + bs.length) % bs.length].focus();
  });
  function newProjectForm() {
    const nm = h('input', { name: 'project-name', autocomplete: 'off', maxlength: 200, 'aria-label': 'Name', required: true });
    const goal = h('textarea', { name: 'project-goal', rows: 2, maxlength: 2000, 'aria-label': 'Goal', placeholder: 'What does "done" look like?' });
    const err = h('p', { class: 'cl-err', role: 'alert' });
    const form = h('form', { class: 'email-form', 'data-form': 'project-move-new' },
      h('label', { class: 'field' }, 'Name', nm), h('label', { class: 'field' }, 'Goal (optional)', goal), err,
      h('button', { type: 'submit', class: 'btn primary', text: 'Create project and move' }));
    let busy = false;
    form.addEventListener('submit', async (e) => {
      e.preventDefault();
      if (busy || !nm.value.trim()) return;
      busy = true;
      try {
        const T = await clarify.ensureTasks();
        if (!T) { err.textContent = 'Single tasks could not be set up. Connect to the server once, then try again.'; return; }
        const np = proj.projectChanges(T, { name: nm.value, goal: goal.value, area: scopeArea() });
        await finish(null, `new project "${clip(nm.value.trim(), 30)}"`, Object.assign(np.changes, { pid: np.id }), T);
      } finally { busy = false; }
    });
    openSheet('#dlg-lists', (b) => b.replaceChildren(h('h2', { text: 'New project' }), form));
    nm.focus({ preventScroll: true });
  }
  openSheet('#dlg-lists', (body) => fill(body, h('h2', { text: `Move ${plural(live().length, 'task', 'tasks')} to a project` }), ul));
  if (LAPTOP.matches) ul.querySelector('.menu-btn')?.focus({ preventScroll: true });
}

// ---------- sheets ----------
// Open sheets, bottom first. A sub-view (Settings, Trash, Manage ...) is a second sheet over the menu, so Esc,
// Back and a backdrop tap close only the top one and the menu below keeps its state.
const sheetStack = [];
const topSheet = () => sheetStack.findLast((d) => d.open) || document.querySelector('dialog[open]');
/** Open a sub-view as a layer over the menu. */
const openSub = (draw) => openSheet('#dlg-sub', draw);
/** Close the top sub-view and show the menu again, as it was. */
const closeSub = () => $('#dlg-sub').close();
const closeMenus = () => { $('#dlg-sub').close(); $('#dlg-lists').close(); };

// Menu layers (the menu and the sub-views over it) each push one history entry, so the phone back gesture
// closes just the top layer. A layer closed any other way gives its entry back with history.go(-n).
const LAYERS = ['#dlg-lists', '#dlg-sub', '#dlg-review', '#dlg-clarify'];
let giveBack = 0;      // entries to remove after layers closed by Esc, button, backdrop ...
let ignorePops = 0;    // popstate events caused by our own history.go()
let popClosed = false; // the current popstate belongs to a layer (the selection handler must skip it)
function layerOpened(d) {
  d._layer = true;
  try { history.pushState({ layer: 1 }, '', location.href); } catch { d._layer = false; }
}
function layerClosed(d) {
  d._layer = false;
  const extra = d._extra || 0;   // history entries of settings subpages still open
  d._extra = 0; d._sub = null;
  if (d._viaPop) { d._viaPop = false; return; }
  giveBack += 1 + extra;
  if (giveBack === 1 + extra) setTimeout(() => {  // one go(-n) for all layers that closed together
    const n = giveBack; giveBack = 0;
    ignorePops++;
    history.go(-n);
  }, 0);
}
window.addEventListener('popstate', () => {
  const mine = () => { popClosed = true; setTimeout(() => { popClosed = false; }, 0); };
  if (ignorePops) { ignorePops--; mine(); return; }
  const top = sheetStack.findLast((d) => d.open && d._layer);
  if (!top) return;
  mine();
  if (top._sub) { top._extra = 0; top._sub(); return; }  // back from a settings subpage to the list
  top._viaPop = true;
  top.close();
});

function openSheet(id, draw) {
  const d = $(id);
  draw(d.querySelector(".sheet-body"));
  if (!d.open) {
    if (!d._stacked) {
      d._stacked = true;
      d.addEventListener('close', () => {
        const i = sheetStack.indexOf(d);
        if (i >= 0) sheetStack.splice(i, 1);
        if (d._layer) layerClosed(d);
      });
    }
    sheetStack.push(d);
    if (LAYERS.includes(id)) layerOpened(d);
    d.showModal();
    // showModal() focuses the first control; a ring on the first row looks wrong after a tap.
    const a = document.activeElement;
    // The task sheet on a laptop starts in shortcut mode, so its keys must work before the first frame too.
    const keysFirst = id === '#dlg-edit' && LAPTOP.matches;
    if (a && a !== d && d.contains(a) && (keysFirst || !a.matches('input, textarea, select, [contenteditable]'))) d.focus({ preventScroll: true });
  }
  return d;
}
$('#dlg-sub').addEventListener('close', () => {  // the menu below may be stale (colour, rename, restore, delete)
  const ul = $('#dlg-lists').open && $('#menu-lists');
  if (ul && !ul.querySelector('input')) fillMenuLists(ul);
});
for (const d of document.querySelectorAll('dialog.sheet')) {
  d.addEventListener('click', (e) => { if (e.target === d) d.close(); });
}

const LAPTOP = matchMedia('(hover: hover) and (pointer: fine)');
/** Keys of the edit sheet on a laptop (shown as badges by the CSS through data-key). */
const SHEET_KEYS = { date: 'd', remind: 'r', repeat: 'p', store: 's', list: 'l', tag: 't', state: 'w', focus: 'f', area: 'a', project: 'g', context: 'c' };
$('#dlg-edit').addEventListener('keydown', (e) => {
  const d = $('#dlg-edit');
  if (e.defaultPrevented || e.isComposing || !LAPTOP.matches) return;
  const a = document.activeElement;
  const typing = a && a !== d && a.matches('input, textarea, select, [contenteditable]');
  if (e.key === 'Enter' && e.ctrlKey) { e.preventDefault(); d.querySelector('[data-act=save]')?.click(); return; }
  if (e.key === 'Escape' && typing) { e.preventDefault(); d.focus({ preventScroll: true }); return; }
  if (typing || e.ctrlKey || e.metaKey || e.altKey || e.shiftKey) return;
  if (pickKey(d, e)) { e.preventDefault(); return; }
  const toEnd = (el) => { el.focus(); el.setSelectionRange(el.value.length, el.value.length); };
  if (e.key === 'e') toEnd(d.querySelector('.sh-text'));
  else if (e.key === 'n') toEnd(d.querySelector('.sh-notes'));
  else {
    const chip = Object.entries(SHEET_KEYS).find(([, k]) => k === e.key)?.[0];
    const btn = chip && d.querySelector(`[data-chip=${chip}]`);
    if (!btn) return;
    btn.click();
    // The click drew the chips again, so look at the new picks: the current choice, else the first one.
    const box = d.querySelector('.sc-picks:not([hidden])');
    if (box && !box.contains(document.activeElement)) (box.querySelector('button[aria-pressed=true]') || box.querySelector('button, input'))?.focus();
  }
  e.preventDefault();
});
/** Keys in the open quick picks: the number on a pick (0 = none), j/k or arrows to walk, Enter or Space to choose. */
function pickKey(d, e) {
  const box = d.querySelector('.sc-picks:not([hidden])');
  if (!box) return false;
  const bs = [...box.querySelectorAll('button')];
  const at = bs.indexOf(document.activeElement);
  const step = ['j', 'ArrowDown', 'ArrowRight'].includes(e.key) ? 1 : ['k', 'ArrowUp', 'ArrowLeft'].includes(e.key) ? -1 : 0;
  if (step && bs.length) {
    bs[at < 0 ? (step > 0 ? 0 : bs.length - 1) : (at + step + bs.length) % bs.length].focus();
    return true;
  }
  const n = /^[0-9]$/.test(e.key) ? bs.findIndex((b) => b.dataset.key === e.key) : e.key === 'Enter' || e.key === ' ' ? at : -1;
  if (n < 0) return /^[0-9]$/.test(e.key);
  bs[n].click();
  // The picks were drawn again: stay on the same pick while they are open, else go back to the sheet.
  if (d.open && (document.activeElement === document.body || document.activeElement === d)) {
    (d.querySelectorAll('.sc-picks:not([hidden]) button')[n] || d).focus({ preventScroll: true });
  }
  return true;
}
/** Number the picks for pickKey: 0 for "none", 1 to 9 for the others. */
function numberPicks(box) {
  let n = 0;
  for (const b of box.querySelectorAll(':scope > .sp')) {
    const k = b.dataset.pick || '';
    if (k === 'none' || k.endsWith('-none')) b.dataset.key = '0';
    else if (k !== 'context-add' && n < 9) b.dataset.key = String(++n);
  }
}

/** After a reminder was saved: make sure notifications can arrive, and say so if not. */
function ensureReminderPush() {
  enablePush().then((st) => {
    if (st !== 'on') toast('Reminder saved, but notifications are off. Turn them on in the menu.', null, 6000);
  }, () => toast('Reminder saved, but notifications could not be turned on (offline?). Try again from the menu.', null, 6000));
}

/** `opts.date`: open with the date picks showing; `opts.pick`: also open the date picker. */
function openEdit(id, opts = {}) {
  const i = S.items.get(id);
  if (!i || !S.lists.get(i.list_id)) return;
  openItemSheet(i, false, opts);
}

/** "New item" mode of the edit sheet: prefilled from the add box, saved with Add. */
function openNewItem() {
  const { project, list: l } = pendTarget();
  const pn = pendNow();
  const raw = $('#add-input').value;
  if (!l) return;
  let text = raw.trim(), store = null, tags = [];
  if (l.kind === 'tasks') ({ text, tags } = extractTags(stripMatches(raw, S.match, S.rmatch)));
  if (l.kind === 'shopping') {
    const p = parseQuickAdd(raw, storeInfo().known);
    if (p) { text = p.text; store = p.store || S.chip || null; tags = p.tags; } else text = '';
  }
  const draft = { id: uuid(), list_id: l.id, text, store, tags: tags.length ? tags : null, notes: '', done: false, done_at: null,
    due: l.kind === 'tasks' ? (S.pend.due || (currentList()?.id === TODAY_ID ? dayYmd(0) : null)) : null, remind_at: l.kind === 'tasks' ? S.pend.remind : null,
    repeat: l.kind === 'tasks' ? S.pend.repeat : null, position: 0, deleted: false, created_by: S.user?.id ?? null, created_at: 0 };
  if (l.kind === 'tasks') Object.assign(draft, { context: pn.context, area: pn.area, ...(pn.state ? { state: pn.state } : {}) });
  openItemSheet(draft, true, { projectId: project?.id });
}

/**
 * The compact edit sheet for an existing item (isNew false) or a not yet saved one (isNew true).
 * Text and notes are plain lines; date, reminder, list (tasks) or store, list (shopping) are chips
 * whose quick picks open inline under the chip row.
 */
function openItemSheet(i, isNew, opts = {}) {
  const st = { text: i.text, tags: normalizeTags(i.tags), stores: splitStores(i.store), other: '', due: i.due || '', remind: i.remind_at || null, repeat: i.repeat || null,
    orig: { due: i.due || '', remind: i.remind_at || null, repeat: i.repeat || null }, rmatch: null,
    state: stateOf(i), wfor: i.waiting_for || null, sdate: i.state_date || null, area: isNew ? i.area || newArea(S.lists.get(i.list_id)) : i.area || null, context: i.context || null, projectId: opts.projectId || null,
    notes: i.notes || '', listId: i.list_id, email: !!i.remind_email, emailHint: false, open: opts.date && S.lists.get(i.list_id)?.kind === 'tasks' ? 'date' : null, auto: null, match: null, dropped: new Set(), datePick: !!opts.pick, remindPick: false };
  const known = storeInfo().known;
  S.sheetNew = isNew;
  openSheet('#dlg-edit', function draw(b) {
    const list = () => S.lists.get(st.listId);
    const isShop = () => list().kind === 'shopping';

    // ----- text with date phrase highlight -----
    const textIn = h('textarea', { name: 'text', class: 'sh-text', rows: 1, required: true, autocomplete: 'off',
      enterkeyhint: 'done', 'aria-label': 'Text', placeholder: isShop() ? 'Item' : 'Task' }, st.text);
    const growText = () => { textIn.style.height = 'auto'; textIn.style.height = `${textIn.scrollHeight}px`; };
    const hlIn = h('span');
    const paintHl = () => {
      const v = textIn.value, parts = [];
      let at = 0;
      for (const m of [st.match, st.rmatch].filter(Boolean).sort((x, y) => x.start - y.start)) {
        parts.push(document.createTextNode(v.slice(at, m.start)), h('mark', { text: v.slice(m.start, m.end) }));
        at = m.end;
      }
      hlIn.replaceChildren(...parts, document.createTextNode(v.slice(at)));
    };
    /**
     * Date and repeat phrases in the text (task lists only): same rules as the add box.
     * A value is replaced while it is empty, still the one the task was opened with, or set by an earlier
     * phrase; a value picked by hand in the sheet is kept. Removing the phrase restores the earlier value.
     */
    function syncSheetDates() {
      const sig = () => JSON.stringify([st.due, st.remind, st.repeat, st.auto, st.match && st.match.phrase, st.rmatch && st.rmatch.phrase]);
      const before = sig();
      const tasks = !isShop() && st.text;
      const rfound = tasks ? findRepeat(st.text, st.dropped) : null;
      const found = tasks ? findOne(st.text, rfound, st.dropped) : null;
      if (st.auto) {
        const a = st.auto;
        if (a.due != null && st.due === a.due) st.due = a.prev.due;
        if (a.remind != null && st.remind === a.remind) st.remind = a.prev.remind;
        if (a.repeat != null && st.repeat === a.repeat) st.repeat = a.prev.repeat;
        st.auto = null;
      }
      st.match = found;
      st.rmatch = rfound;
      if (found || rfound) {
        const auto = { due: null, remind: null, repeat: null, prev: { due: st.due, remind: st.remind, repeat: st.repeat } };
        const free = (cur, orig) => !cur || cur === orig;
        if (found) {
          const remind = found.remind ? toUtcIso(found.remind.getTime()) : null;
          if (free(st.due, st.orig.due)) st.due = auto.due = found.due;
          if (remind && free(st.remind, st.orig.remind)) st.remind = auto.remind = remind;
        }
        if (rfound && free(st.repeat, st.orig.repeat)) {
          st.repeat = auto.repeat = rfound.rule;
          if (!found && free(st.due, st.orig.due)) st.due = auto.due = firstOccurrence(rfound.rule, ymd(new Date()));
        }
        st.auto = auto;
      }
      paintHl();
      return before !== sig();
    }
    /** x on a chip the phrase filled: keep the words as plain text and clear what the phrase set. */
    function dropPhrase(m) {
      const a = st.auto;
      st.dropped.add(m.phrase.toLowerCase());
      syncSheetDates();
      if (a?.due != null && st.due === a.prev.due) st.due = '';
      if (a?.remind != null && st.remind === a.prev.remind) st.remind = null;
    }
    textIn.addEventListener('input', () => {
      if (/[\r\n]/.test(textIn.value)) { // pasted line breaks become spaces; the caret stays put
        const at = textIn.selectionStart, flat = (x) => x.replace(/\s*[\r\n]+\s*/g, ' ');
        const pos = flat(textIn.value.slice(0, at)).length;
        textIn.value = flat(textIn.value);
        textIn.setSelectionRange(pos, pos);
      }
      st.text = textIn.value;
      growText();
      if (syncSheetDates()) paintChips();
    });
    // Suggestions for the word being typed (names of places, projects, lists, stores, tags ...).
    const sugRow = h('div', { class: 'sug sug-over', hidden: true, role: 'group', 'aria-label': 'Suggestions' });
    const sheetCands = () => {
      const have = [...st.tags, ...extractTags(st.text).tags];
      const tags = knownTags().filter((t) => !have.includes(t)).map((name) => ({ kind: 'tag', name }));
      if (isShop()) return [...storeNames().filter((k) => !st.stores.some((x) => x.toLowerCase() === k.toLowerCase())).map((name) => ({ kind: 'store', name })), ...tags];
      const out = [];
      if (hasContext()) out.push(...contextList().filter((c) => c.key !== st.context).map((c) => ({ kind: 'context', name: c.name, key: c.key })));
      if (hasArea()) out.push(...areaList().filter((a) => a.key !== st.area).map((a) => ({ kind: 'area', name: a.name, key: a.key })));
      if (!simple() && showProjects() && (isNew || (!i.done && projectable(S.items.get(i.id))))) {
        const cur = st.projectId || parentOf(i)?.id;
        out.push(...proj.projects().filter((p) => p.id !== i.id && p.id !== cur).map((p) => ({ kind: 'project', name: proj.name(p), id: p.id, listId: p.list_id })));
      }
      out.push(...tags);
      out.push(...targetLists().filter((x) => x.id !== st.listId || st.projectId).map((x) => ({ kind: 'list', name: listLabel(x), id: x.id })));
      if (!simple()) {
        out.push(...STATE_CANDS.filter((c) => c.value === 'waiting' ? st.state !== 'waiting' : !(st.state === 'later' && !st.sdate)));
      }
      return out;
    };
    const sug = makeSuggest(textIn, sugRow, { cls: 'sp', cands: sheetCands, blocked: () => [st.match, st.rmatch], time: () => st.match,
      take: (c, w) => {
        const r = swapWord(textIn.value, w, '');
        textIn.value = r.text;
        textIn.setSelectionRange(r.caret, r.caret);
        if (c.kind === 'context') st.context = c.key;
        else if (c.kind === 'area') st.area = c.key;
        else if (c.kind === 'state') Object.assign(st, { state: c.value, wfor: null, sdate: null });
        else if (c.kind === 'project') { st.projectId = c.id; st.listId = c.listId; }
        else if (c.kind === 'list') setList(c.id);
        else if (c.kind === 'tag') st.tags = normalizeTags([...st.tags, c.name]);
        else if (c.kind === 'store') st.stores = [...st.stores, c.name];
        textIn.dispatchEvent(new Event('input'));
        paintChips();
        paintTags();
      } });
    for (const ev of ['input', 'keyup', 'click', 'focus']) textIn.addEventListener(ev, sug.update);
    // Enter saves (a one-line field that wraps); soft keyboards must not add a line break either.
    textIn.addEventListener('keydown', (e) => {
      if (sug.key(e)) return;
      if (e.key === 'Enter' && !e.isComposing) { e.preventDefault(); form.requestSubmit(); }
    });
    textIn.addEventListener('beforeinput', (e) => { if (e.inputType === 'insertLineBreak') { e.preventDefault(); form.requestSubmit(); } });

    const notesIn = h('textarea', { name: 'notes', class: 'sh-notes', rows: 1, placeholder: 'Notes', 'aria-label': 'Notes' }, st.notes);
    // Read-only view with clickable links; the first tap elsewhere (or focus, or the e / n key) switches the field to editing.
    let armed = false; // showModal() focuses the first field; that must not count as the user's tap
    const viewOf = (cls, input, wrap, content, ph) => {
      const v = h('div', { class: `sh-view ${cls}${content ? '' : ' ph'}`, 'data-view': input.name }, content ? linkNodes(content) : ph);
      input.addEventListener('focus', () => { if (armed && wrap.classList.contains('viewing')) { wrap.classList.remove('viewing'); input.dispatchEvent(new Event('grow')); } });
      v.addEventListener('click', (e) => {
        if (e.target.closest('a.lnk')) return; // the link opens in a new tab
        let pos = input.value.length;
        const c = document.caretPositionFromPoint?.(e.clientX, e.clientY);
        const node = c?.offsetNode, off = c?.offset;
        let n = node, o = off;
        if (!n && document.caretRangeFromPoint) { const r = document.caretRangeFromPoint(e.clientX, e.clientY); n = r?.startContainer; o = r?.startOffset; }
        if (content && n && v.contains(n)) {
          const r = document.createRange();
          r.setStart(v, 0); r.setEnd(n, o);
          pos = Math.min(r.toString().length, input.value.length);
        }
        wrap.classList.remove('viewing');
        input.dispatchEvent(new Event('grow'));
        input.focus({ preventScroll: true });
        input.setSelectionRange(pos, pos);
      });
      wrap.classList.toggle('viewing', true);
      return v;
    };
    const grow = () => { notesIn.style.height = 'auto'; notesIn.style.height = `${notesIn.scrollHeight}px`; };
    notesIn.addEventListener('input', () => { st.notes = notesIn.value; grow(); });
    notesIn.addEventListener('grow', grow);
    textIn.addEventListener('grow', growText);

    // ----- tags: removable chips plus an add button; "#word" typed in the text is added on save -----
    const tagRow = h('div', { class: 'sc-row tag-row' });
    const typedTags = () => extractTags(st.text).tags.filter((t) => !st.tags.includes(t));
    function paintTags() {
      const tagChip = (t, typed) => h('span', { class: `sc${typed ? ' typed' : ''}`, 'data-set': 'true', 'data-tag': t },
        h('span', { class: 'sc-main', text: `#${t}` }),
        !typed && h('button', { type: 'button', class: 'sc-x', 'data-clear-tag': t, 'aria-label': `Remove tag ${t}`, text: '×',
          onclick: () => { st.tags = st.tags.filter((x) => x !== t); paintTags(); } }));
      fill(tagRow, ...st.tags.map((t) => tagChip(t, false)), ...typedTags().map((t) => tagChip(t, true)),
        h('span', { class: 'sc', 'data-set': 'false', 'data-key': SHEET_KEYS.tag },
          h('button', { type: 'button', class: 'sc-main', 'data-chip': 'tag', 'aria-expanded': String(st.open === 'tag'),
            onclick: () => toggle('tag') }, '#', h('span', { class: 'sc-label', text: 'Add tag' }))));
    }
    textIn.addEventListener('input', paintTags);

    // ----- chips -----
    const chipRow = h('div', { class: 'sc-row' });
    const picksBox = h('div', { class: 'sc-picks', hidden: true });
    const toggle = (k) => { st.open = st.open === k ? null : k; paintChips(); paintTags(); };
    const chip = (key, emoji, label, set, onClear) => h('span', { class: 'sc', 'data-set': String(set), 'data-key': SHEET_KEYS[key] },
      h('button', { type: 'button', class: 'sc-main', 'data-chip': key, 'aria-expanded': String(st.open === key), onclick: () => toggle(key) },
        emoji, h('span', { class: 'sc-label', text: label })),
      set && onClear && h('button', { type: 'button', class: 'sc-x', 'data-clear': key, 'aria-label': `Clear ${key}`, text: '×', onclick: onClear }));
    const dropOr = (clear) => () => {
      if (st.match && st.auto) dropPhrase(st.match); else clear();
      paintChips();
    };

    /** Move the item to another list (a picked project is dropped). */
    const setList = (id) => {
      st.listId = id; st.projectId = null;
      if (isShop() && (st.match || st.rmatch)) { st.match = null; st.rmatch = null; st.auto = null; }
      syncSheetDates();
    };

    /** Area: tasks and projects of task lists; a project step follows its project. */
    const hasContext = () => !simple() && !isShop();
    /** Take over a place typed in the Context picks (Enter, Add, or Save with the text still in the field). */
    const takeContext = () => {
      const name = picksBox.querySelector('input[name=context-new]')?.value || '';
      if (name.trim() && hasContext()) st.context = addContext(name);
    };
    const hasArea = () => !simple() && !isShop() && !st.projectId && !(i.parent_id && parentOf(i)) && (areaList().length > 0 || !!st.area);
    const stateLabel = () => st.state === 'waiting' ? `Waiting${st.wfor ? `: ${st.wfor}` : ''}${st.sdate ? ` · ${dueInfo(st.sdate)[0]}` : ''}`
      : st.state === 'later' ? (st.sdate ? `Later: ${dueInfo(st.sdate)[0]}` : 'Someday') : 'State';
    function paintChips() {
      const shop = isShop();
      form.dataset.c = colorOf(list());
      const pick = (label, key, run, on) => h('button', { type: 'button', class: 'sp', 'data-pick': key,
        'aria-pressed': on == null ? null : String(!!on), onclick: run, text: label });
      const close = (fn) => () => { fn(); st.open = null; paintChips(); };
      const l = list();
      fill(chipRow,
        !shop && chip('date', '📅', st.due ? dueInfo(st.due)[0] : 'Date', !!st.due,
          dropOr(() => { st.due = ''; })),
        !shop && chip('remind', ['🔔', st.remind && st.email && h('span', { class: 'sc-mail', 'data-mail': 'on', title: 'Also by email', 'aria-label': 'Also by email', text: '✉️' })], st.remind ? remindLabel(st.remind) : 'Remind', !!st.remind,
          st.remind && (() => {
            if (st.match && st.auto && st.auto.remind === st.remind) dropPhrase(st.match); else st.remind = null;
            paintChips();
          })),
        !shop && chip('repeat', '🔁', st.repeat ? describeRepeat(st.repeat) : 'Repeat', !!st.repeat, () => {
          if (st.rmatch && st.auto?.repeat != null && st.auto.repeat === st.repeat) { st.dropped.add(st.rmatch.phrase.toLowerCase()); syncSheetDates(); } else st.repeat = null;
          paintChips();
        }),
        !simple() && !shop && chip('state', st.state === 'waiting' ? '⏳' : st.state === 'later' ? '💤' : '○', stateLabel(), st.state !== 'normal',
          () => { st.state = 'normal'; st.wfor = null; st.sdate = null; paintChips(); }),
        hasContext() && chip('context', '⌖', contextName(st.context) || st.context || 'Context', !!st.context, () => { st.context = null; paintChips(); }),
        hasArea() && chip('area', '◐', areaName(st.area) || st.area || 'Area', !!st.area, () => { st.area = null; paintChips(); }),
        showFocus() && !shop && !isNew && !i.done && st.state === 'normal' && h('span', { class: 'sc', 'data-set': String(S.focus.has(i.id)), 'data-key': SHEET_KEYS.focus },
          h('button', { type: 'button', class: 'sc-main', 'data-chip': 'focus', 'aria-pressed': String(S.focus.has(i.id)), onclick: () => toggleFocus(i.id) },
            '★', h('span', { class: 'sc-label', text: 'Focus' }))),
        shop && chip('store', '🏪', storeLabel() || 'Store', !!storeLabel(), () => { st.stores = []; st.other = ''; paintChips(); }),
        !shop && (st.projectId || (!isNew && !i.done && projectable(S.items.get(i.id)))) && h('span', { class: 'sc', 'data-set': String(!!st.projectId || parentOf(i)?.kind === 'project'), 'data-key': SHEET_KEYS.project },
          h('button', { type: 'button', class: 'sc-main', 'data-chip': 'project', onclick: () => { if (!isNew) projectSheet([i], () => { submitEdit(); $('#dlg-edit').close(); }); } },
            icon('proj'), h('span', { class: 'sc-label', text: st.projectId ? proj.name(S.items.get(st.projectId)) : parentOf(i)?.kind === 'project' ? proj.name(parentOf(i)) : 'Project' })),
          st.projectId && h('button', { type: 'button', class: 'sc-x', 'data-clear': 'project', 'aria-label': 'Clear project', text: '×',
            onclick: () => { st.projectId = null; st.listId = i.list_id; paintChips(); } })),
        h('span', { class: 'sc', 'data-set': 'true', 'data-key': SHEET_KEYS.list },
          h('button', { type: 'button', class: 'sc-main', 'data-chip': 'list', 'aria-expanded': String(st.open === 'list'), onclick: () => toggle('list') },
            h('span', { class: 'ldot' }), h('span', { class: 'sc-label', text: listLabel(l) }))));

      let picks = null;
      if (st.open === 'area' && hasArea()) {
        picks = [pick('No area', 'area-none', close(() => { st.area = null; }), !st.area),
          ...areaList().map((a) => pick(a.name, `area:${a.key}`, close(() => { st.area = a.key; }), st.area === a.key))];
      } else if (st.open === 'context' && hasContext()) {
        picks = [pick('No context', 'context-none', close(() => { st.context = null; }), !st.context),
          ...contextList().map((c) => pick(c.name, `context:${c.key}`, close(() => { st.context = c.key; }), st.context === c.key)),
          h('input', { name: 'context-new', class: 'sp-in', autocomplete: 'off', maxlength: 40, placeholder: 'New place\u2026', 'aria-label': 'New place',
            onkeydown: (e) => { if (e.key === 'Enter') { e.preventDefault(); close(takeContext)(); } } }),
          pick('Add', 'context-add', close(takeContext))];
      } else if (st.open === 'state') {
        const set = (state, d = null) => close(() => { st.state = state; st.wfor = null; st.sdate = d; });
        const when = h('input', { type: 'date', name: 'state-pick', class: 'sp-in', 'aria-label': st.state === 'waiting' ? 'Follow-up date' : 'Return date', value: st.sdate || '',
          onchange: (e) => { st.sdate = e.target.value || null; chipRow.querySelector('[data-chip=state] .sc-label').textContent = stateLabel(); } });
        picks = [
          pick('Normal', 'normal', set('normal'), st.state === 'normal'),
          pick('Waiting', 'waiting', () => {
            st.state = 'waiting'; paintChips();
            picksBox.querySelector('input[name=waiting-for]')?.focus();
          }, st.state === 'waiting'),
          pick('Later: tomorrow', 'later-tomorrow', set('later', dayYmd(1)), st.state === 'later' && st.sdate === dayYmd(1)),
          pick('Later: next week', 'later-nextweek', set('later', nextMondayYmd()), st.state === 'later' && st.sdate === nextMondayYmd()),
          pick('Someday', 'someday', set('later', null), st.state === 'later' && !st.sdate),
          ...(st.state === 'waiting' ? [h('input', { name: 'waiting-for', class: 'sp-in', autocomplete: 'off', placeholder: 'Waiting for…', 'aria-label': 'Waiting for', value: st.wfor || '', maxlength: 200,
            oninput: (e) => { st.wfor = e.target.value.trim() || null; chipRow.querySelector('[data-chip=state] .sc-label').textContent = stateLabel(); },
            onkeydown: (e) => { if (e.key === 'Enter') { e.preventDefault(); st.open = null; paintChips(); } } })] : []),
          ...(st.state !== 'normal' ? [when] : [])];
      } else if (st.open === 'date') {
        const next = nextMondayYmd;
        const dateIn = h('input', { type: 'date', name: 'due-pick', 'aria-label': 'Due date', value: st.due, hidden: !st.datePick,
          onchange: (e) => { if (e.target.value) { st.due = e.target.value; st.datePick = false; st.open = null; paintChips(); } } });
        picks = [
          pick('Today', 'today', close(() => { st.due = dayYmd(0); }), st.due === dayYmd(0)),
          pick('Tomorrow', 'tomorrow', close(() => { st.due = dayYmd(1); }), st.due === dayYmd(1)),
          pick('Next week', 'nextweek', close(() => { st.due = next(); }), st.due === next()),
          pick('Pick…', 'pick', () => { st.datePick = true; paintChips(); const x = picksBox.querySelector('input'); x.focus(); x.showPicker?.(); }),
          dateIn];
      } else if (st.open === 'remind') {
        const now = Date.now();
        const remindIn = h('input', { type: 'datetime-local', name: 'remind-pick', 'aria-label': 'Reminder date and time', hidden: !st.remindPick,
          value: toLocalInput(st.remind ? new Date(st.remind).getTime() : atLocal(1, 9)),
          onchange: (e) => { if (e.target.value) { st.remind = toUtcIso(new Date(e.target.value).getTime()); st.remindPick = false; st.open = null; paintChips(); } } });
        const set = (t) => close(() => { st.remind = toUtcIso(t); });
        picks = [
          pick('In 1 hour', '1h', set(now + 36e5)),
          atLocal(0, 18) > now && pick('Today 18:00', 'today', set(atLocal(0, 18))),
          pick('Tomorrow 9:00', 'tomorrow', set(atLocal(1, 9))),
          pick('Pick…', 'pick', () => { st.remindPick = true; paintChips(); const x = picksBox.querySelector('input'); x.focus(); x.showPicker?.(); }),
          remindIn,
          S.user?.email_enabled && h('button', { type: 'button', class: 'sp sp-mail', 'data-pick': 'email', role: 'switch',
            'aria-checked': String(st.email), 'aria-pressed': String(st.email), onclick: () => {
              if (!S.user.email) { st.emailHint = true; paintChips(); return; }
              st.email = !st.email; st.emailHint = false; paintChips();
            } }, '✉️ Also by email'),
          S.user?.email_enabled && st.emailHint && h('p', { class: 'hint-txt sp-hint', 'data-hint': 'email' },
            'You have no email address yet. ',
            h('button', { type: 'button', class: 'link-btn', 'data-act': 'email-settings', text: 'Add it in Settings',
              onclick: () => { $('#dlg-edit').close(); openSettings('reminders'); } }))];
      } else if (st.open === 'repeat') {
        const r = parseRule(st.repeat);
        const wdOf = (ymdStr) => { const [y, m, d] = ymdStr.split('-').map(Number); return WEEKDAYS[(new Date(y, m - 1, d).getDay() + 6) % 7]; };
        // Setting a repeat on a task without a due date gives it the first occurrence.
        const apply = (rule) => {
          st.repeat = formatRule(rule);
          if (!st.due || (st.repDue && st.due === st.repDue)) st.due = st.repDue = firstOccurrence(st.repeat, ymd(new Date()));
          paintChips();
        };
        const unit = (u, label) => pick(label, u, () => {
          const cr = parseRule(st.repeat);
          if (u === cr?.unit) return;
          const rule = { unit: u, n: 1 };
          if (u === 'w') rule.days = [st.due ? wdOf(st.due) : WEEKDAYS[(new Date().getDay() + 6) % 7]];
          apply(rule);
        }, r?.unit === u);
        picks = [
          pick('None', 'none', close(() => { st.repeat = null; }), !r),
          unit('d', 'Daily'), unit('w', 'Weekly'), unit('m', 'Monthly'), unit('y', 'Yearly')];
        if (r) {
          picks.push(h('label', { class: 'sp-n' }, 'Every ',
            h('input', { type: 'number', name: 'repeat-n', min: 1, max: 365, inputmode: 'numeric', class: 'sp-in sp-num', value: r.n, 'aria-label': 'Repeat every',
              oninput: (e) => {
                const n = Math.min(365, Math.max(1, Math.floor(+e.target.value) || 1));
                st.repeat = formatRule({ ...r, n });
                chipRow.querySelector('[data-chip=repeat] .sc-label').textContent = describeRepeat(st.repeat);
              },
              onkeydown: (e) => { if (e.key === 'Enter') { e.preventDefault(); st.open = null; paintChips(); } } }),
            { d: 'days', w: 'weeks', m: 'months', y: 'years' }[r.unit]));
          if (r.unit === 'w') {
            const names = ['M', 'T', 'W', 'T', 'F', 'S', 'S'];
            picks.push(h('div', { class: 'sp-days' }, WEEKDAYS.map((d, k) => h('button', { type: 'button', class: 'sp sp-day', 'data-day': d,
              'aria-pressed': String(!!r.days?.includes(d)), 'aria-label': ['Monday', 'Tuesday', 'Wednesday', 'Thursday', 'Friday', 'Saturday', 'Sunday'][k],
              onclick: () => {
                const cr = parseRule(st.repeat);
                const set = new Set(cr.days || []);
                if (!set.delete(d)) set.add(d);
                apply({ ...cr, days: set.size ? WEEKDAYS.filter((x) => set.has(x)) : null });
              }, text: names[k] }))));
          }
        }
      } else if (st.open === 'list') {
        picks = targetLists().map((x) => h('button', { type: 'button', class: 'sp sp-list', 'data-c': colorOf(x), 'data-list': x.id,
          'aria-pressed': String(x.id === st.listId),
          onclick: () => { setList(x.id); st.open = null; paintChips(); } }, h('span', { class: 'ldot' }), x.name, isShared(x) && icon('users')));
      } else if (st.open === 'tag') {
        const addTag = (raw) => { st.tags = normalizeTags([...st.tags, ...raw.split(/[\s,]+/)]); };
        const tagIn = h('input', { name: 'tag', class: 'sp-in', autocomplete: 'off', placeholder: 'New tag', 'aria-label': 'New tag',
          onkeydown: (e) => {
            if (e.key !== 'Enter') return;
            e.preventDefault();
            addTag(e.target.value);
            e.target.value = '';
            paintTags();
            paintChips();
            picksBox.querySelector('input')?.focus();
          } });
        picks = [
          ...knownTags().filter((t) => !st.tags.includes(t)).slice(0, 8).map((t) => pick(`#${t}`, t, () => { addTag(t); paintTags(); paintChips(); })),
          tagIn];
        requestAnimationFrame(() => picksBox.querySelector('input')?.focus());
      } else if (st.open === 'store') {
        const have = new Set(storeSetNames().map((k) => k.toLowerCase()));
        const names = [...storeSetNames(), ...known.filter((k) => !have.has(k.toLowerCase())).slice(0, 8)];
        const has = (n) => st.stores.some((k) => k.toLowerCase() === n.toLowerCase());
        for (const c of st.stores) if (!names.some((k) => k.toLowerCase() === c.toLowerCase())) names.push(c);
        const toggleStore = (n) => () => {
          st.stores = has(n) ? st.stores.filter((k) => k.toLowerCase() !== n.toLowerCase()) : [...st.stores, n];
          paintChips();
        };
        // Chips that fit the typed text (prefix matches first); chosen stores always stay visible.
        const storeChips = () => {
          const q = st.other.trim().replace(/^@+/, '').toLowerCase();
          const hit = q ? names.filter((n) => has(n) || n.toLowerCase().includes(q)) : names;
          const first = (n) => has(n) || n.toLowerCase().startsWith(q);
          const sorted = q ? [...hit.filter(first), ...hit.filter((n) => !first(n))] : hit;
          return sorted.map((n) => pick(n, n, toggleStore(n), has(n)));
        };
        const storeIn = h('input', { name: 'store', class: 'sp-in', autocomplete: 'off', placeholder: 'New store\u2026', 'aria-label': 'New store',
          value: st.other,
          oninput: (e) => {
            st.other = e.target.value;
            chipRow.querySelector('[data-chip=store] .sc-label').textContent = storeLabel() || 'Store';
            picksBox.querySelectorAll('[data-pick]').forEach((x) => x.remove());
            storeIn.before(...storeChips());
            numberPicks(picksBox);
          },
          onkeydown: (e) => {
            if (e.key !== 'Enter') return;
            e.preventDefault();
            st.stores = splitStores(storeValue()); st.other = '';
            paintChips();
            picksBox.querySelector('input')?.focus();
          } });
        picks = [...storeChips(), storeIn];
      }
      picksBox.hidden = !picks;
      fill(picksBox, picks);
      numberPicks(picksBox);
      // Enter in a field of the picks closed them: keep the sheet's keys working.
      if (!picks && LAPTOP.matches && document.activeElement === document.body && $('#dlg-edit').open) $('#dlg-edit').focus({ preventScroll: true });
    }
    const storeSetNames = () => S.storeSet;
    const storeLabel = () => storeValue() || '';

    const titleBox = h('div', { class: 'sh-title', 'data-key': 'e' }, h('div', { class: 'sh-hl', 'aria-hidden': 'true' }, hlIn), textIn, sugRow);
    const notesBox = h('div', { class: 'sh-notes-wrap', 'data-key': 'n' }, notesIn);
    if (!isNew && st.text) titleBox.append(viewOf('sh-vt', textIn, titleBox, st.text, ''));
    notesBox.append(viewOf('sh-vn', notesIn, notesBox, st.notes, 'Notes'));
    // ----- subtasks (saved at once, not with Save) -----
    const subBox = h('div', { class: 'sh-subs', 'data-section': 'subtasks' });
    function paintSubs() {
      if (isNew || isShop() || i.parent_id && parentOf(i)) {
        const p = !isNew && parentOf(i);
        fill(subBox, p && h('p', { class: 'hint-txt sub-of', text: `${proj.isProject(p) ? 'Step' : 'Subtask'} of "${clip(p.text, 40)}"` }));
        return;
      }
      const ks = subtasksOf(i.id);
      if (isOwnList(S.lists.get(i.list_id)) && !proj.isProject(i)) {  // plain tasks of the Inbox and Tasks get no subtasks
        fill(subBox, !i.done && h('button', { type: 'button', class: 'link-btn', 'data-act': 'make-project', text: 'Make it a project',
          onclick: () => { $('#dlg-edit').close(); makeProject(i.id); } }),
        !i.done && h('p', { class: 'hint-txt', text: 'A project is a goal with steps. The task opens as a project, and you add its steps there.' }));
        return;
      }
      const add = h('input', { class: 'sub-add', name: 'subtask', autocomplete: 'off', placeholder: proj.isProject(i) ? 'Add step…' : 'Add subtask…', 'aria-label': proj.isProject(i) ? 'Add step' : 'Add subtask',
        onkeydown: (e) => {
          if (e.key !== 'Enter') return;
          e.preventDefault();
          e.stopPropagation();
          const v = add.value;
          if (v.trim()) addSubtask(i, v).then(() => { paintSubs(); subBox.querySelector('.sub-add')?.focus(); });
        } });
      fill(subBox, h('h3', { class: 'sh-subs-h', text: `${proj.isProject(i) ? 'Steps' : 'Subtasks'}${ks.length ? ` · ${ks.filter((k) => k.done).length}/${ks.length}` : ''}` }),
        ks.map((k) => h('div', { class: `sub-item${k.done ? ' done' : ''}`, 'data-id': k.id },
          h('button', { type: 'button', class: 'sub-tick', 'data-act': 'sub-tick', 'aria-label': k.done ? `Mark "${k.text}" not done` : `Mark "${k.text}" done`,
            onclick: async () => { const ts = nextTs(); await commit([{ entity: 'item', id: k.id, fields: { done: !k.done, done_at: k.done ? null : ts } }], { ts }); paintSubs(); } }, icon('check')),
          h('span', { class: 'sub-t', text: k.text }),
          h('button', { type: 'button', class: 'sub-del', 'data-act': 'sub-del', 'aria-label': `Delete "${k.text}"`, text: '×',
            onclick: async () => { await commit([{ entity: 'item', id: k.id, fields: { deleted: true } }]); paintSubs(); } }))),
        add);
    }
    const form = h('form', { id: 'edit-form', class: 'sh' }, titleBox, notesBox, h('div', { class: 'sc-row' }, chipRow, tagRow), picksBox, subBox,
      h('div', { class: 'sh-foot' },
        isNew
          ? h('button', { type: 'button', class: 'sh-del', 'data-act': 'cancel', text: 'Cancel', onclick: () => $('#dlg-edit').close() })
          : h('button', { type: 'button', class: 'sh-del', 'data-act': 'delete', onclick: () => {
            $('#dlg-edit').close(); deleteItem(i.id, null);
          } }, h('span', { 'aria-hidden': 'true', text: '🗑' }), 'Delete'),
        !isNew && h('button', { type: 'button', class: 'sh-done', 'data-act': 'sheet-done', onclick: () => submitEdit(true) },
          h('span', { 'aria-hidden': 'true', text: i.done ? '↩' : '○' }), i.done ? 'Undo done' : 'Mark done'),
        h('button', { type: 'submit', class: 'sh-go', 'data-act': 'save', text: isNew ? 'Add' : 'Save' })));
    form.addEventListener('submit', (e) => { e.preventDefault(); (isNew ? submitNew : submitEdit)(); });
    fill(b, form);
    paintChips();
    paintTags();
    paintSubs();
    paintHl();
    S.onFocus = paintChips;  // the Focus chip follows changes made through the "Focus is full" prompt
    $('#dlg-edit').addEventListener('close', () => { S.onFocus = null; }, { once: true });
    // Laptop: openSheet has given the focus to the sheet by then, so e and n work before the first frame.
    if (LAPTOP.matches) queueMicrotask(() => { armed = true; });
    requestAnimationFrame(() => {
      grow();
      growText();
      if (document.activeElement?.closest?.('.viewing')) $('#dlg-edit').focus({ preventScroll: true });
      armed = true;
      if (st.open === 'date' && opts.date) {  // opened from a shortcut or menu: the date picks are showing; move focus into them
        const x = picksBox.querySelector(opts.pick ? 'input[type=date]' : 'button');
        x?.focus({ preventScroll: true });
        if (opts.pick) try { x?.showPicker?.(); } catch { /* needs a user gesture */ }
        return;
      }
      // Only if focus was not already moved to another field of the sheet (tap on notes within the first frame).
      const a = document.activeElement;
      if (a !== textIn && a !== document.body && b.contains(a) && a.matches('input, textarea, select, [contenteditable]')) return;
      if (LAPTOP.matches && a !== document.body && b.contains(a)) return; // a key already moved on (e, or a row of choices)
      // Laptop: start in shortcut mode (focus on the sheet itself); `e` goes to the text.
      if (LAPTOP.matches) { $('#dlg-edit').focus({ preventScroll: true }); return; }
      if (titleBox.classList.contains('viewing')) return; // existing item: links stay clickable until a tap or `e`
      textIn.focus({ preventScroll: true });
      textIn.setSelectionRange(textIn.value.length, textIn.value.length);
    });

    const stripped = () => extractTags((!isShop() ? stripMatches(st.text, st.match, st.rmatch) : st.text).trim());
    const finalText = () => stripped().text;
    const finalTags = () => normalizeTags([...st.tags, ...stripped().tags]);

    function storeValue() {
      const other = st.other.trim().replace(/^@+/, '').replace(/,/g, ' ').trim();
      return joinStores([...st.stores, ...(other ? [matchStore(other, known)] : [])]);
    }

    function submitEdit(toggle = false) {
      takeContext();
      const f = {};
      const text = finalText();
      if (!text) return;
      const shop = isShop();
      if (text !== i.text) f.text = text;
      if (shop && (storeValue() || '') !== (joinStores(splitStores(i.store)) || '')) f.store = storeValue();
      if (!shop) {
        const due = st.due || null;
        if (due !== (i.due || null)) f.due = due;
        if (st.remind !== (i.remind_at || null)) f.remind_at = st.remind;
        if (st.repeat !== (i.repeat || null)) f.repeat = st.repeat;
        const mail = !!(st.remind && st.email);
        if (mail !== !!i.remind_email) f.remind_email = mail;
        if (st.state !== stateOf(i) || (st.wfor || null) !== (i.waiting_for || null) || (st.sdate || null) !== (i.state_date || null)) {
          const w = st.state === 'waiting';
          Object.assign(f, { state: st.state, waiting_for: w ? st.wfor : null, state_date: st.state === 'normal' ? null : st.sdate });
        }
      }
      const tags = finalTags();
      if (JSON.stringify(tags) !== JSON.stringify(normalizeTags(i.tags))) f.tags = tags.length ? tags : null;
      if (st.notes !== (i.notes || '')) f.notes = st.notes;
      if (hasArea() && (st.area || null) !== (i.area || null)) f.area = st.area || null;
      if (hasContext() && (st.context || null) !== (i.context || null)) f.context = st.context || null;
      const moved = st.listId !== i.list_id;
      const wasSub = !!parentOf(i);
      if (moved) f.list_id = st.listId;
      if (moved && wasSub) f.parent_id = null;  // a subtask moved on its own becomes a task of the new list
      const toProj = st.projectId && !shop && proj.isProject(S.items.get(st.projectId)) && projectable(S.items.get(i.id)) && parentOf(i)?.id !== st.projectId ? S.items.get(st.projectId) : null;
      if (toProj) {  // picked as a project: the task becomes its last step
        Object.assign(f, { parent_id: toProj.id, list_id: toProj.list_id, position: Math.max(nextTs(), ...proj.steps(toProj).map((k) => k.position)) + 1000 });
        EXPANDED.add(toProj.id);
        saveExpanded();
      }
      const kidsMoved = moved ? subtasksOf(i.id) : [];
      let askKids = false;
      let ts, adv = null;
      if (toggle && !shop && st.repeat) adv = advanceFields({ ...i, repeat: st.repeat }, st.due, st.remind);
      if (adv) Object.assign(f, adv);
      else if (toggle && !i.done && openKids(i.id).length) askKids = true;  // toggleDone asks about the subtasks after saving
      else if (toggle) { ts = nextTs(); f.done = !i.done; f.done_at = f.done ? ts : null; }
      const name = toProj ? `"${clip(proj.name(toProj), 30)}"` : list().name;
      $('#dlg-edit').close();
      if (Object.keys(f).length) {
        commit([{ entity: 'item', id: i.id, fields: f }, ...kidsMoved.map((k) => ({ entity: 'item', id: k.id, fields: { list_id: st.listId } }))], ts ? { ts } : undefined);
      }
      if (askKids) toggleDone(i.id);
      if (moved || toProj) {
        toast(`Moved to ${clip(name)}`, { label: 'Undo', run: () => commit([
          { entity: 'item', id: i.id, fields: { list_id: i.list_id, ...(wasSub || toProj ? { parent_id: i.parent_id || null } : {}), ...(toProj ? { position: i.position } : {}) } },
          ...kidsMoved.map((k) => ({ entity: 'item', id: k.id, fields: { list_id: i.list_id } }))]) });
      }
      if (adv) toastAdvanced(i, adv, { due: i.due || null, ...('remind_at' in adv ? { remind_at: i.remind_at || null } : {}) });
      if (ts) {
        const prev = { done: !!i.done, done_at: i.done_at || null };
        toast(f.done ? 'Marked done' : 'Marked not done',
          { label: 'Undo', run: () => commit([{ entity: 'item', id: i.id, fields: prev }]) });
      }
      if (f.remind_at) ensureReminderPush();
    }

    function submitNew() {
      if (!$('#dlg-edit').open) return;  // a second tap or Enter after Add must not add the item again
      takeContext();
      const text = finalText();
      if (!text) return;
      const shop = isShop();
      const l = list();
      const fields = { list_id: l.id, text };
      const store = shop ? storeValue() : null;
      const due = shop ? null : st.due || null;
      const remind = shop ? null : st.remind;
      const tags = finalTags();
      if (store) fields.store = store;
      if (tags.length) fields.tags = tags;
      if (due) fields.due = due;
      if (remind) fields.remind_at = remind;
      const mail = !!(remind && st.email);
      if (mail) fields.remind_email = true;
      const repeat = shop ? null : st.repeat;
      if (repeat) fields.repeat = repeat;
      if (!shop && st.state !== 'normal') Object.assign(fields, { state: st.state, waiting_for: st.state === 'waiting' ? st.wfor : null, state_date: st.sdate });
      if (st.notes) fields.notes = st.notes;
      const area = hasArea() ? st.area || null : null;
      if (area) fields.area = area;
      const context = hasContext() ? st.context || null : null;
      if (context) fields.context = context;
      const step = !shop && st.projectId && proj.isProject(S.items.get(st.projectId)) ? S.items.get(st.projectId) : null;
      if (step) { fields.list_id = step.list_id; fields.parent_id = step.id; EXPANDED.add(step.id); saveExpanded(); }
      const ts = nextTs();
      const base = { id: i.id, list_id: fields.list_id, text, store, tags: tags.length ? tags : null, notes: st.notes, done: false, done_at: null, due, remind_at: remind, remind_email: mail, repeat, area, context,
        parent_id: step?.id ?? null, ...(fields.state ? { state: fields.state, waiting_for: fields.waiting_for, state_date: fields.state_date } : {}), position: ts, deleted: false, created_by: S.user?.id ?? null, created_at: ts };
      $('#dlg-edit').close();
      const input = $('#add-input');
      input.value = '';
      resetPend();
      if (S.shareText) S.shareText = null;
      updateDock();
      S.fresh.add(i.id);
      commit([{ entity: 'item', id: i.id, fields, base }], { ts }).then(() => { if (remind) ensureReminderPush(); }, () => {});  // shown at once; commit toasts "Not saved"
      if (step) toast(`Added to "${clip(proj.name(step), 30)}"`);
      else if (l.id !== currentList()?.id) toast(`Added to ${clip(l.name)}`);
    }
  });
}

// Per-device settings (not synced).
// `tabList` is the one list pinned into the phone bottom bar. Older saves may still hold strip, pills, waiting,
// someday and swipe 'lists': they are ignored (the strip, the pills and list swiping are gone).
const PREF_DEFAULTS = { area: '', context: '', swipe: 'menu', tabList: '', next: true, projects: true, reference: true, undoTick: true, tickRight: false, bottomList: false, fixedOrder: ['today', 'inbox', 'focus', 'next', 'projects'] };
const PREFS = { ...PREF_DEFAULTS };
try { Object.assign(PREFS, JSON.parse(localStorage.getItem('todo-prefs') || '{}')); } catch { /* use defaults */ }
if (PREFS.swipe !== 'tick') PREFS.swipe = 'menu';
function setPref(k, v) {
  PREFS[k] = v;
  try { localStorage.setItem('todo-prefs', JSON.stringify(PREFS)); } catch { /* private mode */ }
  if (k === 'bottomList') S.bottomFor = null; // scroll to the end again
  render();
  if (k === 'bottomList' && !v) $('#scroll').scrollTop = 0;
}

/**
 * Phone bottom bar (CSS shows it below 900 px, where the sidebar is hidden): Inbox with its count, Today (which starts
 * with the Focus tasks), Next (with the Waiting and Someday tabs), Projects, optionally the one list the user pinned,
 * and Lists (the lists screen with everything else). A screen hidden in Settings has no tab; with Today hidden the
 * tab opens Focus.
 */
function renderTabs(l) {
  const box = $('#tabs');
  const ib = inbox();
  const day = showToday() ? TODAY : showFocus() ? FOCUS : null;
  const n = ib ? [...S.items.values()].filter((i) => i.list_id === ib.id && !i.deleted && !i.done && !parentOf(i)).length : 0;
  const pinned = PREFS.tabList ? keptLists().find((x) => x.id === PREFS.tabList) : null;
  const tasksL = simple() && S.lists.get(S.tasksId);
  const tabs = simple() ? [
    ib && { id: ib.id, key: 'inbox', name: 'Inbox', label: n ? `Inbox, ${n}` : 'Inbox', icon: 'inbox', n },
    pinned && { id: pinned.id, key: 'pinned', name: pinned.name, label: `${pinned.name} (start list)`, dot: colorOf(pinned) },
    tasksL && { id: tasksL.id, key: 'tasks', name: 'Tasks', label: 'Tasks', icon: 'check' },
    showProjects() && { id: PROJECTS_ID, key: 'projects', name: 'Projects', label: 'Projects', icon: 'proj' },
  ].filter(Boolean) : [
    ib && { id: ib.id, key: 'inbox', name: 'Inbox', label: n ? `Inbox, ${n}` : 'Inbox', icon: 'inbox', n },
    day && { id: day.id, key: 'today', name: day === TODAY ? 'Today' : 'Focus', label: day === TODAY ? 'Focus & Today' : 'Focus', icon: 'star' },
    showNext() && { id: NEXT_ID, key: 'next', name: 'Next', label: 'Next, Waiting and Someday', icon: 'next' },
    showProjects() && { id: PROJECTS_ID, key: 'projects', name: 'Projects', label: 'Projects', icon: 'proj' },
    pinned && { id: pinned.id, key: 'pinned', name: pinned.name, label: `${pinned.name} (pinned list)`, dot: colorOf(pinned) },
  ].filter(Boolean);
  const cur = l?.project ? PROJECTS_ID : isNextTab(l?.id) ? NEXT_ID : l?.id;
  const tab = (key, name, label, ic, on, click, badge, dot) => h('button', { type: 'button', class: `tab${on ? ' on' : ''}`, 'data-tab': key,
    'aria-label': label, onclick: click }, h('span', { class: 'tab-i' }, dot != null ? h('span', { class: 'tab-dot', 'data-c': dot }) : icon(ic), badge > 0 && h('b', { class: 'tab-n', text: badge > 99 ? '99+' : String(badge) })),
  h('span', { class: 'tab-t', text: name }));
  fill(box, tabs.map((t) => {
    const b = tab(t.key, t.name, t.label, t.icon, t.id === cur, () => { if (t.id !== currentList()?.id) switchList(t.id); }, t.n, t.dot);
    if (t.id === cur) b.setAttribute('aria-current', 'page');
    return b;
  }), (() => {
    const b = tab('lists', 'Lists', 'Lists', 'lists', !!l && !tabs.some((t) => t.id === cur), () => { if (currentList()?.id !== LISTS_ID) switchList(LISTS_ID); });
    if (l?.id === LISTS_ID) b.setAttribute('aria-current', 'page');
    return b;
  })());
}

function switchList(id, dir = 0) {
  if (id === S.tasksId && !simple()) id = NEXT_ID;  // the private Tasks list is never a screen of its own: single tasks show in Next
  S.current = id;
  S.chip = null;
  resetPend();
  S.remindOpen = false;
  tx(['kv'], 'readwrite', (s) => { s.kv.put(id, 'current'); }).catch(() => {});
  const box = $('#items');
  box.replaceChildren(); // no FLIP across lists
  S.bottomFor = null;
  render();
  if (!PREFS.bottomList) $('#scroll').scrollTop = 0;
  if (!REDUCED) {
    const anim = box.animate([{ opacity: 0, transform: dir ? `translateX(${dir * 40}px)` : 'translateY(8px)' }, { opacity: 1, transform: 'none' }], { duration: 220, easing: 'ease-out' });
    // Chromium can keep a stale hit-test for #items after this animation (taps land on
    // #scroll). Any style change on the element refreshes it.
    anim.addEventListener('finish', () => { box.style.transform = 'none'; requestAnimationFrame(() => box.style.removeProperty('transform')); });
  }
}

function newListForm(close) {
  let kind = 'shopping';
  const nameIn = h('input', { name: 'name', placeholder: 'List name', autocomplete: 'off', required: true });
  const seg = h('div', { class: 'seg', role: 'group', 'aria-label': 'Kind' },
    ['shopping', 'tasks'].map((k) => h('button', { type: 'button', 'data-kind': k, 'aria-pressed': String(k === kind),
      text: k === 'shopping' ? 'Shopping' : 'Tasks', onclick: (e) => {
        kind = k;
        for (const x of seg.children) x.setAttribute('aria-pressed', String(x === e.currentTarget));
      } })));
  const create = h('form', { id: 'new-list' }, h('label', { class: 'field' }, 'New list', nameIn), seg,
    h('button', { type: 'submit', class: 'btn primary big' }, icon('plus'), 'Create list'));
  create.addEventListener('submit', async (e) => {
    e.preventDefault();
    const name = nameIn.value.trim();
    if (!name) return;
    const id = uuid();
    const now = Date.now();
    const base = { id, name, kind, position: now, deleted: false, members: S.user ? [S.user.id] : [], rev: null };
    close();
    await commit([{ entity: 'list', id, fields: { name, kind, position: now }, base }], { render: false });
    switchList(id);
  });
  return create;
}

/** The one menu: lists, stores, account. */
function openMenu() { openSheet('#dlg-lists', fillMenu); }

/**
 * One row of the menu, the sidebar and the Lists screen. `kind`: 'fixed' (Inbox, Today, Focus, Next, Projects: can be
 * reordered, no pin), 'kept' (a list the user keeps or shares: reorder handle, pin-to-bottom-bar toggle) or 'view'
 * (Reference: neither).
 */
function menuListRow(l, cur, kind, fixedGrip = false) {
  const n = l.id === SOMEDAY_ID ? itemsOf(l.id).length : itemsOf(l.id).filter((i) => !i.done && stateOf(i) !== 'later').length;
  const on = cur?.id === l.id || (l.id === PROJECTS_ID && !!cur?.project) || (l.id === NEXT_ID && isNextTab(cur?.id));
  const barred = PREFS.tabList === l.id;
  return h('li', { class: 'menu-li', 'data-c': colorOf(l), 'data-list': l.id, 'aria-current': String(on) },
    kind === 'kept' && h('span', { class: 'grip', 'data-grip': l.id, 'aria-label': `Reorder ${l.name}`,
      onpointerdown: (e) => startListDrag(e, l) }, icon('grip')),
    fixedGrip && h('span', { class: 'grip', 'data-fgrip': l.id, 'aria-label': `Reorder ${l.name}`,
      onpointerdown: (e) => startFixedDrag(e, l) }, icon('grip')),
    h('button', { type: 'button', class: 'menu-btn', 'data-list': l.id,
      onclick: () => { $('#dlg-lists').close(); if (l.id !== cur?.id) switchList(l.id, cur?.project && l.id === PROJECTS_ID ? -1 : 0); } },
    h('span', { class: 'ldot' }),
    h('span', { class: 'name', text: l.name }),
    isShared(l) && h('span', { class: 'tag' }, icon('users'), 'Shared'),
    h('span', { class: 'n', text: String(n) })),
    kind !== 'kept' && h('span', { class: 'pin-ph', 'aria-hidden': 'true' }),
    kind === 'kept' && h('button', { type: 'button', class: 'pinbtn', 'aria-pressed': String(barred), 'data-pin': l.id,
      title: barred ? 'Pinned to the bottom bar' : 'Pin to the bottom bar',
      'aria-label': barred ? `Unpin ${l.name} from the bottom bar` : `Pin ${l.name} to the bottom bar`, onclick: () => setTabList(l, !barred) }, icon('pin')),
    l.id !== S.tasksId && h('button', { type: 'button', class: 'more-btn', 'data-more': l.id, 'aria-label': `Manage ${l.name}`,
      onclick: () => l.id === TODAY_ID ? openManageToday() : l.virtual ? openManageFixed(l) : openManage(l.id) }, '⋯'));
}

/** Pin a list into the phone bottom bar (one at a time), or take it out. */
function setTabList(l, on) {
  setPref('tabList', on ? l.id : '');
  if (on) toast(`${clip(l.name)} is in the bottom bar`);
  for (const ul of document.querySelectorAll('ul[data-lists]')) fillMenuLists(ul);
}

/**
 * Fill a <ul> of rows. The menu and the sidebar: the fixed screens, then "Lists" with Reference and the kept lists.
 * The Lists screen (`ul.dataset.screen`): Focus (it has no tab), then the same "Lists" part.
 */
function fillMenuLists(ul) {
  ul.dataset.lists = '1';
  const screen = ul.dataset.screen === '1';
  const cur = currentList();
  const fixed = screen ? (showFocus() ? [FOCUS] : []) : fixedLists();
  const kept = keptLists();
  const ref = showReference() && (referenceItems().length || S.current === REFERENCE_ID) ? REFERENCE : null;
  const newRow = h('li', null, h('button', { type: 'button', class: 'menu-btn', 'data-act': 'new-list', onclick: (e) => {
    const li = e.currentTarget.parentElement;
    li.replaceChildren(h('div', { class: 'pad' }, newListForm(() => $('#dlg-lists').close())));
    li.querySelector('input').focus();
  } }, icon('plus'), h('span', { class: 'name', text: 'New list' })));
  fill(ul, fixed.map((l) => menuListRow(l, cur, 'fixed', !screen && !simple() && fixed.length > 1)), fixed.length > 0 && h('li', { class: 'menu-div', role: 'separator' }),
    h('li', { class: 'plabel', text: 'Lists' }),
    ref && menuListRow(ref, cur, 'view'),
    kept.map((l) => menuListRow(l, cur, 'kept')),
    newRow);
}

/** Wide-screen sidebar: the menu's Lists section, kept in step by render(). Hidden by CSS on phones. */
function renderSide() {
  const sw = $('#side-areas');
  if (sw) areaSwitch(sw);
  // Leave a list of lists alone while its new-list form is open or a row is being dragged.
  const busy = (ul) => !ul || ul.querySelector('input') || ul.querySelector('.dragging');
  const ul = $('#side-lists');
  if (!busy(ul)) fillMenuLists(ul);
  // The open menu too, so a list that a sync brings in shows up; only when its rows differ, to keep focus and taps.
  const menu = $('#dlg-lists').open && $('#menu-lists');
  if (!menu || busy(menu)) return;
  const now = h('ul');
  fillMenuLists(now);
  if (now.innerHTML !== menu.innerHTML) menu.replaceChildren(...now.childNodes);
}

/** The All / area switch (sidebar top, and the menu sheet on phones). Hidden when the user has no areas. */
function areaSwitch(el) {
  const as = areaList();
  el.hidden = !as.length || simple();
  const cur = scopeArea();
  fill(el, [['', 'All'], ...as.map((a) => [a.key, a.name])].map(([k, n]) => h('button', { type: 'button', class: 'asw-b', 'data-scope': k,
    'aria-pressed': String(cur === k), title: k ? `Show only ${n}` : 'Show all areas', text: n, onclick: () => setScope(k) })));
  return el;
}
function setScope(k) {
  if (k === scopeArea()) return;
  const p = currentList()?.project;
  setPref('area', k);
  if (p && k && areaOf(p) !== k) switchList(PROJECTS_ID, -1);  // the open project is not in this area
  const m = $('#menu-areas');
  if (m) { areaSwitch(m); fillMenuLists($('#menu-lists')); }
}

/** Search, Weekly review, Calendar, Stores, Account, Trash, Settings: shared by the menu sheet and the Lists screen. */
function menuExtras() {
  return [
    h('ul', { class: 'menu' }, h('li', null, h('button', { type: 'button', class: 'menu-btn', 'data-act': 'search',
      onclick: () => { $('#dlg-lists').close(); openSearch(); } }, icon('search'), h('span', { class: 'name', text: 'Search' }))),
      S.review?.review_enabled !== false && !simple() && h('li', null, h('button', { type: 'button', class: 'menu-btn', 'data-act': 'review',
        onclick: () => { closeMenus(); review.open(); } }, icon('check'), h('span', { class: 'name', text: 'Weekly review' }), h('kbd', { class: 'menu-key', text: 'R' }))),
      h('li', null, h('a', { class: 'menu-btn', 'data-act': 'calendar', href: 'calendar/' }, icon('calendar'), h('span', { class: 'name', text: 'Calendar' })))),
    h('h3', { class: 'sec', text: 'Stores' }),
    h('ul', { class: 'menu' }, h('li', { class: 'stat' },
      h('span', { class: 'store-names', text: S.storeSet.join(' · ') || 'None' }),
      h('button', { type: 'button', class: 'link-btn', 'data-act': 'edit-stores', text: 'Edit', onclick: openStoresEdit }))),
    h('h3', { class: 'sec', text: 'Account' }),
    h('div', { class: 'me' }, h('span', { class: 'avatar', text: initials(S.user) }),
      h('div', null, h('b', { text: S.user?.display_name || S.user?.username || '' }),
        h('small', { id: 'acct-status', text: syncLabel() }))),
    h('ul', { class: 'menu' },
      h('li', { class: 'stat' }, h('span', { id: 'notif-status', text: 'Notifications: …' }),
        h('button', { type: 'button', class: 'link-btn', id: 'notif-btn', hidden: true })),
      h('li', null, h('button', { type: 'button', class: 'menu-btn', 'data-act': 'trash', onclick: openTrash },
        icon('trash'), h('span', { class: 'name', text: 'Trash' }))),
      h('li', null, h('button', { type: 'button', class: 'menu-btn', 'data-act': 'settings', onclick: () => openSettings() },
        icon('edit'), h('span', { class: 'name', text: 'Settings & account' })))),
    h('div', { class: 'row-btns' },
      h('button', { type: 'button', class: 'btn primary', id: 'sync-now', onclick: () => runSync() }, icon('sync'), 'Sync now'),
      h('button', { type: 'button', class: 'btn danger', onclick: logout, text: 'Log out' })),
  ];
}

/** The Lists screen: the lists you keep or share, then everything the menu holds. */
function buildListsScreen(frag) {
  const ul = h('ul', { class: 'menu', 'data-screen': '1' });
  fillMenuLists(ul);
  frag.append(h('div', { class: 'tidy lists-screen', 'data-k': 'lists-screen' },
    areaSwitch(h('div', { class: 'area-sw', id: 'lists-areas', role: 'group', 'aria-label': 'Area' })),
    h('p', { class: 'hint-txt', text: simple() ? 'Your lists: shopping, packing and so on. Your own tasks are in Tasks, your projects in Projects.' : 'Lists you keep or share: shopping, packing, reference. Your tasks are in Next, your projects in Projects.' }),
    ul, ...menuExtras()));
}

function fillMenu(b) {
  const lists = h('ul', { class: 'menu', id: 'menu-lists' });
  fillMenuLists(lists);
  fill(b, h('div', { class: 'tidy' },
    areaSwitch(h('div', { class: 'area-sw', id: 'menu-areas', role: 'group', 'aria-label': 'Area' })),
    lists, ...menuExtras()));
  renderStatus();
  paintNotif();
}

/** Fill the "Notifications: on/off" line of the account menu. */
async function paintNotif() {
  const st = await pushState();
  const label = $('#dlg-lists[open] #notif-status') || $('#notif-status'), btn = $('#dlg-lists[open] #notif-btn') || $('#notif-btn');
  if (!label) return;
  label.textContent = { on: 'Notifications: on', off: 'Notifications: off', unsupported: 'Notifications: not supported here',
    denied: 'Notifications: blocked in browser settings' }[st];
  label.dataset.state = st;
  btn.hidden = st !== 'off';
  btn.textContent = 'Enable';
  btn.onclick = async () => {
    if (btn.disabled) return;
    btn.disabled = true;
    btn.textContent = 'Enabling…';
    try { await enablePush(); } catch (e) { toast(e.message === 'offline' ? "You're offline. Try again when you're back online." : e.message); }
    btn.disabled = false;
    btn.textContent = 'Enable';
    paintNotif();
  };
}

/** On/off style segmented control for one per-device pref; `again` redraws the sheet. */
const prefSeg = (key, label, opts, again) => h('div', { class: 'set' }, h('h3', { text: label }),
  h('div', { class: 'seg', role: 'group', 'aria-label': label, 'data-pref': key },
    opts.map(([v, t]) => h('button', { type: 'button', 'data-v': String(v), 'aria-pressed': String(PREFS[key] === v), text: t,
      onclick: (e) => {
        setPref(key, v);
        for (const b of e.currentTarget.parentElement.children) b.setAttribute('aria-pressed', String(b.dataset.v === String(v)));
        again?.();
      } }))));

/**
 * Focus and Today are optional screens: per-user server settings, off until the user turns them on. Saved on the
 * server (PATCH /api/me), kept in kv 'screens' for the next start, and read by the other devices with their next sync.
 */
/** Simple style shows the private Tasks list as a screen: make sure it exists. */
function needTasksList() {
  if (simple() && !S.tasksId && S.token && navigator.onLine) clarify.ensureTasks().then((id) => { if (id) render(); });
}
async function setScreen(key, on) {
  try {
    const me = await api('api/me', { method: 'PATCH', body: { [key]: on } });
    S.focusOn = me.focus_on === true;
    S.todayOn = me.today_on === true;
    S.style = me.style === 'simple' ? 'simple' : 'gtd';
    S.user = { ...S.user, focus_on: S.focusOn, today_on: S.todayOn, style: S.style };
    await kvSet('screens', { focus_on: S.focusOn, today_on: S.todayOn, style: S.style });
    needTasksList();
    render();
    return true;
  } catch (err) {
    toast(err.message === 'offline' ? "You're offline. Try again when you're back online." : err.message);
    return false;
  }
}
const screenSeg = (key, label, help, again, opts = [[true, 'On'], [false, 'Off']]) => {
  const cur = () => (key === 'focus_on' ? S.focusOn : key === 'today_on' ? S.todayOn : S.style);
  return h('div', { class: 'set' }, h('div', { class: 'set-l' }, h('h3', { text: label }), help && h('p', { class: 'hint-txt', text: help })),
    h('div', { class: 'seg', role: 'group', 'aria-label': label, 'data-screen-set': key },
      opts.map(([v, t]) => h('button', { type: 'button', 'data-v': String(v), 'aria-pressed': String(cur() === v), text: t,
        onclick: async (e) => {
          const seg = e.currentTarget.parentElement;
          if (!(await setScreen(key, v))) return;
          for (const b of seg.children) b.setAttribute('aria-pressed', String(b.dataset.v === String(v)));
          again?.();
        } }))));
};

/** Choices for the Snooze button on reminder notifications, in minutes. The service worker reads the pick from kv 'snooze_min'. */
const SNOOZE_CHOICES = [[15, '15 min'], [30, '30 min'], [60, '1 h'], [180, '3 h']];
const snoozeSeg = () => h('div', { class: 'set' }, h('h3', { text: 'Snooze button on reminders' }),
  h('div', { class: 'seg', role: 'group', 'aria-label': 'Snooze button on reminders', 'data-pref': 'snoozeMin' },
    SNOOZE_CHOICES.map(([m, t]) => h('button', { type: 'button', 'data-v': String(m), 'aria-pressed': String(S.snoozeMin === m), text: t,
      onclick: async (e) => {
        S.snoozeMin = m;
        for (const b of e.currentTarget.parentElement.children) b.setAttribute('aria-pressed', String(b.dataset.v === String(m)));
        try { await kvSet('snooze_min', m); } catch { /* the service worker then falls back to 1 h */ }
      } }))));

/** Summary texts for the main Settings list. */
const settingsSummary = {
  lists: () => simple() ? 'Simple' : [S.todayOn && 'Today', S.focusOn && 'Focus', PREFS.next && 'Next', PREFS.projects && 'Projects'].filter(Boolean).join(' · ') || 'Plain',
  items: () => [PREFS.undoTick && 'Undo', PREFS.swipe === 'tick' ? 'Swipe ticks and deletes' : 'Swipe ticks, quick menu'].filter(Boolean).join(' · '),
  onehand: () => [PREFS.tickRight && 'Circle right', PREFS.bottomList && 'Tasks low'].filter(Boolean).join(' · ') || 'Off',
  reminders: () => S.user?.email || 'No email',
  focus: () => (S.focusLimit > 0 ? `Up to ${S.focusLimit}` : 'No limit'),
  areas: () => areaList().map((a) => a.name).join(' · ') || 'None',
  contexts: () => contextList().map((c) => c.name).join(' · ') || 'None',
  review: () => review.summary(),
};

/** Per-device settings: a main list with one subpage per group. The Settings sheet is the top layer over the menu. */
function openSettings(start) {
  const d = $('#dlg-sub');
  const body = () => d.querySelector('.sheet-body');
  const onOff = [[true, 'On'], [false, 'Off']];
  const seg = (key, label, opts) => prefSeg(key, label, opts);
  const PAGES = {
    lists: { title: 'Lists', icon: 'menu', body: () => h('div', null,
      h('div', { class: 'tgroup' },
        screenSeg('style', 'Style', 'Simple: lists and tasks only, no GTD screens', () => go('lists'), [['gtd', 'GTD'], ['simple', 'Simple']]),
        !simple() && screenSeg('today_on', 'Today', 'A Today screen with focus picks and what is due'),
        !simple() && screenSeg('focus_on', 'Focus', S.focusLimit > 0 ? `Pick up to ${S.focusLimit} tasks to focus on` : 'Pick tasks to focus on'),
        !simple() && seg('next', 'Show Next', onOff),
        seg('projects', 'Show Projects', onOff),
        !simple() && seg('reference', 'Show Reference', onOff)),
      h('p', { class: 'hint-txt', text: 'Style, Today and Focus are saved with your account; the other screens on this device only.' }),
      !simple() && h('button', { type: 'button', class: 'btn', 'data-act': 'lists-wizard', text: 'Sort lists into projects and areas',
        onclick: () => { closeMenus(); clarify.openWizard(); } }),
      !simple() && h('p', { class: 'hint-txt', text: 'The one-time pass over your lists: make each a project, give its items an area, turn a Someday list into Someday tasks, or keep it as a shared list.' })) },
    items: { title: 'Items', icon: 'check', body: () => h('div', { class: 'tgroup' },
      seg('undoTick', 'Undo after ticking', onOff),
      seg('swipe', 'Swipe on items', [['menu', 'Done and quick menu'], ['tick', 'Done and delete']]),
      h('p', { class: 'hint-txt', text: 'Swipe a task right to tick it off. Swipe left for a quick menu (Someday, Waiting for, Move to project, Date) or, in the other mode, to delete it.' })) },
    onehand: { title: 'One hand', icon: 'phone', body: () => h('div', { class: 'tgroup' },
      seg('tickRight', 'Circle on the right', onOff),
      seg('bottomList', 'Tasks at the bottom', onOff),
      h('p', { class: 'hint-txt', text: 'The circle moves to the right edge, and the list sits just above the add box. Saved on this device only.' })) },
    focus: { title: 'Focus', icon: 'sun', body: () => focusForm() },
    areas: { title: 'Areas', icon: 'menu', body: () => areasForm(() => { const el = body().querySelector('[data-sum="areas"]'); if (el) el.textContent = settingsSummary.areas(); }) },
    contexts: { title: 'Contexts', icon: 'pin', body: () => contextsForm(() => { const el = body().querySelector('[data-sum="contexts"]'); if (el) el.textContent = settingsSummary.contexts(); }) },
    review: { title: 'Weekly review', icon: 'check', body: () => review.settingsForm() },
    reminders: { title: 'Reminders', icon: 'bell', body: () => h('div', null,
      h('div', { class: 'tgroup' }, snoozeSeg(),
        h('p', { class: 'hint-txt', text: 'The second button on a reminder notification. Saved on this device only.' })),
      h('h3', { class: 'sec', text: 'Email for reminders' }), emailForm()) },
    devices: { title: 'Devices', icon: 'phone', body: () => devicesPage({ h, fill, api, toast }) },
    app: { title: 'App', icon: 'sync', body: () => h('div', null,
      h('ul', { class: 'menu' }, h('li', null, h('button', { type: 'button', class: 'menu-btn', 'data-act': 'reload-app', onclick: updateApp },
        icon('sync'), h('span', { class: 'name', text: 'Update app' }), h('span', { class: 'count', id: 'app-version' })))),
      h('p', { class: 'hint-txt', text: 'Fetches the newest version. Your data stays.' })) },
  };
  const mainPage = () => h('div', { class: 'tidy' },
    h('button', { type: 'button', class: 'link-btn back', 'data-act': 'settings-menu', onclick: closeSub }, icon('left'), 'Menu'),
    h('h2', { text: 'Settings' }),
    h('div', { class: 'me' }, h('span', { class: 'avatar', text: initials(S.user) }),
      h('div', null, h('b', { text: S.user?.display_name || S.user?.username || '' }), h('small', { text: S.user?.username || '' }))),
    h('ul', { class: 'menu set-list' }, Object.entries(PAGES).filter(([key]) => (key !== 'focus' || S.focusOn) && !(simple() && ['focus', 'areas', 'contexts', 'review'].includes(key))).map(([key, pg]) =>
      h('li', null, h('button', { type: 'button', class: 'menu-btn', 'data-page': key, onclick: () => go(key) },
        icon(pg.icon), h('span', { class: 'name', text: pg.title }),
        h('span', { class: 'sum', 'data-sum': key, text: settingsSummary[key]?.() ?? '' }), icon('right', 'go'))))),
    h('ul', { class: 'menu set-acts' },
      h('li', null, h('a', { class: 'menu-btn', href: 'calendar/' }, icon('calendar'), h('span', { class: 'name', text: 'Open Calendar' }))),
      S.user?.has_chat && h('li', null, h('a', { class: 'menu-btn', href: 'chat/' }, icon('chat'), h('span', { class: 'name', text: 'Open Chat' }))),
      S.user?.is_admin && h('li', null, h('a', { class: 'menu-btn', 'data-act': 'admin', href: '/admin/' }, icon('users'), h('span', { class: 'name', text: 'Open Admin' }))),
      h('li', null, h('button', { type: 'button', class: 'menu-btn danger', 'data-act': 'settings-logout', onclick: logout }, icon('logout'), h('span', { class: 'name', text: 'Log out' })))));
  const subPage = (key) => h('div', { class: 'tidy' },
    h('button', { type: 'button', class: 'link-btn back', 'data-act': 'settings-back', onclick: () => back() }, icon('left'), 'Settings'),
    h('h2', { text: PAGES[key].title }),
    PAGES[key].body());
  const showMain = () => {
    d._sub = null; d._extra = 0;
    fill(body(), mainPage());
    window.caches?.keys().then((ks) => { const k = ks.find((n) => n.startsWith('todo-app-v')); const el = body().querySelector('[data-sum="app"]'); if (k && el) el.textContent = k.slice(10); }).catch(() => {});
    body().scrollTop = 0;
  };
  // One extra history entry per subpage, so the phone back gesture returns to the list instead of closing the sheet.
  function go(key) {
    fill(body(), subPage(key));
    body().scrollTop = 0;
    if (key === 'app') showAppVersion();
    if (d._extra) return;
    try { history.pushState({ layer: 1 }, '', location.href); d._extra = 1; } catch { /* no history entry */ }
    d._sub = showMain;
  }
  function back() { if (d._extra) history.back(); else showMain(); }
  if (!d._cancelSet) {
    d._cancelSet = true;
    d.addEventListener('cancel', (e) => { if (d._sub) { e.preventDefault(); d._back(); } });
  }
  d._back = back;
  d._sub = null; d._extra = d._extra || 0;
  openSub(() => {});
  showMain();
  if (PAGES[start]) go(start);
}

/** A key for a new area: its name in lower case ASCII, unique among `taken`. Kept when the area is renamed. */
function areaKey(name, taken) {
  const base = name.toLowerCase().normalize('NFKD').replace(/[\u0300-\u036f]/g, '').replace(/[^a-z0-9]+/g, '-').replace(/^-+|-+$/g, '').slice(0, 30) || 'area';
  let k = base;
  for (let n = 2; taken.some((t) => t.toLowerCase() === k); n++) k = `${base}-${n}`;
  return k;
}

/**
 * Add a place from the editor and return its key at once; the account is updated in the background.
 * The server list is read first, so places added on another device stay.
 */
function addContext(raw) {
  const name = raw.replace(/\s+/g, ' ').trim();
  const same = (c) => c.name.toLowerCase() === name.toLowerCase();
  const old = contextList().find(same);
  if (old) return old.key;
  const c = { key: areaKey(name, contextList().map((x) => x.key)), name };
  S.contexts = [...contextList(), c];
  (async () => {
    try {
      const now = (await api('api/me')).contexts || [];
      const me = now.some((x) => x.key === c.key || same(x)) ? { contexts: now }
        : await api('api/me', { method: 'PATCH', body: { contexts: [...now, c] } });
      S.contexts = me.contexts;
      await kvSet('contexts', me.contexts);
    } catch (err) {
      S.contexts = contextList().filter((x) => x.key !== c.key);
      toast(err.message === 'offline' ? `You're offline: the place ${name} was not added.` : err.message);
    }
    render();
  })();
  return c.key;
}

/**
 * Settings page for a user list of {key, name} (a server setting): rename, remove, add. Every change is saved at once.
 * Used for the areas and, with reordering, for the contexts (places).
 */
function keyedForm(cfg, onSaved) {
  const { noun, field, list, intro, tail, none, reorder } = cfg;
  const rows = list().map((a) => ({ ...a }));
  const ul = h('ul', { class: 'menu areas-ed' });
  const msg = h('p', { class: 'hint-txt', 'data-msg': field, role: 'status', text: intro });
  const addIn = h('input', { name: `${noun}-new`, autocomplete: 'off', maxlength: 40, placeholder: `New ${noun}`, 'aria-label': `New ${noun}` });
  const move = (n, d) => { const [x] = rows.splice(n, 1); rows.splice(n + d, 0, x); paint(); save(); };
  const paint = () => fill(ul, rows.map((a, n) => h('li', { class: 'area-row', 'data-key': a.key },
    h('input', { name: `${noun}-name`, autocomplete: 'off', maxlength: 40, value: a.name, 'aria-label': `Name of the ${noun} ${a.name}`, oninput: (e) => { a.name = e.target.value; }, onchange: () => save() }),
    reorder && h('button', { type: 'button', class: 'link-btn', 'data-act': `${noun}-up`, 'aria-label': `Move ${a.name} up`, text: '↑', disabled: n === 0, onclick: () => move(n, -1) }),
    reorder && h('button', { type: 'button', class: 'link-btn', 'data-act': `${noun}-down`, 'aria-label': `Move ${a.name} down`, text: '↓', disabled: n === rows.length - 1, onclick: () => move(n, 1) }),
    h('button', { type: 'button', class: 'link-btn', 'data-act': `${noun}-remove`, 'aria-label': `Remove ${a.name}`, text: 'Remove',
      onclick: () => { rows.splice(n, 1); paint(); save(); } }))),
  h('li', { class: 'area-row' }, addIn, h('button', { type: 'button', class: 'link-btn', 'data-act': `${noun}-add`, text: 'Add', onclick: add })));
  function add() {
    const name = addIn.value.replace(/\s+/g, ' ').trim();
    if (!name) { addIn.focus(); return; }
    rows.push({ key: areaKey(name, rows.map((r) => r.key)), name });
    addIn.value = '';
    paint();
    ul.querySelector(`[name=${noun}-new]`).focus();
    save();
  }
  addIn.addEventListener('keydown', (e) => { if (e.key === 'Enter') { e.preventDefault(); add(); } });
  const form = h('form', { class: 'email-form', 'data-form': field, onsubmit: (e) => e.preventDefault() }, ul, msg,
    h('p', { class: 'hint-txt', text: tail }));
  let last = Promise.resolve();  // one request at a time, so the newest list is stored last
  const save = () => {
    const out = rows.map((a) => ({ key: a.key, name: a.name.replace(/\s+/g, ' ').trim() }));
    if (out.some((a) => !a.name)) { msg.textContent = `Every ${noun} needs a name.`; return; }
    if (new Set(out.map((a) => a.name.toLowerCase())).size < out.length) { msg.textContent = `Two ${noun}s have the same name.`; return; }
    last = last.then(() => store(out));
  };
  const store = async (out) => {
    try {
      const me = await api('api/me', { method: 'PATCH', body: { [field]: out } });
      S[field] = me[field];
      await kvSet(field, me[field]);
      render();
      onSaved?.();
      msg.textContent = me[field].length ? `Saved: ${me[field].map((a) => a.name).join(', ')}.` : `Saved. ${none}`;
    } catch (err) { msg.textContent = err.message === 'offline' ? "You're offline. Try again when you're back online." : err.message; }
  };
  paint();
  return form;
}

const areasForm = (onSaved) => keyedForm({ noun: 'area', field: 'areas', list: areaList,
  intro: 'Areas split your tasks and projects, for example Work and Personal. The switch at the top of the lists shows one area at a time; the Inbox and shared lists always show everything.',
  tail: 'Removing an area leaves its tasks and projects as they are: they show under All only. Saved for your account, on all devices.',
  none: 'No areas: the switch is hidden.' }, onSaved);
const contextsForm = (onSaved) => keyedForm({ noun: 'context', field: 'contexts', list: contextList, reorder: true,
  intro: 'Contexts are places where you can do a task, for example Office or Home. On Next, a row of chips shows one place at a time, plus the tasks that fit anywhere. Set a context on a task in the editor, in Clarify or in its menu.',
  tail: 'Removing a context leaves its tasks as they are: they show under All only. Saved for your account, on all devices.',
  none: 'No contexts: the chips are hidden.' }, onSaved);

/** Settings form for the Focus limit (a personal setting kept on the server; 0 = no limit). */
function focusForm() {
  const input = h('input', { type: 'number', name: 'focus-limit', min: 0, max: 100, inputmode: 'numeric', value: String(S.focusLimit), 'aria-label': 'Focus limit' });
  const msg = h('p', { class: 'hint-txt', 'data-msg': 'focus', role: 'status', text: 'The most tasks you can keep in Focus at once, over all lists. 0 means no limit.' });
  const form = h('form', { class: 'email-form', 'data-form': 'focus-limit' }, h('label', { class: 'field' }, 'Focus limit', input),
    h('button', { type: 'submit', class: 'btn primary', text: 'Save' }), msg);
  form.addEventListener('submit', async (e) => {
    e.preventDefault();
    const n = Math.floor(Number(input.value));
    if (!(n >= 0 && n <= 100)) { msg.textContent = 'Enter a number from 0 to 100.'; return; }
    try {
      const me = await api('api/me', { method: 'PATCH', body: { focus_limit: n } });
      S.focusLimit = me.focus_limit;
      await kvSet('focus_limit', me.focus_limit);
      msg.textContent = n ? `Saved. Focus holds up to ${n} tasks.` : 'Saved. No limit.';
    } catch (err) { msg.textContent = err.message === 'offline' ? "You're offline. Try again when you're back online." : err.message; }
  });
  return form;
}

/** Settings form for the address that "Also by email" reminders go to. Saved on the server. */
function emailForm() {
  const input = h('input', { type: 'email', name: 'email', autocomplete: 'email', placeholder: 'name@example.com', value: S.user?.email || '' });
  const pw = h('input', { type: 'password', name: 'password', autocomplete: 'current-password', placeholder: 'Needed to change the address' });
  const msg = h('p', { class: 'hint-txt', 'data-msg': 'email', role: 'status' });
  const say = (t) => { msg.textContent = t; };
  const form = h('form', { class: 'email-form' }, h('label', { class: 'field' }, 'Email address', input),
    h('label', { class: 'field' }, 'Current password', pw),
    h('button', { type: 'submit', class: 'btn primary' }, 'Save'), msg);
  say(S.user?.email_enabled === false ? 'The server cannot send email yet, so reminders arrive as notifications only.'
    : 'Reminders you mark "Also by email" are sent here. Leave empty for none.');
  form.addEventListener('submit', async (e) => {
    e.preventDefault();
    const next = input.value.trim() || null;
    if (next !== (S.user?.email || null) && !pw.value) { say('Enter your current password to change the address.'); return; }
    try {
      const me = await api('api/me', { method: 'PATCH', body: { email: next, password: pw.value || undefined } });
      pw.value = '';
      S.user = { ...S.user, ...me };
      await tx(['kv'], 'readwrite', (st) => { st.kv.put(S.user, 'user'); }, true);
      input.value = me.email || '';
      say(me.email ? 'Saved.' : 'Email removed.');
    } catch (err) { say(err.message === 'offline' ? "You're offline. Try again when you're back online." : err.message); }
  });
  return form;
}

/** Refresh the signed-in user (email address, whether the server can send mail). */
async function refreshMe() {
  if (!S.token || !navigator.onLine) return;
  try {
    S.user = { ...S.user, ...(await api('api/me')) };
    const fresh = Array.isArray(S.user.areas) && JSON.stringify(S.user.areas) !== JSON.stringify(S.areas);
    if (fresh) S.areas = S.user.areas;
    const freshC = Array.isArray(S.user.contexts) && JSON.stringify(S.user.contexts) !== JSON.stringify(S.contexts);
    if (freshC) S.contexts = S.user.contexts;
    const scr = { focus_on: S.user.focus_on === true, today_on: S.user.today_on === true };
    scr.style = S.user.style === 'simple' ? 'simple' : 'gtd';
    const screens = scr.focus_on !== S.focusOn || scr.today_on !== S.todayOn || scr.style !== S.style;
    if (screens) { S.focusOn = scr.focus_on; S.todayOn = scr.today_on; S.style = scr.style; }
    await tx(['kv'], 'readwrite', (st) => { st.kv.put(S.user, 'user'); if (fresh) st.kv.put(S.areas, 'areas'); if (freshC) st.kv.put(S.contexts, 'contexts'); if (screens) st.kv.put(scr, 'screens'); }, true);
    if (fresh || freshC || screens) render();
  } catch { /* offline or logged out: keep what we have */ }
}

/** Show the app version next to Update app: from the cache name at once, then from the active service worker. */
async function showAppVersion() {
  const set = (v) => { const el = $('#app-version'); if (el && v) el.textContent = v; };
  try {
    const k = (await caches.keys()).find((n) => n.startsWith('todo-app-v'));
    if (k) set(k.slice('todo-app-v'.length));
  } catch { /* no caches API */ }
  navigator.serviceWorker?.controller?.postMessage({ type: 'get-version' });
}

let updating = false;
let armTimer = null;
newVersion.busy = () => updating;
const sayUpdate = (t) => { const el = $('#app-version'); if (el) el.textContent = t; };

/** Check for a new service worker, show download progress, reload once it has taken over. */
async function updateApp() {
  if (updating) return;
  const sw = navigator.serviceWorker;
  const reg = await sw?.getRegistration().catch(() => null);
  if (!reg) return reloadApp();
  updating = true;
  let reloaded = false;
  // No progress for 20 s: the worker is stuck, so fall back to the hard reset.
  const arm = () => { clearTimeout(armTimer); armTimer = setTimeout(reloadApp, 20000); };
  const finish = (text) => {
    clearTimeout(armTimer);
    updating = false;
    sayUpdate(text);
    setTimeout(showAppVersion, 1500);
  };
  sw.addEventListener('controllerchange', () => {
    if (reloaded) return;
    reloaded = true;
    clearTimeout(armTimer);
    sayUpdate('Restarting…');
    location.reload();
  }, { once: true });
  sayUpdate('Checking…');
  arm();
  try {
    await reg.update();
  } catch {
    return finish('Update failed');
  }
  if (reloaded) return;
  if (reg.installing || reg.waiting) sayUpdate('Downloading…');
  else finish('Up to date');
}

/** Drop the service worker and its caches, then reload. IndexedDB is not touched. */
async function reloadApp() {
  const work = (async () => {
    for (const r of await navigator.serviceWorker?.getRegistrations() ?? []) await r.unregister();
    for (const k of await caches.keys()) await caches.delete(k);
  })().catch(() => {});
  // Never wait forever: a stuck unregister must not block the reload.
  await Promise.race([work, new Promise((r) => setTimeout(r, 3000))]);
  location.reload();
}

/** Colour picker row shared by the list and Today manage sheets. */
const swatches = (l, pick) => h('div', { class: 'mg-sw' }, Array.from({ length: NCOLORS }, (_, c) => h('button', {
  type: 'button', class: 'swatch', 'data-c': c, 'aria-label': `Colour ${c + 1}`, 'aria-pressed': String(colorOf(l) === c),
  onclick: () => pick(c),
}, icon('check'))));

/** Manage Today (a view, per device): colour and whether it is shown. */
function openManageToday() {
  openSub((b) => fill(b, h('div', { class: 'mg' },
    h('div', { class: 'mg-head' },
      h('button', { type: 'button', class: 'mg-back', onclick: closeSub, 'aria-label': 'Back to menu', text: '‹' }),
      h('h2', { text: 'Today' })),
    swatches(TODAY, (c) => { setPref('todayColor', c); openManageToday(); }),
    screenSeg('today_on', 'Today', null, openManageToday))));
}

/** Manage Focus, Next, Projects or Reference: show or hide the view. (A hidden view comes back in Settings, Lists.) */
function openManageFixed(l) {
  openSub((b) => fill(b, h('div', { class: 'mg' },
    h('div', { class: 'mg-head' },
      h('button', { type: 'button', class: 'mg-back', onclick: closeSub, 'aria-label': 'Back to menu', text: '‹' }),
      h('h2', { text: l.name })),
    l.id === FOCUS_ID ? screenSeg('focus_on', 'Focus', null, () => openManageFixed(l))
      : prefSeg(l.id, `Show ${l.name}`, [[true, 'On'], [false, 'Off']], () => openManageFixed(l)))));
}

/** Manage one list: colour, rename, share, delete. */
function openManage(tid) {
  const cur = S.lists.get(tid);
  if (!cur) return;
  openSub((b) => fill(b, h('div', { class: 'mg' },
    h('div', { class: 'mg-head' },
      h('button', { type: 'button', class: 'mg-back', onclick: closeSub, 'aria-label': 'Back to menu', text: '‹' }),
      h('h2', { text: cur.name })),
    swatches(cur, async (c) => { await commit([{ entity: 'list', id: cur.id, fields: { color: c } }]); openManage(cur.id); }),
    h('div', { class: 'mg-row' },
      h('div', { class: 'mg-lbl' }, h('span', { text: 'Checklist' }), h('small', { text: 'Reusable. Reset unticks all.' })),
      h('div', { class: 'seg', role: 'group', 'aria-label': 'Checklist (reusable)', 'data-pref': 'checklist' },
        [[true, 'On'], [false, 'Off']].map(([v, t]) => h('button', { type: 'button', 'data-v': String(v), 'aria-pressed': String(!!cur.checklist === v), text: t,
          onclick: async () => { await commit([{ entity: 'list', id: cur.id, fields: { checklist: v } }]); openManage(cur.id); } })))),
    h('div', { class: 'mg-acts' },
      h('button', { type: 'button', onclick: () => renameList(cur) }, icon('edit'), h('span', { text: 'Rename' })),
      h('button', { type: 'button', 'data-act': 'share', onclick: () => openShare(cur.id) }, icon('users'), h('span', { text: 'Share' })),
      cur.id !== inbox()?.id && h('button', { type: 'button', class: 'danger', onclick: () => deleteList(cur) }, icon('trash'), h('span', { text: 'Delete' }))))));
}

const MAX_STORES = 30;  // same limit as the server
const cleanStore = (v) => v.replace(/,/g, ' ').replace(/\s+/g, ' ').trim().replace(/^@+/, '').trim().slice(0, 40);  // no commas: they join an item's stores

/** Edit the shared store set as a reorderable list (needs a connection: it lives on the server). */
function openStoresEdit() {
  openSheet('#dlg-edit', (b) => {
    const online = navigator.onLine;
    const names = [...S.storeSet];
    const taken = (n, skip) => names.some((x, i) => i !== skip && x.toLowerCase() === n.toLowerCase());
    const err = h('p', { class: 'msg warn', role: 'alert', hidden: online }, online ? '' : "You're offline. Editing stores needs a connection.");
    const ul = h('ul', { class: 'menu stores-ul', id: 'stores-ul' });
    const addIn = h('input', { class: 'store-add', 'data-store-add': '', autocomplete: 'off', placeholder: 'Add store', enterkeyhint: 'done', 'aria-label': 'Add store' });
    const addRow = h('div', { class: 'store-addrow' }, addIn,
      h('button', { type: 'button', class: 'pinbtn', 'data-act': 'add-store', 'aria-label': 'Add store', onclick: () => add() }, icon('plus')));
    const paint = () => {
      fill(ul, names.map((n, i) => {
        const inp = h('input', { class: 'store-name', 'data-store-name': String(i), value: n, autocomplete: 'off', 'aria-label': `Store ${n}` });
        const settle = () => {
          const v = cleanStore(inp.value);
          if (v && !taken(v, i)) names[i] = v;
          inp.value = names[i];
        };
        inp.addEventListener('blur', settle);
        inp.addEventListener('keydown', (e) => { if (e.key === 'Enter') { e.preventDefault(); inp.blur(); } });
        return h('li', { class: 'menu-li store-li', 'data-store': n },
          h('span', { class: 'grip', 'aria-label': `Reorder ${n}`, onpointerdown: (e) => {
            startRowDrag(e, [...ul.children], i, (to) => {
              if (to !== i) names.splice(to, 0, names.splice(i, 1)[0]);
              paint();
            });
          } }, icon('grip')),
          inp,
          h('button', { type: 'button', class: 'pinbtn store-del', 'data-del': String(i), 'aria-label': `Delete ${n}`,
            onclick: () => { names.splice(i, 1); paint(); } }, '\u00d7'));
      }));
      addRow.hidden = names.length >= MAX_STORES;
    };
    const add = () => {
      const v = cleanStore(addIn.value);
      if (!v || names.length >= MAX_STORES) return;
      if (!taken(v, -1)) { names.push(v); paint(); }
      addIn.value = '';
      addIn.focus();
    };
    addIn.addEventListener('keydown', (e) => { if (e.key === 'Enter') { e.preventDefault(); add(); } });
    paint();
    const form = h('form', { id: 'stores-form' }, h('h2', { text: 'Stores' }),
      h('p', { class: 'sub', text: 'Shown as chips on every shopping list, in this order. Only for you.' }),
      err, ul, addRow,
      h('div', { class: 'row-btns' }, h('button', { type: 'submit', class: 'btn primary', disabled: !online, text: 'Save' })));
    form.addEventListener('submit', async (e) => {
      e.preventDefault();
      document.activeElement?.blur?.();
      if (addIn.value.trim()) add();
      try {
        const stores = await api('api/store-set', { method: 'PUT', body: { stores: names } });
        await setStoreSet(stores);
        $('#dlg-edit').close();
      } catch (x) {
        err.hidden = false;
        err.textContent = x.message === 'offline' ? "You're offline. Editing stores needs a connection." : x.message;
      }
    });
    fill(b, form);
  });
}

async function setStoreSet(stores) {
  await tx(['kv'], 'readwrite', (s) => { s.kv.put(stores, 'storeset'); });
  S.storeSet = stores;
  S.storeCache = null;
  const sn = $('#dlg-lists .store-names');
  if (sn) sn.textContent = stores.join(' · ') || 'None';
  render();
}

async function renameList(l, manage = true) {
  const name = prompt('Rename list', l.name)?.trim();
  if (!name || name === l.name) return;
  await commit([{ entity: 'list', id: l.id, fields: { name } }]);
  if (manage) openManage(l.id);
}

async function deleteList(l) {
  if (l.id === inbox()?.id) return;
  const n = itemsOf(l.id).length;
  if (!confirm(`Delete "${l.name}"${n ? ` and its ${plural(n, 'item', 'items')}` : ''}?${isShared(l) ? ' It is shared, so it goes away for everyone.' : ''}`)) return;
  closeMenus();
  await commit([{ entity: 'list', id: l.id, fields: { deleted: true } }]);
  if (S.current === l.id) switchList(inbox()?.id ?? null);
}

// ---------- online-only API ----------
async function api(path, { method = 'GET', body } = {}) {
  let r;
  try {
    r = await fetch(apiUrl(path), { method, body: body && JSON.stringify(body),
      headers: { authorization: `Bearer ${S.token}`, 'content-type': 'application/json' } });
  } catch {
    throw new Error('offline');
  }
  if (r.status === 401) { authLost(); throw new Error('Please log in again.'); }
  const data = await r.json().catch(() => ({}));
  if (!r.ok) throw new Error(data.detail || `Server error (HTTP ${r.status})`);
  return data;
}
const OFFLINE_MSG = "You're offline. Sharing needs a connection; try again when you're back online.";

async function openShare(listId) {
  const l = S.lists.get(listId);
  if (!l) return;
  const draw = (b, users, msg) => {
    const byId = new Map((users || []).map((u) => [u.id, u]));
    const members = l.members || [];
    const others = (users || []).filter((u) => !members.includes(u.id));
    const sel = h('select', { name: 'username' }, [h('option', { value: '', text: others.length ? 'Choose…' : 'No one to choose' }),
      ...others.map((u) => h('option', { value: u.username, text: u.display_name || u.username }))]);
    // From the public address the list only has people already sharing with you, so a name can be typed too.
    const typed = h('input', { name: 'typed', autocomplete: 'off', autocapitalize: 'none', placeholder: 'or type a username' });
    const form = h('form', null, h('label', { class: 'field' }, 'Add a person', sel), h('label', { class: 'field' }, typed),
      h('button', { type: 'submit', class: 'btn primary big' }, icon('users'), 'Share'));
    form.addEventListener('submit', async (e) => {
      e.preventDefault();
      const who = typed.value.trim() || sel.value;
      if (!who) return;
      try { await updateMembers(l, await api(`api/lists/${l.id}/members`, { method: 'POST', body: { username: who } })); openShare(listId); }
      catch (err) { draw(b, users, err.message === 'offline' ? OFFLINE_MSG : err.message); }
    });
    fill(b, h('h2', { text: `Share "${l.name}"` }),
      msg && h('p', { class: 'msg warn', role: 'alert', text: msg }),
      users && h('ul', { class: 'menu' }, members.map((uid) => {
        const u = byId.get(uid);
        const me = uid === S.user?.id;
        return h('li', null, h('div', { class: 'menu-btn' },
          h('span', { class: 'avatar', text: initials(u) }),
          h('span', { class: 'name', text: `${u?.display_name || u?.username || `User ${uid}`}${me ? ' (you)' : ''}` }),
          !me && h('button', { type: 'button', class: 'link-btn', text: 'Remove', onclick: async () => {
            try { await updateMembers(l, await api(`api/lists/${l.id}/members/${uid}`, { method: 'DELETE' })); openShare(listId); }
            catch (err) { draw(b, users, err.message === 'offline' ? OFFLINE_MSG : err.message); }
          } })));
      })),
      users && [h('h3', { text: 'Invite' }), form]);
  };
  const d = openSheet('#dlg-share', (b) => draw(b, null, navigator.onLine ? 'Loading…' : OFFLINE_MSG));
  if (!navigator.onLine) return;
  try {
    const users = await api('api/users');
    if (d.open) draw(d.querySelector('.sheet-body'), users, null);
  } catch (err) {
    if (d.open) draw(d.querySelector('.sheet-body'), null, err.message === 'offline' ? OFFLINE_MSG : err.message);
  }
}

/** Membership comes from the server; keep local unsynced field edits. */
async function updateMembers(l, list) {
  await tx(['lists'], 'readwrite', async (s) => {
    const cur = await req(s.lists.get(l.id));
    if (cur) s.lists.put({ ...cur, members: list.members });
  });
  l.members = list.members;
  await loadState();  // a sync since the sheet opened has replaced `l` in S.lists
  render();
}

// ---------- settings ----------
function ago(t) {
  if (!t) return 'never';
  const s = Math.round((Date.now() - t) / 1000);
  if (s < 10) return 'just now';
  if (s < 60) return `${s} s ago`;
  if (s < 3600) return `${Math.round(s / 60)} min ago`;
  return new Date(t).toLocaleString();
}
async function wipe() {
  await tx(['kv', 'lists', 'items', 'outbox', 'focus'], 'readwrite', (s) => {
    for (const n of ['kv', 'lists', 'items', 'outbox', 'focus']) s[n].clear();
  }, true);
  S.current = null;
  await loadState();
}

async function logout() {
  if (S.pendingCount && !confirm(`${plural(S.pendingCount, 'change has', 'changes have')} not reached the server yet and will be lost. Log out anyway?`)) return;
  closeMenus();
  fetch(apiUrl('api/logout'), { method: 'POST', headers: { authorization: `Bearer ${S.token}` } }).catch(() => {});
  await Promise.all([wipe(), clearAllApps()]);
  S.token = null;
  live.stop();
  showLogin('');
}

// ---------- login ----------
function showLogin(msg) {
  for (const d of document.querySelectorAll('dialog[open]')) d.close();
  $('#app').hidden = true;
  $('#login').hidden = false;
  $('#login-error').textContent = msg || '';
  const f = $('#login-form');
  if (S.user && !f.username.value) f.username.value = S.user.username;
  (f.username.value ? f.password : f.username).focus();
}
function showApp() {
  $('#login').hidden = true;
  $('#app').hidden = false;
}
function authLost() {
  S.token = null;
  showLogin('Your session ended. Log in again; unsynced changes are kept.');
}

$('#login-form').addEventListener('submit', async (e) => {
  e.preventDefault();
  const f = e.currentTarget;
  const btn = f.querySelector('button');
  const err = $('#login-error');
  err.textContent = '';
  btn.disabled = true;
  try {
    let r;
    try {
      r = await fetch(apiUrl('api/login'), { method: 'POST', headers: { 'content-type': 'application/json' },
        body: JSON.stringify({ username: f.username.value.trim(), password: f.password.value,
          device: `pwa-${navigator.userAgentData?.platform || 'web'}`.toLowerCase().slice(0, 40) }) });
    } catch {
      err.textContent = "Can't reach the server. Check your connection.";
      return;
    }
    let data = await r.json().catch(() => ({}));
    if (r.status === 202) {
      // Public address: an admin has to approve this device first.
      data = await awaitApproval(apiUrl, data, { form: f, panel: $('#waiting'), cancel: $('#wait-cancel'), code: $('#wait-code') });
      if (data.status === 'cancelled') return;
      if (data.status !== 'approved') { err.textContent = declined(data.status); return; }
    } else if (!r.ok) { err.textContent = r.status === 401 ? 'Wrong username or password.' : data.detail || `Error ${r.status}`; return; }
    if (S.user && S.user.id !== data.user.id) await wipe(); // another person: start clean
    await tx(['kv'], 'readwrite', (s) => { s.kv.put(data.token, 'token'); s.kv.put(data.user, 'user'); }, true);
    S.token = data.token;
    S.user = data.user;
    f.password.value = '';
    navigator.storage?.persist?.().catch(() => {});
    showApp();
    render();
    await runSync();
    if (!S.lists.get(S.current)) S.current = inbox()?.id ?? null;
    render();
  } finally {
    btn.disabled = false;
  }
});

// ---------- sync orchestration ----------
let syncTimer;
let retries = 0;
function scheduleSync(ms = 300) {
  clearTimeout(syncTimer);
  syncTimer = setTimeout(runSync, ms);
}

const live = createLive({ token: () => S.token, onChange: () => runSync() });

async function runSync() {
  if (!S.token) return;
  live.start();
  S.sync.running = true;
  renderStatus();
  let changed = false;
  const hadPending = S.pending.size > 0;  // pushed stores may have grown the server's store set
  try {
    changed = await syncNow();
    S.sync.error = '';
    S.sync.last = Date.now();
    retries = 0;
    maybeFetchStores(changed || hadPending);
  } catch (e) {
    if (e instanceof AuthError) { S.sync.running = false; live.stop(); authLost(); return; }
    S.sync.error = navigator.onLine ? e.message : 'offline';
    // Retry soon after a server/network error (2 s, 4 s ... 60 s); 'online' also triggers a sync.
    if (navigator.onLine) scheduleSync(Math.min(60e3, 2000 * 2 ** retries++));
  } finally {
    S.sync.running = false;
  }
  await refresh(changed);
  if (!S.sync.error) await uploadLocalColors();
}

/** One-time: colours picked before they were synced move to the list record, then the local entry goes. */
async function uploadLocalColors() {
  const mine = Object.keys(S.colors).filter((id) => {
    const l = S.lists.get(id);
    return !l || l.deleted || l.color != null || S.colors[id] == null || S.colors[id] >= NCOLORS || S.colors[id] < 0;
  });
  // Entries for lists that are gone, or that already have a synced colour, are dropped as well.
  const up = Object.keys(S.colors).filter((id) => {
    const l = S.lists.get(id);
    return l && !l.deleted && l.color == null && Number.isInteger(S.colors[id]) && S.colors[id] >= 0 && S.colors[id] < NCOLORS;
  });
  if (!up.length && !mine.length) return;
  if (up.length) await commit(up.map((id) => ({ entity: 'list', id, fields: { color: S.colors[id] } })));
  for (const id of [...up, ...mine]) delete S.colors[id];
  await tx(['kv'], 'readwrite', (s) => { s.kv.put(S.colors, 'colors'); });
}

/** Reload from IndexedDB; re-render only if something visible changed. */
async function refresh(changed) {
  const oldPending = [...S.pending].join();
  await loadState();
  if (!S.token) { authLost(); return; }
  if (changed || oldPending !== [...S.pending].join()) render();
  else renderStatus();
  review.check();
  clarify.flush();
  clarify.refresh();
}

let storesAt = 0;
async function maybeFetchStores(force = false) {
  if (!force && Date.now() - storesAt < 5 * 60e3) return;
  storesAt = Date.now();
  try {
    const set = await api('api/store-set');
    if (Array.isArray(set) && set.join('\n') !== S.storeSet.join('\n')) await setStoreSet(set);
    const stores = await api('api/stores');
    if (Array.isArray(stores)) {
      await tx(['kv'], 'readwrite', (s) => { s.kv.put(stores, 'stores'); });
      S.serverStores = stores;
      S.storeCache = null;
      if (currentList()?.kind === 'shopping') renderChips(currentList());
    }
  } catch { storesAt = 0; }
}

// ---------- events ----------
const input = $('#add-input');
// On desktop (mouse) the add field is hidden; q or the "+ Add item" button opens it in a centred modal.
// While open, the field, its hint and the chip bar are moved into the modal; closing puts them back.
const addForm = $('#add-form');
const desktopMQ = matchMedia('(hover: hover) and (pointer: fine)');
const syncQuick = () => addForm.classList.toggle('quick', desktopMQ.matches);
syncQuick();
desktopMQ.addEventListener?.('change', syncQuick);
const quickDlg = h('dialog', { id: 'dlg-quick', class: 'quick-add' }, h('div', { class: 'qa-body' }));
document.body.append(quickDlg);
const addParts = { field: $('.add-field'), hint: $('#add-hint'), bar: $('.dockbar') };
function openAdd(opts = { preventScroll: true }) {
  if (desktopMQ.matches && !quickDlg.open) {
    const { field, hint, bar } = addParts;
    field.append(hint);
    quickDlg.querySelector('.qa-body').append(field, bar);
    quickDlg.showModal();
    paintHighlight();
  }
  input.focus(opts);
}
quickDlg.addEventListener('close', () => {
  const { field, hint, bar } = addParts;
  $('#add-open').after(field);
  addForm.append(hint);
  addForm.before(bar);
  input.value = '';
  input.dispatchEvent(new Event('input'));
  updateDock();
});
quickDlg.addEventListener('click', (e) => { if (e.target === quickDlg) quickDlg.close(); });
$('#add-open').addEventListener('click', () => openAdd());
addSug = makeSuggest(input, $('#sug'), { cls: 'chip', cands: addCands, take: takeAdd, blocked: () => [S.match, S.rmatch], time: () => S.match });
input.addEventListener('keydown', (e) => {
  if (addSug.key(e)) return;
  if (e.key === 'Enter' && !e.isComposing) { e.preventDefault(); addFromInput(); }
});
for (const ev of ['keyup', 'click', 'focus']) input.addEventListener(ev, addSug.update);
input.addEventListener('beforeinput', (e) => { if (e.inputType === 'insertLineBreak') { e.preventDefault(); addFromInput(); } });
addEventListener('resize', paintHighlight);
input.addEventListener('scroll', paintHighlight);
input.addEventListener('input', () => {
  if (/[\r\n]/.test(input.value)) { // pasted line breaks become spaces; the caret stays put
    const at = input.selectionStart, flat = (x) => x.replace(/\s*[\r\n]+\s*/g, ' ');
    const pos = flat(input.value.slice(0, at)).length;
    input.value = flat(input.value);
    input.setSelectionRange(pos, pos);
  }
  let redraw = syncDates();
  addSug.update();
  if (pendTarget().list?.kind === 'shopping' && addSug.items().filter((c) => c.kind === 'store').map((c) => c.name.toLowerCase()).join('|') !== (S.sugShown ?? '')) redraw = true;
  if (S.noAuto) {
    const p = parseQuickAdd(input.value, storeInfo().known);
    if (!p || p.text.toLowerCase() !== S.noAuto) S.noAuto = null;
  }
  if ((autoStore() || null) !== (S.autoShown || null)) redraw = true;
  if (extractTags(input.value).tags.join(' ') !== (S.tagsShown || '')) redraw = true;
  if (currentList()?.kind === 'shopping' && !!input.value.trim() !== S.chipsText) redraw = true;
  if (currentList()?.kind === 'shopping' && partialStore() !== (S.partialShown ?? null)) redraw = true;
  if (currentList()?.kind === 'shopping' && (bareStore()?.word.toLowerCase() || null) !== (S.bareShown ?? null)) redraw = true;
  if (redraw && !S.remindOpen) {
    renderChips(currentList());
    $('#chips .chip[aria-pressed=true]')?.scrollIntoView({ inline: 'nearest', block: 'nearest' });
  }
  updateHint();
  updateDock();
  if (S.shareText && !input.value) { S.shareText = null; renderPick(currentList()); }
});
$('#add-form').addEventListener('submit', (e) => { e.preventDefault(); addFromInput(); });
// Buttons in the dock must not steal focus from the input (keeps the keyboard open).
[$('.dock'), quickDlg].forEach((el) => el.addEventListener('pointerdown', (e) => { if (e.target.closest('button')) e.preventDefault(); }));
$('#chips').addEventListener('click', (e) => {
  const c = e.target.closest('.chip');
  if (!c || c.dataset.remind) return;
  if (c.dataset.tagchip) {
    const re = new RegExp(`(^|\\s)#${c.dataset.tagchip.replace(/[.*+?^${}()|[\]\\]/g, '\\$&')}(?=\\s|$)`, 'giu');
    input.value = input.value.replace(re, '$1').replace(/\s{2,}/g, ' ').trimStart();
    input.dispatchEvent(new Event('input'));
    openAdd({ preventScroll: true });
    return;
  }
  if (c.dataset.more) { openNewItem(); return; }
  if (c.dataset.pend) {  // a place, state, list or project picked from the suggestions: the chip's x takes it back
    const k = c.dataset.pend;
    S.pend[k === 'list' ? 'listId' : k === 'project' ? 'projectId' : k] = null;
    renderChips(currentList());
    addSug.update();
    openAdd({ preventScroll: true });
    return;
  }
  if (c.dataset.task) {
    const k = c.dataset.task;
    if (k === 'repeat') {
      if (S.rmatch && S.pend.repeat === S.auto?.repeat) S.dropped.add(S.rmatch.phrase.toLowerCase());
      else S.pend.repeat = null;
      syncDates();
      renderChips(currentList());
      openAdd({ preventScroll: true });
      return;
    }
    const autoOn = k === 'remind' ? S.auto?.remind && S.pend.remind === S.auto.remind : S.auto?.due != null && S.pend.due === S.auto.due;
    if (autoOn && S.match) { dropMatch(); openAdd({ preventScroll: true }); return; }
    if (k === 'remind') S.remindOpen = true;
    else if (k === 'due') S.pend.due = null;
    else { const d = dayYmd(k === 'today' ? 0 : 1); S.pend.due = S.pend.due === d ? null : d; }
    renderChips(currentList());
    openAdd({ preventScroll: true });
    return;
  }
  const name = c.dataset.store;
  const part = partialStore();
  if (part != null) input.value = input.value.replace(/(^|\s)@[^\s,@]*$/, '$1').trimEnd();
  const bare = part == null ? bareStore() : null;
  const fromBare = !!bare?.stores.some((k) => k.toLowerCase() === name.toLowerCase());
  if (fromBare) input.value = input.value.replace(/\s+[^\s,@#]+$/, '').trimEnd();
  const auto = autoStore();
  const cur = splitStores(S.chip || auto);
  const next = cur.some((k) => k.toLowerCase() === name.toLowerCase())
    ? cur.filter((k) => k.toLowerCase() !== name.toLowerCase()) : [...cur, name];
  S.chip = joinStores(next);
  if (part != null || fromBare) input.dispatchEvent(new Event('input'));
  if (!S.chip) S.noAuto = parseQuickAdd(input.value, storeInfo().known)?.text.toLowerCase() || null;
  renderChips(currentList());
  updateHint();
  openAdd({ preventScroll: true });
});
$('#dlg-edit').addEventListener('close', () => {
  if (!S.sheetNew) return;
  S.sheetNew = false;
  openAdd({ preventScroll: true });
  updateDock();
});
$('#share-pick').addEventListener('click', (e) => {
  const c = e.target.closest('[data-list]');
  if (c) { switchList(c.dataset.list); openAdd(); }
});
// Reorder and pin-to-bottom-bar live in the Lists section (fillMenuLists).

/**
 * Drag one of `rows` by its grip. Rows slide out of the way; on release `onDrop(to)` gets the
 * new index (equal to `from` when nothing moved or the drag was cancelled).
 */
function startRowDrag(e, rows, from, onDrop) {
  if (e.button !== 0) return;
  e.preventDefault();
  const grip = e.currentTarget;
  const rects = rows.map((r) => r.getBoundingClientRect());
  const me = rows[from];
  const hgt = rects[from].height;
  const y0 = e.clientY;
  let to = from;
  grip.setPointerCapture(e.pointerId);
  me.classList.add('dragging');
  const move = (ev) => {
    const dy = ev.clientY - y0;
    const mid = rects[from].top + hgt / 2 + dy;
    to = rects.filter((r, i) => i !== from && r.top + r.height / 2 < mid).length;
    me.style.transform = `translateY(${dy}px)`;
    rows.forEach((r, i) => {
      if (i === from) return;
      const shift = from < to && i > from && i <= to ? -hgt : from > to && i >= to && i < from ? hgt : 0;
      r.style.transform = shift ? `translateY(${shift}px)` : '';
    });
  };
  const end = async (ev) => {
    grip.removeEventListener('pointermove', move);
    grip.removeEventListener('pointerup', end);
    grip.removeEventListener('pointercancel', end);
    if (ev.type === 'pointercancel') to = from;
    await onDrop(to);
  };
  grip.addEventListener('pointermove', move);
  grip.addEventListener('pointerup', end);
  grip.addEventListener('pointercancel', end);
}

/** Drag a kept list by its handle; on drop, pin_pos goes between the new neighbours. */
function startListDrag(e, l) {
  const ul = e.currentTarget.closest('ul');
  const rows = [...ul.querySelectorAll('.menu-li')].filter((r) => r.querySelector('.grip:not([data-fgrip])'));
  const from = rows.findIndex((r) => r.dataset.list === l.id);
  startRowDrag(e, rows, from, async (to) => {
    if (to === from) { fillMenuLists(ul); return; }
    const others = keptLists().filter((x) => x.id !== l.id);
    const prev = others[to - 1], next = others[to];
    const pos = prev && next ? (pinKey(prev) + pinKey(next)) / 2
      : prev ? pinKey(prev) + 1000 : pinKey(next) - 1000;
    await commit([{ entity: 'list', id: l.id, fields: { pin_pos: pos }, base: l }]);
    fillMenuLists(ul);
  });
}

/** Drag Today, Inbox, Focus, Next and Projects among themselves; the order is a per-device pref. */
function startFixedDrag(e, l) {
  const ul = e.currentTarget.closest('ul');
  const rows = [...ul.querySelectorAll('.menu-li')].filter((r) => r.querySelector('[data-fgrip]'));
  const from = rows.findIndex((r) => r.dataset.list === l.id);
  startRowDrag(e, rows, from, (to) => {
    if (to === from) { fillMenuLists(ul); return; }
    const shown = rows.map((r) => (FIXED_IDS.includes(r.dataset.list) ? r.dataset.list : 'inbox'));
    shown.splice(to, 0, shown.splice(from, 1)[0]);
    // Hidden ones keep their place relative to the rest.
    const old = fixedOrderIds();
    const slots = old.filter((id) => shown.includes(id));
    setPref('fixedOrder', old.map((id) => (shown.includes(id) ? shown[slots.indexOf(id)] : id)));
    fillMenuLists(ul);
  });
}

$('#side-menu').addEventListener('click', openMenu);
$('#title-btn').addEventListener('click', openMenu);
$('#mini').addEventListener('click', openMenu);

// Chips show only while typing: input focused or holding text (the send button is CSS-only).
function updateDock() {
  $('.dock').classList.toggle('typing', document.activeElement === input || !!input.value);
}
input.addEventListener('focus', updateDock);
input.addEventListener('blur', () => setTimeout(updateDock, 0));

// The bottom bar is always there, except while the on-screen keyboard is open. Browsers don't report the keyboard, so:
// a text field has focus and the visible height is well below the height without a keyboard.
{
  const vv = window.visualViewport;
  const KB_MIN = 150;  // px; smaller changes are the browser's own address bar
  const height = () => (vv ? vv.height * vv.scale : innerHeight);
  const inField = () => !!document.activeElement?.matches('textarea, [contenteditable], input:not([type=checkbox], [type=radio], [type=button], [type=range], [type=color])');
  let width = innerWidth, full = height(), open = false;
  const check = () => {
    const h = height();
    if (!inField()) full = h;  // no keyboard without a field
    else if (innerWidth !== width) full = Math.max(h, open ? width - (innerWidth - full) : h);  // turned with the keyboard open: the old width, less the browser's bars
    else full = Math.max(full, h);
    width = innerWidth;
    open = full - h > KB_MIN;
    $('.dock').classList.toggle('kb', open);
  };
  (vv || window).addEventListener('resize', check);
  document.addEventListener('focusout', () => setTimeout(() => { if (!inField()) check(); }, 300));  // the keyboard is closing
}

// Small title bar appears once the large title has scrolled away (overlay only: no reflow).
new IntersectionObserver(([e]) => {
  $('#mini').classList.toggle('on', !e.isIntersecting);
  $('#app').classList.toggle('scrolled', !e.isIntersecting);
},
  { root: $('#scroll'), rootMargin: '-24px 0px 0px 0px', threshold: 0 }).observe($('#top'));

const openTrash = initTrash({ h, fill, S, openSub, back: closeSub, commit, toast });
const openSearch = initSearch({ $, h, fill, S, icon, openSheet, openEdit, switchList,
  projectOf: (i) => projectOf(i), goProject: (pid, id) => goProject(pid, id) });
const proj = initProjects({ h, icon, S, kids: () => KIDS, taskItem, parentOf, stateOf, byPosition, itemRow, commit, toast, clip, plural,
  focusChanges, toggleFocus, setNormal, setLater, waitingSheet, openSheet, colorOf, scoped, inContext, areaList, areaName,
  startRowDrag, uuid, nextTs, scopeArea, isOwnList, dueFirst, ensureTasks: () => clarify.ensureTasks(), openProject: (id) => switchList(PROJECT_PREFIX + id, 1) });
/** Store a list the server returned outside sync (the Tasks list), so commits can use it at once. */
async function putList(l) {
  const rec = { ...(S.lists.get(l.id) || {}), ...l };
  await tx(['lists'], 'readwrite', (s) => { s.lists.put(rec); });
  S.lists.set(rec.id, rec);
  render();
}
const clarify = initClarify({ $, h, fill, S, icon, commit, toast, api, kvSet, kvGet, proj, stateOf, taskItem, parentOf, clip, plural, putList,
  inbox, kidsMap, visibleLists, openSheet, dayYmd, dueInfo, focusItems, nextTs, uuid, colorOf, isInbox: (l) => l.id === inbox()?.id, areaList, scopeArea, contextList, hasContexts,
  afterClarify: (n) => { render(); if (review.afterClarify()) return; if (n) toast(clarify.inboxItems().length ? `Clarified ${plural(n, 'item', 'items')}` : `Inbox zero: ${plural(n, 'item', 'items')} clarified`); } });
const review = initReview({ $, h, fill, S, icon, commit, toast, api, kvSet, openSheet, closeMenus, render, proj, clip, plural, uuid,
  stateOf, taskItem, parentOf, kidsMap, visibleLists, dayYmd, dueInfo, colorOf, areaName, focusItems, focusChanges, stateFields, advanceFields, nextTs,
  waitingItems, inboxId: () => inbox()?.id, inboxCount: () => clarify.inboxItems().length, openClarify: () => clarify.open(),
  openProject: (id) => switchList(PROJECT_PREFIX + id, 1), freshKids: () => { KIDS = kidsMap(); } });
/** The project an item belongs to (its parent), or the item itself when it is a project; null otherwise. */
function projectOf(i) {
  const p = i && parentOf(i);
  return p && proj.isProject(p) ? p : i && proj.isProject(i) ? i : null;
}
/** Open a project with the keyboard cursor on one of its steps. */
function goProject(pid, taskId) {
  const p = S.items.get(pid);
  if (!p) return;
  if (scopeArea() && areaOf(p) !== scopeArea()) setPref('area', '');  // the area switch would hide the project: show All
  const id = PROJECT_PREFIX + pid;
  if (currentList()?.id !== id) switchList(id, 1);
  if (taskId !== pid) keys.setCursor(taskId);
}
/** Key g p: the project of the cursor row. */
function goProjectOf(id) {
  const p = projectOf(S.items.get(id));
  if (p) goProject(p.id, id); else toast('Not in a project');
}
const keys = initKeys({ $, h, fill, S, openReview: () => { if (S.review?.review_enabled !== false && !simple()) review.open(); }, openSearch, openMenu, openAdd, toggleDone, deleteItem, openEdit, switchList, navLists, currentList, openSheet,
  moveItem: (id) => { const i = S.items.get(id); if (i) moveSheet([i]); },
  selStore, projectItem: (id) => { const i = S.items.get(id); if (i) projectSheet([i]); },
  taskMenu: (id, x, y, opts) => openTaskMenu(id, x, y, opts), stateKey, expandKey, addSubKey: startAddSub,
  goProjectOf, nextOn: () => showNext(), contextKeys: () => (hasContexts() && isNextTab(currentList()?.id) ? contextKeys() : null),
  pickContext: (k) => { if (k !== scopeContext()) setPref('context', k); } });
$('#settings-btn').addEventListener('click', openMenu);
$('#dock-menu').addEventListener('click', openMenu);

let suppressClick = false;
$('#items').addEventListener('click', (e) => {
  if (e.target.closest('a.lnk')) { e.stopPropagation(); return; }  // the link opens in a new tab; nothing else happens
  if (suppressClick) { suppressClick = false; e.stopPropagation(); return; }
  const mod = e.shiftKey || e.ctrlKey || e.metaKey;
  const selRow = (S.sel || mod) && e.target.closest('.row[data-id]');
  if (selRow) { if (mod) clickSel(selRow.dataset.id, e.shiftKey); else toggleSel(selRow.dataset.id); return; }
  const b = e.target.closest('[data-act]');
  if (!b) return;
  const row = b.closest('.row');
  const act = b.dataset.act;
  if (act === 'tick') toggleDone(row.dataset.id, row);
  else if (act === 'edit') openEdit(row.dataset.id);
  else if (act === 'expand') setExpanded(row.dataset.id, !EXPANDED.has(row.dataset.id));
  else if (act === 'addsub') startAddSub(b.dataset.parent);
  else if (act === 'postpone') { e.stopPropagation(); openPostpone(row.dataset.id); }
  else if (act === 'tag-toggle') toggleTagGroup(currentList().id, b.dataset.tag);
  else if (act === 'done-toggle') { S.doneOpen = !S.doneOpen; render(); }
  else if (act === 'later-toggle') { S.laterOpen = !S.laterOpen; render(); }
  else if (act === 'clear-done') clearDone();
  else if (act === 'reset-list') resetList();
  else if (act === 'clarify') clarify.open();
  else if (act === 'go-project') goProject(b.dataset.pid, row.dataset.id);
  else if (act === 'open-project') switchList(PROJECT_PREFIX + b.dataset.pid, 1);
  else if (act === 'back-projects') switchList(PROJECTS_ID, -1);
  else if (act === 'back-review') review.open();
  else if (act === 'project-area') { const p = currentList()?.project; if (p) proj.setArea(p, b.dataset.v); }
  else if (act === 'project-focus') { const p = S.items.get(b.dataset.pid); if (p) proj.toggleProjectFocus(p); }
  else if (act === 'project-new') proj.newSheet();
  else if (act === 'project-edit') { const p = S.items.get(b.dataset.pid); if (p) proj.editSheet(p); }
  else if (act === 'project-order') { const p = currentList()?.project; if (p) proj.setOrder(p, b.dataset.v === '1'); }
  else if (act === 'step-state') { const k = S.items.get(row?.dataset.id); if (k) proj.setStepState(k, b.dataset.v); }
});
// A project card opens with Enter or Space too.
$('#items').addEventListener('keydown', (e) => {
  const c = e.target.closest?.('.pcard');
  if (!c || e.target !== c || (e.key !== 'Enter' && e.key !== ' ')) return;
  e.preventDefault();
  e.stopPropagation();
  switchList(PROJECT_PREFIX + c.dataset.pid, 1);
});

// Inline "Add subtask" row: Enter adds and stays open for the next one, Escape (or leaving it empty) closes it.
$('#items').addEventListener('keydown', (e) => {
  const input = e.target.closest?.('.addsub-in');
  if (!input) return;
  if (e.key === 'Enter' && !e.isComposing) {
    e.preventDefault();
    const p = S.items.get(input.dataset.parent);
    if (p && input.value.trim()) addSubtask(p, input.value);
  } else if (e.key === 'Escape') {
    e.preventDefault();
    e.stopPropagation();
    S.addSub = null;
    render();
  }
});
$('#items').addEventListener('focusout', (e) => {
  if (!e.target.closest?.('.addsub-in')) return;
  setTimeout(() => {
    if (S.addSub && !document.activeElement?.closest?.('.addsub-in') && !$('#items .addsub-in')?.value) { S.addSub = null; render(); }
  }, 200);
});

// Multi-select: long-press, Ctrl+click or Shift+click a row to start; then tap rows to toggle. Back / Escape / X leave it.
{
  const box = $('#items');
  let lp = null;
  const cancel = () => { if (lp) clearTimeout(lp.t); lp = null; };
  box.addEventListener('pointerdown', (e) => {
    cancel();
    suppressClick = false;  // a new touch starts: any leftover flag from the last gesture is stale
    const row = e.target.closest('.row');
    if (!row || e.button !== 0 || S.sel || e.shiftKey || e.ctrlKey || e.metaKey || e.target.closest('a.lnk, .sgrip')) return;
    lp = { x: e.clientX, y: e.clientY, id: e.pointerId, t: setTimeout(() => {
      lp = null;
      suppressClick = true;  // the release must not count as a tap; cleared shortly after pointerup (the row is re-rendered, so no click may follow)
      enterSel(row.dataset.id);
    }, 500) };
  });
  box.addEventListener('pointermove', (e) => {
    if (lp && e.pointerId === lp.id && Math.hypot(e.clientX - lp.x, e.clientY - lp.y) > 10) cancel();
  });
  const release = () => { cancel(); if (suppressClick) setTimeout(() => { suppressClick = false; }, 50); };
  document.addEventListener('pointerup', release);  // document: the pressed row is replaced on render, so box never sees the release
  document.addEventListener('pointercancel', release);
  box.addEventListener('contextmenu', (e) => {
    const row = e.target.closest('.row');
    if (!row) return;
    if (!LAPTOP.matches) { if (lp || S.sel) e.preventDefault(); return; }  // touch: long-press selects
    e.preventDefault();
    cancel();
    openTaskMenu(row.dataset.id, e.clientX, e.clientY, { returnFocus: row });
  });
  $('#selbar').addEventListener('click', (e) => {
    const a = e.target.closest('[data-sel]')?.dataset.sel;
    if (a === 'cancel') exitSel();
    else if (a === 'done') selDone();
    else if (a === 'move') selMove();
    else if (a === 'project') selProject();
    else if (a === 'store') selStore();
    else if (a === 'delete') selDelete();
    else if (a === 'focus') selFocus();
  });
  window.addEventListener('popstate', () => { if (!popClosed && S.sel) { S.sel = null; render(); } });
  document.addEventListener('keydown', (e) => {
    if (e.key === 'Escape' && S.sel && !document.querySelector('dialog[open]')) { e.preventDefault(); exitSel(); }
  });
}

/** True when a swipe to the left on this row opens the quick menu (open task, default swipe mode); otherwise it deletes. */
function quickSwipe(i, l) {
  return PREFS.swipe !== 'tick' && !simple() && l?.kind === 'tasks' && !i.done && !!taskItem(i);
}

/** The quick menu of a row swiped to the left: Someday, Waiting for, Move to project, Date, Delete. */
function openQuickMenu(id, x, y, row) {
  const i = S.items.get(id);
  if (!i || i.deleted) return;
  ctxMenu.open([
    { label: 'Someday', key: 's', run: () => setLater([i], null) },
    { label: 'Waiting for…', key: 'w', run: () => waitingSheet([i]) },
    projectable(i) && { label: 'Move to project…', key: 'p', run: () => projectSheet([i]) },
    { label: 'Date…', key: 'd', run: () => openEdit(id, { date: true, pick: true }) },
    { sep: true },
    { label: 'Delete', danger: true, key: 'Delete', run: () => deleteItem(id, null) },
  ].filter(Boolean), x, y, { returnFocus: row });
}

// Swipe right = done/undo, swipe left = quick menu (or delete in the "Done and delete" mode). Vertical scrolling stays native (touch-action: pan-y).
{
  let sw = null;
  const box = $('#items');
  box.addEventListener('pointerdown', (e) => {
    const row = e.target.closest('.row');
    if (!row || e.button !== 0 || S.sel || e.target.closest('a.lnk, .sgrip')) return;
    sw = { row, inner: row.querySelector('.row-in'), x: e.clientX, y: e.clientY, id: e.pointerId, dx: 0, on: false };
  });
  box.addEventListener('pointermove', (e) => {
    if (!sw || e.pointerId !== sw.id) return;
    const dx = e.clientX - sw.x, dy = e.clientY - sw.y;
    if (!sw.on) {
      if (Math.abs(dy) > 10) { sw = null; return; }
      if (Math.abs(dx) < 12) return;
      sw.on = true;
      sw.row.setPointerCapture(e.pointerId);
    }
    sw.dx = dx;
    sw.row.classList.toggle('sw-r', dx > 0);
    sw.row.classList.toggle('sw-l', dx < 0);
    sw.inner.style.transform = `translateX(${dx}px)`;
  });
  const end = (e) => {
    if (!sw || e.pointerId !== sw.id) return;
    const { row, inner, dx, on } = sw;
    sw = null;
    if (!on) return;
    suppressClick = true;
    setTimeout(() => { suppressClick = false; }, 50);
    const w = row.offsetWidth;
    const id = row.dataset.id;
    if (e.type === 'pointerup' && Math.abs(dx) > w * 0.3) {
      if (dx > 0) {
        inner.animate([{ transform: `translateX(${dx}px)` }, { transform: 'none' }], { duration: 200, easing: 'ease-out' });
        inner.style.transform = '';
        row.classList.remove('sw-r');
        toggleDone(id, row);
      } else if (quickSwipe(S.items.get(id) || {}, S.lists.get(S.items.get(id)?.list_id))) {
        const r = row.getBoundingClientRect();
        inner.animate([{ transform: `translateX(${dx}px)` }, { transform: 'none' }], { duration: 200, easing: 'ease-out' });
        inner.style.transform = '';
        row.classList.remove('sw-l');
        openQuickMenu(id, Math.min(e.clientX, r.right - 24), r.bottom - 4, row);
      } else {
        inner.style.transform = '';
        inner.animate([{ transform: `translateX(${dx}px)` }, { transform: `translateX(${-w}px)` }], { duration: 160, fill: 'forwards' });
        deleteItem(id, null);
      }
      return;
    }
    inner.animate([{ transform: `translateX(${dx}px)` }, { transform: 'none' }], { duration: 220, easing: 'cubic-bezier(.2,.8,.2,1)' })
      .finished.then(() => row.classList.remove('sw-r', 'sw-l'));
    inner.style.transform = '';
  };
  box.addEventListener('pointerup', end);
  box.addEventListener('pointercancel', end);
}

// Pull down at the top of the list = sync. With a sheet or menu open, pulling down closes it instead.
{
  const area = $('#scroll');
  const TH = 70;
  const ind = h('div', { class: 'ptr', 'aria-hidden': 'true', hidden: true }, icon('sync'));
  document.body.append(ind);
  let g = null, busy = false;
  const openLayer = topSheet;
  const scrolled = (el) => { for (; el && el !== document.body; el = el.parentElement) if (el.scrollTop > 0) return true; return false; };
  const mover = (l) => l;
  const drag = (l, dy) => { const m = mover(l); m.style.transition = 'none'; m.style.transform = dy ? `translateY(${dy}px)` : ''; };
  const snap = (l) => {
    const m = mover(l);
    m.style.transition = 'transform .2s var(--ease)';
    m.style.transform = '';
    setTimeout(() => { m.style.transition = ''; }, 220);
  };
  const closeLayer = (l) => {
    const m = mover(l);
    m.style.transition = m.style.transform = '';
    l.close();
  };
  const paint = (dy) => {
    const k = Math.min(dy, TH * 1.6);
    ind.hidden = false;
    ind.style.transform = `translate(-50%, ${k - 44}px) rotate(${k * 3}deg)`;
    ind.style.opacity = String(Math.min(1, dy / TH));
    ind.classList.toggle('ready', dy >= TH);
  };
  document.addEventListener('touchstart', (e) => {
    g = null;
    if (busy || e.touches.length !== 1) return;
    const t = e.touches[0], layer = openLayer();
    // In a sheet, a scrollable textarea keeps its own gesture (scrolled() only sees scrollTop > 0).
    const ta = e.target.closest?.('textarea');
    if (e.target.closest?.('.grip')) return;  // reorder handle: the row moves, not the menu
    if (layer ?scrolled(e.target) || (ta && ta.scrollHeight > ta.clientHeight) : !(area.contains(e.target) && area.scrollTop === 0)) return;
    g = { x: t.clientX, y: t.clientY, layer, on: false };
  }, { passive: true });
  document.addEventListener('touchmove', (e) => {
    if (!g) return;
    const t = e.touches[0], dx = t.clientX - g.x, dy = t.clientY - g.y;
    if (!g.on) {
      // In a sheet, claim the gesture on the first downward move: once Chrome starts scrolling,
      // later touchmoves are not cancelable and it ends the gesture with touchcancel.
      const min = g.layer ? 1 : 10;
      if (Math.abs(dx) > (g.layer ? 3 : 10) && Math.abs(dx) > Math.abs(dy)) { g = null; return; }  // mostly horizontal
      if (dy < -min) { g = null; return; }
      if (dy < min) return;
      g.on = true;
    }
    if (e.cancelable) e.preventDefault();
    if (g.layer) drag(g.layer, Math.max(0, dy)); else paint(dy);
  }, { passive: false });
  const end = async (e) => {
    if (!g) return;
    const { layer, on, y } = g;
    g = null;
    const dy = (e.changedTouches?.[0]?.clientY ?? y) - y;
    if (layer) {
      if (!on) return;
      if (e.type === 'touchend' && dy > TH) closeLayer(layer); else snap(layer);
      return;
    }
    if (!on) return;
    if (e.type !== 'touchend' || dy < TH) { ind.hidden = true; return; }
    busy = true;
    ind.style.transform = `translate(-50%, ${TH * 0.5}px)`;
    ind.classList.add('spin');
    try { await runSync(); } finally {
      busy = false;
      ind.classList.remove('spin', 'ready');
      ind.hidden = true;
    }
  };
  document.addEventListener('touchend', end);
  document.addEventListener('touchcancel', end);
}

// Pull up past the end of the list = open the menu (mirror of pull-down sync). Not on the dock, not in a dialog.
{
  const area = $('#scroll'), dock = $('.dock');
  const TH = 70;
  const ind = h('div', { class: 'ptr up', 'aria-hidden': 'true', hidden: true }, icon('menu'));
  document.body.append(ind);
  let g = null;
  const atEnd = () => area.scrollTop + area.clientHeight >= area.scrollHeight - 1;
  const paint = (dy) => {
    const k = Math.min(dy, TH * 1.6);
    ind.hidden = false;
    ind.style.bottom = `${innerHeight - dock.getBoundingClientRect().top}px`;
    ind.style.transform = `translate(-50%, ${44 - k}px)`;
    ind.style.opacity = String(Math.min(1, dy / TH));
    ind.classList.toggle('ready', dy >= TH);
  };
  document.addEventListener('touchstart', (e) => {
    g = null;
    if (e.touches.length !== 1 || document.querySelector('dialog[open]')) return;
    if (!area.contains(e.target) || e.target.closest?.('.grip') || !atEnd()) return;
    g = { x: e.touches[0].clientX, y: e.touches[0].clientY, on: false };
  }, { passive: true });
  document.addEventListener('touchmove', (e) => {
    if (!g) return;
    const t = e.touches[0], dx = t.clientX - g.x, dy = g.y - t.clientY;
    if (!g.on) {
      if (Math.abs(dx) > 10 && Math.abs(dx) > Math.abs(dy)) { g = null; return; }  // mostly horizontal
      if (dy < -10) { g = null; return; }  // going down: not ours
      if (dy < 10) return;
      g.on = true;
    }
    if (e.cancelable) e.preventDefault();
    paint(dy);
  }, { passive: false });
  const end = (e) => {
    if (!g) return;
    const { on, y } = g;
    g = null;
    if (!on) return;
    ind.hidden = true;
    ind.classList.remove('ready');
    const dy = y - (e.changedTouches?.[0]?.clientY ?? y);
    if (e.type === 'touchend' && dy >= TH) openMenu();
  };
  document.addEventListener('touchend', end);
  document.addEventListener('touchcancel', end);
}

addEventListener('online', () => { renderStatus(); runSync(); });
addEventListener('offline', renderStatus);
document.addEventListener('visibilitychange', () => {
  if (document.visibilityState !== 'visible') return;
  runSync();
});
setInterval(() => { if (document.visibilityState === 'visible') runSync(); }, 60e3);
if ('BroadcastChannel' in self) new BroadcastChannel('todo').onmessage = () => refresh(true);

// ---------- boot ----------
async function boot() {
  navigator.storage?.persist?.().catch(() => {}); // ask Chrome not to clear the stored sign-in and data
  const q = new URLSearchParams(location.search);
  await loadState();
  // Old deep links: ?list=waiting or #waiting opens the Waiting tab of Next, #someday the Someday tab, and so on.
  const deep = ['next', 'waiting', 'someday', 'projects', 'today', 'focus', 'inbox', 'lists', 'reference'];
  const hash = location.hash.replace(/^#\/?/, '').toLowerCase();
  const wanted = deep.includes(q.get('list')) ? q.get('list') : deep.includes(hash) ? hash : null;
  if (q.has('list') && S.lists.has(q.get('list'))) S.current = q.get('list');
  if (q.has('list') || q.has('open') || q.has('text') || q.has('title') || q.has('url')) {
    const open = q.get('open');
    const target = open === 'shopping' ? (firstShopping() || inbox()) : inbox();
    if (target) S.current = target.id;
    const text = q.get('text') || '', title = q.get('title') || '', url = q.get('url') || '';
    let shared = text || title;
    if (url && !shared.includes(url)) shared = shared ? `${shared} ${url}` : url;
    if (shared.trim()) { S.shareText = shared.trim(); input.value = S.shareText; }
    history.replaceState(null, '', location.pathname);
  }
  if (wanted) { S.current = wanted === 'inbox' ? inbox()?.id || S.current : wanted; if (location.hash) history.replaceState(null, '', location.pathname + location.search); }
  // Simple style opens on the start list, unless a link says otherwise.
  if (simple() && !wanted && !['list', 'open', 'text', 'title', 'url', 'item'].some((k) => q.has(k))) S.current = null;
  if (!S.token) { showLogin(S.user ? 'Your session ended. Log in again; unsynced changes are kept.' : ''); return; }
  render();
  needTasksList();
  updateDock();
  if (q.has('item')) {
    // A reminder notification was tapped: show that task. Drop ?item= so a reload or reopen does not show it again.
    history.replaceState(null, '', location.pathname);
    goToItem(q.get('item'));
  }
  if (input.value) openAdd(); else if (!document.querySelector('dialog[open]')) input.focus({ preventScroll: true });
  runSync();
  refreshMe();
  // Re-register the push subscription for the logged-in user (it may belong to a previous login).
  if (pushSupported() && Notification.permission === 'granted') enablePush().catch(() => {});
}

/** Full-screen message with a Reload button, shown when boot throws or hangs. */
function showBootError(msg) {
  if (document.getElementById('boot-error')) return;
  const box = h('div', { id: 'boot-error', role: 'alert',
    style: 'position:fixed;inset:0;z-index:99;display:flex;flex-direction:column;align-items:center;'
      + 'justify-content:center;gap:16px;padding:24px;text-align:center;background:Canvas;color:CanvasText;' },
    h('p', { text: 'The app did not start.' }),
    h('p', { text: msg, style: 'opacity:.7;font-size:.9em;word-break:break-word' }),
    h('button', { type: 'button', text: 'Reload', style: 'font:inherit;padding:10px 24px', onclick: reloadApp }));
  document.body.append(box);
}

let booted = false;
const bootWatchdog = setTimeout(() => { if (!booted) showBootError('Startup is taking too long.'); }, 8000);
boot().then(() => { booted = true; window.__booted = true; clearTimeout(bootWatchdog); document.getElementById('boot-error')?.remove(); })
  .catch((e) => { booted = true; clearTimeout(bootWatchdog); showBootError(e?.message || String(e)); });
addEventListener('error', (e) => { if (!booted) showBootError(e.message); });
addEventListener('unhandledrejection', (e) => { if (!booted) showBootError(e.reason?.message || String(e.reason)); });

// The service worker asks an open window to show a list (notification tap).
navigator.serviceWorker?.addEventListener('message', (e) => {
  const d = e.data;
  if (d?.type === 'update-progress') {
    sayUpdate(d.done < d.total ? `Downloading ${d.done}/${d.total}` : 'Installing…');
    if (updating) { clearTimeout(armTimer); armTimer = setTimeout(reloadApp, 20000); }
    else if (d.done === d.total) setTimeout(showAppVersion, 1500);
  } else if (d?.type === 'version' && !updating) {
    const el = $('#app-version');
    if (el) el.textContent = d.version;
  }
  const id = e.data?.type === 'open-list' && e.data.list_id;
  if (id && (S.lists.has(id) || ['waiting', 'someday', 'next'].includes(id))) switchList(id);
  const item = e.data?.type === 'open-list' && e.data.item_id;
  if (item) goToItem(item);
});

if ('serviceWorker' in navigator) {
  addEventListener('load', () => {
    navigator.serviceWorker.register('sw.js', { type: 'module' }).catch(() => {});
  });
}
