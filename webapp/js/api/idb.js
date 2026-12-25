// Tiny IndexedDB wrapper: one database, a few object stores.
//   reviews  – offline SRS self-ratings waiting for upload (key: review_id ULID)
//   shadows  – shadowing recordings waiting for an engine to score them (key: id)
//   kv       – small misc values (last sync time, …)

const DB_NAME = "oral-coach";
const DB_VERSION = 1;
let dbp = null;

function open() {
  if (dbp) return dbp;
  dbp = new Promise((resolve, reject) => {
    if (!("indexedDB" in self)) { reject(new Error("IndexedDB 不可用")); return; }
    const req = indexedDB.open(DB_NAME, DB_VERSION);
    req.onupgradeneeded = () => {
      const db = req.result;
      if (!db.objectStoreNames.contains("reviews")) db.createObjectStore("reviews", { keyPath: "review_id" });
      if (!db.objectStoreNames.contains("shadows")) db.createObjectStore("shadows", { keyPath: "id" });
      if (!db.objectStoreNames.contains("kv")) db.createObjectStore("kv");
    };
    req.onsuccess = () => resolve(req.result);
    req.onerror = () => reject(req.error);
  });
  dbp.catch(() => { dbp = null; });
  return dbp;
}

function tx(store, mode, fn) {
  return open().then((db) => new Promise((resolve, reject) => {
    const t = db.transaction(store, mode);
    const s = t.objectStore(store);
    let out;
    Promise.resolve(fn(s)).then((v) => { out = v; });
    t.oncomplete = () => resolve(out);
    t.onerror = () => reject(t.error);
    t.onabort = () => reject(t.error);
  }));
}
const wrap = (req) => new Promise((resolve, reject) => { req.onsuccess = () => resolve(req.result); req.onerror = () => reject(req.error); });

export const idb = {
  put: (store, value, key) => tx(store, "readwrite", (s) => wrap(key === undefined ? s.put(value) : s.put(value, key))),
  get: (store, key) => tx(store, "readonly", (s) => wrap(s.get(key))),
  all: (store) => tx(store, "readonly", (s) => wrap(s.getAll())),
  del: (store, keys) => tx(store, "readwrite", (s) => { (Array.isArray(keys) ? keys : [keys]).forEach((k) => s.delete(k)); }),
  count: (store) => tx(store, "readonly", (s) => wrap(s.count())),
  clear: (store) => tx(store, "readwrite", (s) => wrap(s.clear())),
};
