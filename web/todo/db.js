// Minimal IndexedDB wrapper, shared by the page and the service worker.
// Stores: kv (out-of-line keys), lists, items (index list_id), outbox (auto keys), focus ({id: item id, on}).

const NAME = 'todo';
const VERSION = 2;
let dbp = null;

export function openDB() {
  if (dbp) return dbp;
  dbp = new Promise((resolve, reject) => {
    const r = indexedDB.open(NAME, VERSION);
    r.onupgradeneeded = () => {
      const db = r.result;
      if (!db.objectStoreNames.contains('kv')) {
        db.createObjectStore('kv');
        db.createObjectStore('lists', { keyPath: 'id' });
        db.createObjectStore('items', { keyPath: 'id' }).createIndex('list_id', 'list_id');
        db.createObjectStore('outbox', { autoIncrement: true });
      }
      if (!db.objectStoreNames.contains('focus')) db.createObjectStore('focus', { keyPath: 'id' });
    };
    r.onsuccess = () => {
      const db = r.result;
      db.onversionchange = () => { db.close(); dbp = null; };
      db.onclose = () => { dbp = null; };
      resolve(db);
    };
    r.onerror = () => { dbp = null; reject(r.error); };
  });
  return dbp;
}

/** Promise for one IDBRequest. Await it only on IDB requests inside tx(). */
export const req = (r) => new Promise((resolve, reject) => {
  r.onsuccess = () => resolve(r.result);
  r.onerror = () => reject(r.error);
});

/**
 * Run fn(stores) in one transaction; resolves with fn's result after commit.
 * `durable` asks for a strict (flushed to disk) commit.
 */
export async function tx(names, mode, fn, durable = false) {
  const db = await openDB();
  const t = db.transaction(names, mode, durable ? { durability: 'strict' } : undefined);
  const done = new Promise((resolve, reject) => {
    t.oncomplete = resolve;
    t.onerror = () => reject(t.error);
    t.onabort = () => reject(t.error || new Error('transaction aborted'));
  });
  const s = {};
  for (const n of names) s[n] = t.objectStore(n);
  let out;
  try {
    out = await fn(s);
  } catch (e) {
    try { t.abort(); } catch { /* already finished */ }
    await done.catch(() => {});
    throw e;
  }
  await done;
  return out;
}

export const kvGet = (k) => tx(['kv'], 'readonly', (s) => req(s.kv.get(k)));
export const kvSet = (k, v) => tx(['kv'], 'readwrite', (s) => { s.kv.put(v, k); });

/**
 * Empty the IndexedDB databases of all three apps (todo, calendar, chat; they share one origin and
 * each keeps its own copy of the login token). Used on logout. Never creates a database.
 */
export function clearAllApps() {
  return Promise.all(['todo', 'calendar', 'chat'].map((name) => new Promise((resolve) => {
    let r;
    try { r = indexedDB.open(name); } catch { resolve(); return; }
    r.onupgradeneeded = () => { try { r.transaction.abort(); } catch { /* ignore */ } }; // did not exist: leave none behind
    r.onerror = r.onblocked = () => resolve();
    r.onsuccess = () => {
      const db = r.result;
      const names = [...db.objectStoreNames];
      if (!names.length) { db.close(); resolve(); return; }
      const t = db.transaction(names, 'readwrite');
      for (const n of names) t.objectStore(n).clear();
      t.oncomplete = t.onerror = t.onabort = () => { db.close(); resolve(); };
    };
  })));
}
