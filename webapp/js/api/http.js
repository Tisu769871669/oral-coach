// oral-coach v4 · shared fetch helpers for the API layer (hub + engine).
// Errors are normalised to ApiError {status, code, message, data} from the common envelope
// {"error": {"code": "...", "message": "中文说明"}} used by both oral-hub and the engine.

export class ApiError extends Error {
  constructor(status, code, message, data = null) {
    super(message || code || `HTTP ${status}`);
    this.name = "ApiError";
    this.status = status;
    this.code = code || (status ? `http_${status}` : "network");
    this.data = data;
  }
  get offline() { return this.code === "network" || this.code === "offline"; }
}

/** Parse a fetch Response: JSON body when JSON, else text; throw ApiError on !ok. */
export async function readResponse(res) {
  const ct = res.headers.get("content-type") || "";
  let data = null;
  if (res.status !== 204) {
    if (ct.includes("application/json")) data = await res.json().catch(() => null);
    else data = await res.text().catch(() => "");
  }
  if (!res.ok) {
    const err = data && typeof data === "object" ? data.error || {} : {};
    throw new ApiError(res.status, err.code || (typeof data === "object" && data?.code), err.message || (typeof err === "string" ? err : ""), data);
  }
  return data;
}

/** fetch() that turns network failures into ApiError("network"); supports a timeout. */
export async function request(url, { timeoutMs = 20000, signal, ...init } = {}) {
  const ctl = new AbortController();
  const timer = timeoutMs ? setTimeout(() => ctl.abort(new DOMException("timeout", "TimeoutError")), timeoutMs) : 0;
  const onAbort = () => ctl.abort(signal.reason);
  if (signal) { if (signal.aborted) ctl.abort(signal.reason); else signal.addEventListener("abort", onAbort, { once: true }); }
  try {
    // Offline: don't fire requests that can only fail (each one is a red console line and a
    // wasted radio wake-up). Same-origin GETs the service worker holds a copy of still go
    // through — the SW answers them from its read-only cache.
    if (navigator.onLine === false && !(await offlineCopy(url, init))) throw new ApiError(0, "offline", "离线中");
    return await fetch(url, { ...init, signal: ctl.signal });
  } catch (e) {
    if (e instanceof ApiError) throw e;
    if (signal && signal.aborted) throw e;
    if (e && e.name === "TimeoutError") throw new ApiError(0, "timeout", "请求超时");
    if (ctl.signal.aborted && ctl.signal.reason && ctl.signal.reason.name === "TimeoutError") throw new ApiError(0, "timeout", "请求超时");
    throw new ApiError(0, navigator.onLine === false ? "offline" : "network", navigator.onLine === false ? "离线中" : "网络不可达");
  } finally {
    clearTimeout(timer);
    if (signal) signal.removeEventListener("abort", onAbort);
  }
}

export function jsonBody(body) {
  return { headers: { "Content-Type": "application/json" }, body: JSON.stringify(body ?? {}) };
}

/** Does the service worker hold a cached copy of this same-origin GET? */
async function offlineCopy(url, init) {
  if ((init.method || "GET") !== "GET" || !("caches" in self) || !navigator.serviceWorker?.controller) return false;
  const u = new URL(url, location.href);
  if (u.origin !== location.origin) return false;
  try { return !!(await caches.match(u.href, { ignoreVary: true })); } catch (_) { return false; }
}
