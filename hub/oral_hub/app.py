"""FastAPI app factory. Run with ``python -m oral_hub`` (one uvicorn worker, 127.0.0.1 only)."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import threading
import time
from dataclasses import dataclass, field
from typing import Any

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, Response
from starlette.exceptions import HTTPException as StarletteHTTPException

from oral_hub import ingest
from oral_hub.assets import AvatarStore
from oral_hub.catalog import Characters
from oral_hub.config import Settings
from oral_hub.db import Database
from oral_hub.dictionary import Dictionary
from oral_hub.engine.events import Broadcaster
from oral_hub.engine.manager import EngineManager
from oral_hub.engine.probe import EngineHttp
from oral_hub.engine.runner import AutolabRunner, RunnerLike
from oral_hub.outbox import OutboxImporter
from oral_hub.rclone import Rclone
from oral_hub.recordings import Recordings
from oral_hub.passwords import PasswordStore
from oral_hub.security import AuthSessions, LoginRateLimiter, SimpleRateLimiter, csrf_failure
from oral_hub.util import ApiError
from oral_hub.webapp import WebappFiles

log = logging.getLogger("oral_hub")

# Engine → hub callbacks authenticate with Bearer / HMAC (no cookie), so no CSRF check.
CALLBACK_PATHS = frozenset({
    "/api/engine/register", "/api/engine/stage", "/api/engine/heartbeat", "/api/engine/ingest/turn",
    "/api/engine/ingest/blob", "/api/engine/ingest/session", "/api/engine/context",
})
UNSAFE_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})


@dataclass
class Hub:
    settings: Settings
    db: Database
    auth: AuthSessions
    password: PasswordStore
    setup_limiter: LoginRateLimiter
    login_limiter: LoginRateLimiter
    manual_limiter: SimpleRateLimiter
    events: Broadcaster
    engine: EngineManager
    rclone: Rclone
    outbox: OutboxImporter
    recordings: Recordings
    avatars: AvatarStore
    dictionary: Dictionary
    characters: Characters
    webapp: WebappFiles
    credential_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    extra: dict[str, Any] = field(default_factory=dict)


class SecurityMiddleware:
    """Pure ASGI: CSRF checks for cookie-authenticated writes + default security headers."""

    def __init__(self, app: Any, settings: Settings) -> None:
        self.app = app
        self.s = settings

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        path: str = scope.get("path", "")
        method: str = scope.get("method", "GET")
        if method in UNSAFE_METHODS and path.startswith("/api/") and path not in CALLBACK_PATHS:
            headers = {k.decode("latin-1").lower(): v.decode("latin-1") for k, v in scope.get("headers", [])}
            why = csrf_failure(self.s, headers)
            if why:
                resp = JSONResponse({"error": {"code": "csrf_failed", "message": "请求来源校验失败", "check": why}},
                                    status_code=403)
                await self._send_with_headers(resp, scope, receive, send, path)
                return
        await self.app(scope, receive, lambda m: self._wrap(m, send, path))

    async def _send_with_headers(self, resp: Any, scope: Any, receive: Any, send: Any, path: str) -> None:
        await resp(scope, receive, lambda m: self._wrap(m, send, path))

    async def _wrap(self, message: dict[str, Any], send: Any, path: str) -> None:
        if message["type"] == "http.response.start":
            headers = list(message.get("headers", []))
            names = {k.lower() for k, _ in headers}
            add = [(b"x-content-type-options", b"nosniff"), (b"referrer-policy", b"no-referrer"),
                   (b"x-frame-options", b"DENY")]
            if path.startswith("/api/") and b"cache-control" not in names:
                add.append((b"cache-control", b"no-store"))
            ctype = next((v for k, v in headers if k.lower() == b"content-type"), b"")
            if ctype.startswith(b"text/html") and b"content-security-policy" not in names:
                add.append((b"content-security-policy", self.s.csp.encode("latin-1")))
            headers += [(k, v) for k, v in add if k not in names]
            message = {**message, "headers": headers}
        await send(message)


SETUP_OPEN_PATHS = frozenset({"/setup", "/setup/account.js", "/healthz", "/api/setup", "/api/setup/status"})
SETUP_SHELL_PAGES = frozenset({"/", "/index.html"})


class SetupGate:
    """While no passphrase exists, only the setup page / API, the health check and the public PWA
    shell are reachable. ``/setup`` (and ``/``) serve the PWA's index.html, which shows its own
    setup page; every other ``/api/*`` answers ``503 setup_required``; other pages ``303 → /setup``.
    The shell is public anyway (no private data in it), so letting it through leaks nothing; the
    avatar packs / Cubism Core stay behind ``/api/*`` and the login."""

    def __init__(self, app: Any, hub: "Hub") -> None:
        self.app = app
        self.hub = hub

    def _shell_file(self, path: str) -> bool:
        rel = path.lstrip("/")
        return bool(rel) and "." in rel.rsplit("/", 1)[-1] and self.hub.webapp.file(rel) is not None

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope["type"] != "http" or not self.hub.password.setup_required or scope.get("path") in SETUP_OPEN_PATHS:
            await self.app(scope, receive, send)
            return
        path = scope.get("path", "")
        is_page = not path.startswith("/api/") and scope.get("method") in ("GET", "HEAD")
        if is_page and ((path in SETUP_SHELL_PAGES and self.hub.webapp.has_index) or self._shell_file(path)):
            await self.app(scope, receive, send)
            return
        if is_page:
            resp: Any = Response(status_code=303, headers={"Location": "/setup", "Cache-Control": "no-store"})
        else:
            resp = JSONResponse({"error": {"code": "setup_required", "message": "还没有设置口令，请先打开 /setup"}},
                                status_code=503, headers={"Cache-Control": "no-store"})
        await resp(scope, receive, send)


def build_hub(settings: Settings, *, runner: RunnerLike | None | str = "auto", rclone: Rclone | None = None,
              http: EngineHttp | None = None, clock: Any = time.time, inline: bool = False) -> Hub:
    db = Database(settings.db_path)
    db.migrate()
    for d in (settings.audio_dir, settings.assets_dir, settings.tmp_dir):
        d.mkdir(parents=True, exist_ok=True)
    rc = rclone or Rclone(settings.rclone_bin)
    events = Broadcaster()
    if runner == "auto":
        runner = None
        if settings.engine_auto:
            try:
                runner = AutolabRunner(settings.autolab_src)
            except Exception as exc:  # noqa: BLE001 - hub still works without auto start
                log.warning("colab-autolab unavailable (%s): engine auto start disabled", type(exc).__name__)
    engine = EngineManager(settings, db, events, runner=runner, rclone=rc, http=http, clock=clock,  # type: ignore[arg-type]
                           inline=inline)
    outbox = OutboxImporter(settings, db, rc, events)
    engine.outbox = outbox
    password = PasswordStore(settings.password_hash, db, settings.setup_code_path, clock=clock)
    password.ensure_setup_code()  # no-op unless the hub has no passphrase yet
    webapp = WebappFiles(settings.webapp_dir)
    if not webapp.has_index:
        log.warning("no frontend build in %s (run `npm run dist` in webapp/ or set ORAL_HUB_WEBAPP_DIR); "
                    "pages answer 404 and /setup falls back to the hub's minimal page", settings.webapp_dir)
    return Hub(
        settings=settings, db=db, auth=AuthSessions(db), password=password,
        setup_limiter=LoginRateLimiter(global_max=20, global_lock_s=900), login_limiter=LoginRateLimiter(), manual_limiter=SimpleRateLimiter(10, 60), events=events, engine=engine,
        rclone=rc, outbox=outbox, recordings=Recordings(settings, db, rc), avatars=AvatarStore(settings),
        dictionary=Dictionary(settings.ecdict_path), characters=Characters(settings.repo_dir),
        webapp=webapp,
    )


class Background:
    """Keep the 10 s watchdog independent of slow Drive maintenance."""

    def __init__(self, hub: Hub) -> None:
        self.hub = hub
        self._stop = threading.Event()
        self._threads: list[threading.Thread] = []
        self._last: dict[str, float] = {}

    def start(self) -> None:
        for fn in (self._watchdog, self._maintenance):
            thread = threading.Thread(target=fn, name="oral-hub" + fn.__name__, daemon=True)
            self._threads.append(thread)
            thread.start()

    def stop(self) -> None:
        self._stop.set()
        deadline = time.monotonic() + 10
        for thread in self._threads:
            thread.join(timeout=max(0, deadline - time.monotonic()))

    def _every(self, name: str, period: float, first_delay: float = 0.0) -> bool:
        now = time.monotonic()
        last = self._last.get(name)
        if last is None:
            self._last[name] = now - period + first_delay
            return first_delay <= 0
        if now - last >= period:
            self._last[name] = now
            return True
        return False

    def run_once(self) -> None:
        h = self.hub
        jobs = [
            ("partials", 120, 60, lambda: ingest.close_stale_partials(h.db, h.settings.tz)),
            ("auth_purge", 3600, 300, h.auth.purge_expired),
            ("archive", 6 * 3600, 600, h.recordings.archive),
            ("evict", 24 * 3600, 900, h.recordings.evict_local),
            ("drive_del", 1800, 700, h.recordings.process_drive_deletions),
            ("setup_code", 600, 600, h.password.ensure_setup_code),
        ]
        for name, period, delay, fn in jobs:
            if self._every(name, period, delay):
                try:
                    fn()
                except Exception:  # noqa: BLE001
                    log.exception("background job %s failed", name)

    def _watchdog(self) -> None:
        try:
            self.hub.engine.reconcile_on_startup()
        except Exception:  # noqa: BLE001
            log.exception("startup reconcile failed")
        while not self._stop.is_set():
            try:
                self.hub.engine.tick()
            except Exception:  # noqa: BLE001
                log.exception("engine watchdog failed")
            self._stop.wait(10.0)

    def _maintenance(self) -> None:
        while not self._stop.wait(5.0):
            self.run_once()


def create_app(settings: Settings | None = None, *, hub: Hub | None = None) -> FastAPI:
    settings = settings or (hub.settings if hub else Settings.from_env())
    hub = hub or build_hub(settings)
    background = Background(hub)

    @contextlib.asynccontextmanager
    async def lifespan(app: FastAPI):  # type: ignore[no-untyped-def]
        hub.events.bind(asyncio.get_running_loop())
        if settings.background:
            background.start()
        try:
            yield
        finally:
            background.stop()
            hub.engine.join_background(2.0)
            hub.db.close()

    app = FastAPI(title="oral-hub", version="0.4.0", lifespan=lifespan, docs_url=None, redoc_url=None,
                  openapi_url=None)
    app.state.hub = hub
    app.state.background = background

    @app.exception_handler(ApiError)
    async def _api_error(request: Request, exc: ApiError) -> JSONResponse:
        return JSONResponse(exc.body(), status_code=exc.status, headers=exc.headers or None)

    @app.exception_handler(RequestValidationError)
    async def _validation(request: Request, exc: RequestValidationError) -> JSONResponse:
        return JSONResponse({"error": {"code": "invalid_request", "message": "请求格式不对"}}, status_code=400)

    @app.exception_handler(StarletteHTTPException)
    async def _http(request: Request, exc: StarletteHTTPException) -> JSONResponse:
        code = {404: "not_found", 405: "method_not_allowed"}.get(exc.status_code, "error")
        return JSONResponse({"error": {"code": code, "message": str(exc.detail)}}, status_code=exc.status_code)

    from oral_hub.routes import callbacks, data, engine, web

    app.include_router(callbacks.router)
    app.include_router(engine.router)
    app.include_router(data.public)
    app.include_router(data.router)
    app.include_router(web.router)  # last: static files + SPA fallback
    app.add_middleware(SetupGate, hub=hub)
    app.add_middleware(SecurityMiddleware, settings=settings)  # outermost: headers + CSRF for everything
    return app
