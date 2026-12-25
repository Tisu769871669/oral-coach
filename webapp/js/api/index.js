// oral-coach v4 · the data layer. Pages import only from here.
//   hub     – oral-hub REST (same origin, cookie session)
//   engine  – Colab engine REST + SSE (cross-origin, Bearer client_token)
//   offline – IndexedDB review queue + private cache purge
// Interfaces follow docs/hub-api.md and docs/protocol.md; where the hub
// contract (docs/hub-api.md) is still open the assumptions are listed in webapp/README.md.

export { hub, setHubHooks, ApiError } from "./hub.js";
export { engine, setConnection, clearConnection, connection, engineOrigin, setEngineHooks } from "./engine.js";
export { openStream, SseParser } from "./sse.js";
export { queueReview, flushReviews, pendingReviews, installReviewSync, onQueueChange, clearPrivateCaches } from "./offline.js";
export { ulid } from "./ulid.js";
export { idb } from "./idb.js";
