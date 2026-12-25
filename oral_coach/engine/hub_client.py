"""Client for oral-hub's engine callbacks (stdlib urllib; protocol: docs/protocol.md).

* ``register``  -- POST /api/engine/register   (only ``https://<id>.gradio.live`` URLs)
* ``stage``     -- POST /api/engine/stage      (gpu / deps / weights / warmup / ready ...)
* ``heartbeat`` -- POST /api/engine/heartbeat  (every 20 s; reply may ask the engine to stop)
* ``ingest``    -- POST /api/engine/ingest/session; on failure the JSON goes to the outbox
  directory (``oral-coach/outbox/`` on Drive) for oral-hub to import later.

Auth: auto mode ``Authorization: Bearer <session_token>``; manual mode HMAC headers
(``X-OC-Timestamp`` / ``X-OC-Nonce`` / ``X-OC-Signature``), see
:mod:`oral_coach.engine.auth`. Every call carries ``X-Engine-Id``.
``stage`` / ``heartbeat`` are best-effort (short timeout, never raise): a slow or absent
hub must not stall the engine. Nothing here logs request bodies or tokens.
"""

from __future__ import annotations

import json
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

# One DNS label (may contain "-", not at either end; no dots / nested subdomains). Kept in sync
# with tools/engine_smoke.py and hub/oral_hub/config.py + engine/probe.py (hub branch).
GRADIO_LIVE_RE = re.compile(r"^https://[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.gradio\.live/?$")
# Same stage names as oral-hub's /api/engine/status SSE (docs/hub-api.md); "queue" is hub-only.
STAGES = (
    "gpu",  # VM allocated, engine process started
    "deps",
    "weights",
    "warmup",
    "ready",
    "stopping",
    "stopped",
    "error",
)
PROTOCOL_VERSION = 1
USER_AGENT = "oral-coach-engine/1"

Opener = Callable[[urllib.request.Request, float], tuple[int, bytes]]


class HubError(RuntimeError):
    def __init__(self, message: str, *, status: int | None = None, body: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.status = status
        self.body = body or {}


def is_gradio_live_url(url: str) -> bool:
    return bool(GRADIO_LIVE_RE.fullmatch((url or "").strip()))


def _default_opener(req: urllib.request.Request, timeout: float) -> tuple[int, bytes]:
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310 - https only (validated)
            return int(resp.status), resp.read()
    except urllib.error.HTTPError as exc:
        return int(exc.code), exc.read() if hasattr(exc, "read") else b""


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class HubClient:
    def __init__(
        self,
        base_url: str | None,
        engine_id: str,
        auth: Any,
        *,
        outbox_dir: Path | None = None,
        opener: Opener | None = None,
        timeout: float = 10.0,
        sleep: Callable[[float], None] = time.sleep,
        log: Callable[[str], None] = print,
    ) -> None:
        self.base_url = (base_url or "").rstrip("/") or None
        self.engine_id = engine_id
        self._auth = auth  # BearerAuth / HmacAuth (anything with .headers(method, path, body))
        self.outbox_dir = outbox_dir
        self._open = opener or _default_opener
        self.timeout = timeout
        self._sleep = sleep
        self._log = log
        self._lock = threading.Lock()
        self.last_stage: str | None = None
        self.registered_url: str | None = None
        self.failures = 0

    @property
    def enabled(self) -> bool:
        return self.base_url is not None

    # ------------------------------------------------------------------ http
    def _request(
        self,
        method: str,
        path: str,
        *,
        body: dict[str, Any] | None = None,
        raw: bytes | None = None,
        content_type: str = "application/json",
        query: dict[str, Any] | None = None,
        timeout: float | None = None,
        extra_headers: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        if not self.base_url:
            raise HubError("hub disabled")
        qs = urllib.parse.urlencode({k: v for k, v in (query or {}).items() if v is not None})
        path_q = path + (f"?{qs}" if qs else "")
        if raw is not None:
            data = raw
        elif body is not None:
            data = json.dumps(
                {"protocol": PROTOCOL_VERSION, "engine_id": self.engine_id, "sent_at": utc_now_iso(), **body},
                ensure_ascii=False,
            ).encode("utf-8")
        else:
            data = b""
        headers = {"X-Engine-Id": self.engine_id, "User-Agent": USER_AGENT, **(extra_headers or {})}
        if method != "GET":
            headers["Content-Type"] = content_type
        if self._auth is not None:
            headers.update(self._auth.headers(method, path_q, data))  # HMAC covers path + query + body
        req = urllib.request.Request(self.base_url + path_q, data=data if method != "GET" else None,
                                     method=method, headers=headers)
        try:
            status, resp_raw = self._open(req, timeout or self.timeout)
        except Exception as exc:  # network error: never echo the request
            self.failures += 1
            raise HubError(f"{path}: {type(exc).__name__}") from None
        try:
            parsed = json.loads(resp_raw.decode("utf-8")) if resp_raw else {}
        except ValueError:
            parsed = {}
        if status >= 400:
            self.failures += 1
            raise HubError(f"{path}: HTTP {status}", status=status, body=parsed if isinstance(parsed, dict) else {})
        return parsed if isinstance(parsed, dict) else {}

    def _post(self, path: str, body: dict[str, Any], *, timeout: float | None = None) -> dict[str, Any]:
        return self._request("POST", path, body=body, timeout=timeout)

    def _retry(self, fn: Callable[[], dict[str, Any]], attempts: int, base_delay: float) -> dict[str, Any]:
        last: HubError | None = None
        for i in range(attempts):
            try:
                return fn()
            except HubError as exc:
                last = exc
                if exc.status in (400, 401, 403, 409):
                    break  # bad request / auth / conflict: retrying will not help
                if i + 1 < attempts:
                    self._sleep(base_delay * (2**i))
        raise last if last else HubError("hub call failed")

    # --------------------------------------------------------------- endpoints
    def register(self, engine_url: str, info: dict[str, Any]) -> dict[str, Any]:
        url = (engine_url or "").strip()
        if not is_gradio_live_url(url):
            raise HubError("register: only https://<id>.gradio.live URLs are reported")
        url = url.rstrip("/")
        if not self.enabled:
            self.registered_url = url
            return {"ok": True, "hub": "disabled"}
        resp = self._retry(lambda: self._post("/api/engine/register", {"engine_url": url, **info}), 4, 2.0)
        self.registered_url = url
        return resp

    def stage(self, stage: str, *, progress: float | None = None, message: str = "", detail: dict[str, Any] | None = None) -> bool:
        if stage not in STAGES:
            raise ValueError(f"unknown stage {stage!r}")
        self.last_stage = stage
        line = f"[engine] stage={stage}" + (f" progress={progress:.2f}" if progress is not None else "") + (f" {message}" if message else "")
        self._log(line)
        if not self.enabled:
            return False
        body: dict[str, Any] = {"stage": stage, "message": message[:300], "detail": detail}
        if progress is not None:
            body["progress"] = round(max(0.0, min(1.0, float(progress))), 4)
        try:
            self._post("/api/engine/stage", body, timeout=5.0)
            return True
        except HubError as exc:
            self._log(f"[engine] stage report failed: {exc}")
            return False

    def heartbeat(self, status: dict[str, Any]) -> dict[str, Any]:
        if not self.enabled:
            return {}
        try:
            return self._post("/api/engine/heartbeat", dict(status), timeout=5.0)
        except HubError as exc:
            self._log(f"[engine] heartbeat failed: {exc}")
            return {}

    def ingest_turn(self, turn: dict[str, Any]) -> bool:
        """``POST /api/engine/ingest/turn`` (idempotent on session_id + turn_index). Never raises."""
        if not self.enabled:
            return False
        try:
            self._retry(lambda: self._request("POST", "/api/engine/ingest/turn", body=turn, timeout=5.0), 3, 1.0)
            return True
        except HubError as exc:
            self._log(f"[engine] ingest/turn failed (kept in WAL): {exc}")
            return False

    def ingest_blob(self, data: bytes, *, session_id: str, clip_id: str, kind: str, turn_index: int | None,
                    duration_s: float | None, sha256: str, attempts: int = 4, timeout: float = 15.0) -> bool:
        """``POST /api/engine/ingest/blob?...`` with the raw M4A body. Never raises."""
        if not self.enabled:
            return False
        query = {"session_id": session_id, "clip_id": clip_id, "kind": kind, "turn_index": turn_index,
                 "duration_s": duration_s}
        try:
            self._retry(lambda: self._request("POST", "/api/engine/ingest/blob", raw=data, content_type="audio/mp4",
                                              query=query, timeout=timeout,
                                              extra_headers={"X-Content-SHA256": sha256}), attempts, 1.0)
            return True
        except HubError as exc:
            self._log(f"[engine] ingest/blob failed: {exc}")
            return False

    def ingest_session(self, body: dict[str, Any], *, attempts: int = 3, timeout: float = 30.0) -> dict[str, Any]:
        """``POST /api/engine/ingest/session``. Returns ``{"ok", "missing"?: [...]}``; never raises."""
        if not self.enabled:
            return {"ok": False, "reason": "hub disabled"}
        try:
            resp = self._retry(lambda: self._request("POST", "/api/engine/ingest/session", body=body, timeout=timeout),
                               attempts, 2.0)
            return {"ok": True, "duplicate": bool(resp.get("duplicate"))}
        except HubError as exc:
            missing = exc.body.get("missing") if exc.status == 409 else None
            self._log(f"[engine] ingest/session failed: {exc}")
            return {"ok": False, "missing": list(missing or []), "status": exc.status}

    def context(self, session_id: str, *, limit: int = 3) -> list[dict[str, Any]]:
        """``GET /api/engine/context`` -> targets for the system prompt ([] on any failure)."""
        if not self.enabled:
            return []
        try:
            resp = self._request("GET", "/api/engine/context", query={"session_id": session_id, "limit": limit}, timeout=5.0)
        except HubError as exc:
            self._log(f"[engine] context failed: {exc}")
            return []
        targets = resp.get("targets")
        return [t for t in targets if isinstance(t, dict)] if isinstance(targets, list) else []
