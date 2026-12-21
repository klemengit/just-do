// Moving an event to another calendar, also of another account. Pure functions, no DOM, no network.
//
// Inside one account the server moves the event itself (local to local, Google to Google of the same
// account). Everything else is a copy in the target plus a delete of the original: the copy carries
// `move_from: <old id>` and the server deletes the original once the copy exists at its provider.

export const NO_SERIES = "Repeating events can't move to another account.";
export const NO_GUESTS = "Events with guests can't move to another account.";

/** True when the server moves the event itself (no copy): same calendar, two local ones, or one Google account. */
export function isNativeMove(from, to) {
  if (!from || !to) return false;
  if (from.id === to.id) return true;
  if (from.kind === 'local' && to.kind === 'local') return true;
  return from.kind === 'google' && to.kind === 'google' && !!from.source_id && from.source_id === to.source_id;
}

/**
 * The calendars an existing event can go to, and a line that says why there are no more.
 * `cals`: every calendar a new event could go to (writable ones and Outlook-link ones), `here`: the event's
 * calendar. An event with guests or a repeat only gets the native moves.
 */
export function moveTargets({ here, cals, attendees, repeating }) {
  const native = cals.filter((c) => isNativeMove(here, c));
  const blocked = repeating || (attendees?.length ?? 0) > 0;
  if (!blocked) return { cals, note: null };
  const more = cals.length > native.length;
  return { cals: native, note: more ? (repeating ? NO_SERIES : NO_GUESTS) : null };
}

/** `notes` with the links a calendar of this kind can't store (everything but local) added once. */
export function withLinks(notes, ev, target) {
  const text = notes || '';
  if (target?.kind === 'local') return text;
  const add = [ev.meeting_url, ev.url].filter((u) => u && !`${text}\n${ev.location || ''}`.includes(u));
  return [text.trimEnd(), ...add].filter(Boolean).join('\n');
}

/** Ids of the originals to hide: a move that waits for its copy to reach the provider (no error, not deleted). */
export function movingAway(events) {
  const out = new Set();
  for (const e of events) if (e.move_from && !e.deleted && !e.sync_error) out.add(e.move_from);
  return out;
}

/** The id after `cur` (dir 1) or before it (dir -1) in `ids`, wrapping round; the first one when `cur` is not in it. */
export function cycle(ids, cur, dir) {
  if (!ids.length) return null;
  const i = ids.indexOf(cur);
  return ids[i < 0 ? 0 : (i + dir + ids.length) % ids.length];
}
