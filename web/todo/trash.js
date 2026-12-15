// Trash: soft-deleted items and lists of the last 180 days, each with a Restore button.
// Restore is an ordinary change (deleted: false), so it works offline and syncs like any edit.

export const TRASH_DAYS = 180;
const DAY = 24 * 3600 * 1000;

/** When a record was deleted (ms). Older data may lack deleted_at: fall back to the local field time. */
const deletedAt = (r, now) => r.deleted_at ?? r.field_ts?.deleted ?? now;

/** "just now", "5 minutes ago", "3 hours ago", "3 days ago", "2 months ago". */
export function ago(ms, now = Date.now()) {
  const s = Math.max(0, Math.floor((now - ms) / 1000));
  const n = (v, u) => `${v} ${u}${v === 1 ? '' : 's'} ago`;
  if (s < 60) return 'just now';
  if (s < 3600) return n(Math.floor(s / 60), 'minute');
  if (s < 86400) return n(Math.floor(s / 3600), 'hour');
  if (s < 60 * 86400) return n(Math.floor(s / 86400), 'day');
  return n(Math.floor(s / (30 * 86400)), 'month');
}

/**
 * Trash rows, newest deletion first: deleted items and deleted lists of lists the user is in.
 * Returns [{ kind: 'item' | 'list', rec, list, at }].
 */
export function trashEntries(lists, items, now = Date.now()) {
  const out = [];
  const recent = (at) => at >= now - TRASH_DAYS * DAY;
  for (const l of lists.values()) {
    const at = deletedAt(l, now);
    if (l.deleted && recent(at)) out.push({ kind: 'list', rec: l, list: l, at });
  }
  for (const i of items.values()) {
    const l = lists.get(i.list_id);
    const at = deletedAt(i, now);
    if (i.deleted && l && recent(at)) out.push({ kind: 'item', rec: i, list: l, at });
  }
  return out.sort((a, b) => b.at - a.at);
}

/** The changes that bring one trash row back: an item also restores its list when that is deleted. */
export function restoreChanges(e, items) {
  const ch = [{ entity: e.kind, id: e.rec.id, fields: { deleted: false } }];
  // Subtasks that were deleted together with their project come back with it (the server does the same).
  if (e.kind === 'item' && items && e.rec.deleted_at != null) {
    for (const k of items.values()) {
      if (k.parent_id === e.rec.id && k.deleted && k.deleted_at === e.rec.deleted_at) ch.push({ entity: 'item', id: k.id, fields: { deleted: false } });
    }
  }
  if (e.kind === 'item' && e.list.deleted) ch.push({ entity: 'list', id: e.list.id, fields: { deleted: false } });
  return ch;
}

const clip = (s, n = 40) => { s = String(s ?? '').replace(/\s+/g, ' ').trim(); return s.length > n ? s.slice(0, n - 1).trimEnd() + '…' : s; };

export function initTrash({ h, fill, S, openSub, back, commit, toast }) {
  function openTrash() {
    openSub((b) => {
      const rows = trashEntries(S.lists, S.items);
      fill(b, h('div', { class: 'tidy trash' },
        h('button', { type: 'button', class: 'link-btn back', onclick: back, text: '‹ Menu' }),
        h('h2', { text: 'Trash' }),
        rows.length
          ? h('ul', { class: 'menu trash-list' }, rows.map((e) => h('li', { class: 'trash-row', 'data-id': e.rec.id },
            h('div', { class: 'trash-main' },
              h('span', { class: 'trash-t' }, e.kind === 'list' && h('span', { class: 'trash-tag', text: 'List' }), h('span', { text: e.kind === 'list' ? e.rec.name : e.rec.text })),
              h('small', { class: 'trash-m', text: e.kind === 'list' ? ago(e.at) : `${e.list.id === S.tasksId ? 'Single task' : e.list.name} · ${ago(e.at)}` })),
            h('button', { type: 'button', class: 'btn', 'data-act': 'restore', text: 'Restore', onclick: async () => {
              await commit(restoreChanges(e, S.items));
              toast(`Restored "${clip(e.kind === 'list' ? e.rec.name : e.rec.text)}"`);
              openTrash();
            } }))))
          : h('p', { class: 'hint-txt trash-empty', text: 'Trash is empty' }),
        h('p', { class: 'hint-txt', text: `Deleted things stay here for ${TRASH_DAYS} days.` })));
    });
  }
  return openTrash;
}
