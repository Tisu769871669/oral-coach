// oral-coach v4 · one SSE reader for both oral-hub (/api/engine/events) and the engine
// (/avatar/api/events). fetch() + ReadableStream instead of EventSource so we can send
// `Authorization: Bearer` (the token never goes into the URL) and `Last-Event-ID` ourselves.
//
// Frame format (docs/protocol.md §0): `id: <n>` + `event: message` + `data: <JSON>`, the JSON's
// `type` field names the event; `: keepalive` comment lines every 15 s.

/** Incremental text/event-stream parser. feed(chunk) → calls onEvent({id, event, data}). */
export class SseParser {
  constructor(onEvent) {
    this.onEvent = onEvent;
    this.buf = "";
    this.reset();
  }
  reset() { this.data = []; this.event = ""; this.id = null; }
  feed(text) {
    this.buf += text;
    let nl;
    while ((nl = this.buf.search(/\r\n|\r|\n/)) >= 0) {
      const line = this.buf.slice(0, nl);
      const len = this.buf[nl] === "\r" && this.buf[nl + 1] === "\n" ? 2 : 1;
      this.buf = this.buf.slice(nl + len);
      this.line(line);
    }
  }
  line(line) {
    if (line === "") {
      if (this.data.length) this.onEvent({ id: this.id, event: this.event || "message", data: this.data.join("\n") });
      const id = this.id;
      this.reset();
      this.lastId = id ?? this.lastId;
      return;
    }
    if (line[0] === ":") return; // comment / keepalive
    const i = line.indexOf(":");
    const field = i < 0 ? line : line.slice(0, i);
    let value = i < 0 ? "" : line.slice(i + 1);
    if (value[0] === " ") value = value.slice(1);
    if (field === "data") this.data.push(value);
    else if (field === "event") this.event = value;
    else if (field === "id" && !value.includes("\0")) this.id = value;
  }
}

/**
 * Keep an SSE stream open with reconnect + Last-Event-ID.
 *   openStream({url, headers: () => ({...}), onMessage(obj, id), onState(state), retryMs})
 * Returns {close()}. state ∈ connecting | open | retrying | closed | unauthorized.
 * 401/403 stop retrying (token expired) and report "unauthorized".
 */
export function openStream({ url, headers = () => ({}), onMessage, onState = () => {}, retryMs = 2000, maxRetryMs = 15000, idleTimeoutMs = 45000 }) {
  let closed = false;
  let lastId = null;
  let ctl = null;
  let attempt = 0;
  let idleTimer = 0;

  const bumpIdle = () => {
    clearTimeout(idleTimer);
    // No bytes (not even the 15 s keepalive) for 45 s → the proxy dropped us silently.
    idleTimer = setTimeout(() => { if (ctl) ctl.abort(); }, idleTimeoutMs);
  };

  async function run() {
    while (!closed) {
      // Offline: wait for the network instead of burning retries on requests that must fail.
      if (navigator.onLine === false) {
        onState("retrying", attempt);
        await new Promise((r) => { const on = () => { removeEventListener("online", on); clearInterval(t); r(); }; const t = setInterval(() => { if (closed) on(); }, 1000); addEventListener("online", on); });
        if (closed) break;
      }
      ctl = new AbortController();
      onState(attempt ? "retrying" : "connecting");
      try {
        const h = { Accept: "text/event-stream", ...(await headers()) };
        if (lastId != null) h["Last-Event-ID"] = lastId;
        const res = await fetch(url, { headers: h, signal: ctl.signal, cache: "no-store" });
        if (res.status === 401 || res.status === 403) { onState("unauthorized", res.status); closed = true; break; }
        if (!res.ok || !res.body) throw new Error(`HTTP ${res.status}`);
        attempt = 0;
        onState("open");
        bumpIdle();
        const parser = new SseParser((ev) => {
          if (ev.id != null) lastId = ev.id;
          let obj = null;
          try { obj = JSON.parse(ev.data); } catch (_) { return; }
          if (obj && typeof obj === "object") {
            if (!obj.type && ev.event && ev.event !== "message") obj.type = ev.event; // tolerate named events
            try { onMessage(obj, ev.id); } catch (e) { console.warn("[sse] handler failed", e); }
          }
        });
        const reader = res.body.pipeThrough(new TextDecoderStream()).getReader();
        for (;;) {
          const { done, value } = await reader.read();
          if (done) break;
          bumpIdle();
          parser.feed(value);
        }
      } catch (e) {
        if (closed) break;
      } finally {
        clearTimeout(idleTimer);
      }
      if (closed) break;
      attempt++;
      onState("retrying", attempt);
      const wait = Math.min(maxRetryMs, retryMs * 2 ** Math.min(attempt - 1, 4)) * (0.75 + Math.random() * 0.5);
      await new Promise((r) => setTimeout(r, wait));
    }
    onState("closed");
  }
  run();
  return {
    close() { closed = true; clearTimeout(idleTimer); if (ctl) ctl.abort(); },
    get lastId() { return lastId; },
  };
}
