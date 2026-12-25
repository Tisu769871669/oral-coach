// oral-coach v4 · offline support for the data layer.
//   * SRS self-ratings go to IndexedDB first (client ULID review_id) and are uploaded in
//     batches on app start, `online` and `visibilitychange` (iOS has no Background Sync).
//   * clearPrivateCaches(): logout / 401 → drop avatar packs, API read cache, vendor core.

import { hub } from "./hub.js";
import { idb } from "./idb.js";
import { ulid } from "./ulid.js";

const listeners = new Set();
export function onQueueChange(fn) { listeners.add(fn); return () => listeners.delete(fn); }
const notify = async () => { const n = await pendingReviews(); listeners.forEach((fn) => fn(n)); };

export async function pendingReviews() {
  try { return await idb.count("reviews"); } catch (_) { return 0; }
}

/** Record a rating locally, then try to upload. Returns the review row. */
export async function queueReview({ item_id, rating, spoken_score = null, source = "flashcard", duration_ms }) {
  const row = { review_id: ulid(), item_id, rating, answered_at: new Date().toISOString(), source };
  if (duration_ms != null) row.duration_ms = Math.round(duration_ms);
  if (spoken_score != null) row.spoken_score = spoken_score;
  try { await idb.put("reviews", row); } catch (e) {
    // No IndexedDB (private mode): send directly, best effort.
    await hub.srsReviews([row]).catch(() => {});
    return row;
  }
  notify();
  flushReviews();
  return row;
}

let flushing = null;
export function flushReviews() {
  if (flushing) return flushing;
  // Decide before creating the promise: an async body that returns synchronously would run its
  // `finally` (flushing = null) *before* the assignment below and leave a stale promise behind.
  if (navigator.onLine === false) return Promise.resolve(0);
  flushing = (async () => {
    try {
      const rows = await idb.all("reviews");
      if (!rows.length) return 0;
      let sent = 0;
      for (let i = 0; i < rows.length; i += 200) {
        const batch = rows.slice(i, i + 200);
        // → review_ids the hub is done with (applied / duplicate / rejected): drop those.
        const ok = await hub.srsReviews(batch);
        await idb.del("reviews", ok);
        sent += ok.length;
      }
      return sent;
    } catch (e) {
      if (!e.offline) console.warn("[reviews] upload failed, kept for later:", e.message || e);
      return 0;
    } finally {
      flushing = null;
      notify();
    }
  })();
  return flushing;
}

export function installReviewSync() {
  const kick = () => { if (document.visibilityState !== "hidden") flushReviews(); };
  addEventListener("online", kick);
  document.addEventListener("visibilitychange", kick);
  kick();
}

/** Cache Storage buckets that hold private data (see sw.js). Shell buckets are public. */
export async function clearPrivateCaches() {
  if (!("caches" in self)) return;
  // Bucket names: see sw.js (oc-shell-* is public; everything else is private to the login).
  const keys = await caches.keys();
  await Promise.all(keys.filter((k) => k.startsWith("oc-private-")).map((k) => caches.delete(k)));
  try { navigator.serviceWorker?.controller?.postMessage({ type: "clear-private" }); } catch (_) {}
  // Pending self-ratings stay queued (they upload after the next login); recordings kept for
  // later scoring are private → dropped.
  try { await idb.clear("shadows"); } catch (_) {}
}
