"""Engine access control: token check + strict CORS for *every* route (pure ASGI).

Protected: the whole Gradio FastAPI app the share link proxies -- ``/avatar/*`` (REST,
SSE, ``coach|duplex/webrtc/offer``, websocket offers), Gradio's own UI (``/``, ``/config``,
``/gradio_api/*``...) and ``/engine/*``. Exceptions: CORS preflight, ``GET /engine/health``,
``GET /gradio_api/startup-events`` (Gradio calls it once from localhost) and ``/engine/login``.

Credentials (constant-time compares):

1. ``Authorization: Bearer <client token>`` -- the v4 PWA (SSE is read with ``fetch()`` +
   ``ReadableStream``; tokens never go into URLs).
2. ``oc_engine`` cookie -- same-origin pages served by the engine itself (classic Gradio
   UI, legacy ``/avatar/``) after ``/engine/login``.
3. ``/engine/login?ticket=`` -- one-time ticket bound to the ``login`` purpose (minted by
   ``POST /avatar/api/engine/login-ticket`` or the notebook). No other path accepts tickets.

CORS: only the configured origins get ``Access-Control-Allow-Origin``; any other Origin
(including ``null``) is refused. Same-origin is decided on the full ``scheme://host[:port]``
against the engine's own origins (share URL + local URL), so a proxy rewriting ``Host`` to
``127.0.0.1`` does not break the engine's own pages. The guard must be the *outermost*
layer: Gradio's ``CustomCORSMiddleware`` reflects any origin when the host is not
localhost, so we answer preflights ourselves and replace whatever CORS headers inner
layers set (:func:`install_outermost_middleware`).

Activity for the idle timer is a **whitelist** (:data:`ACTIVE_ROUTES`): polling endpoints
can never keep an idle engine alive. Protocol: docs/protocol.md §9-§10.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import html
import json
import secrets
import threading
import time
from typing import Any, Awaitable, Callable, Iterable
from urllib.parse import parse_qs, quote

COOKIE_NAME = "oc_engine"
LOGIN_TICKET_TTL_S = 120
HEALTH_PATH = "/engine/health"
LOGIN_PATH = "/engine/login"
ALLOW_HEADERS = b"authorization, content-type, last-event-id"
ERROR_MESSAGES = {
    "unauthorized": "缺少或错误的引擎令牌",
    "session_expired": "本次引擎令牌已过期",
    "origin_not_allowed": "不允许的来源",
    "method_not_allowed": "不支持的方法",
    "too_many_attempts": "尝试太频繁，请稍后再试",
}
EXEMPT_PATHS = ("/gradio_api/startup-events",)
# (method, path prefix) pairs that count as user activity (docs/protocol.md §10).
ACTIVE_ROUTES: tuple[tuple[str, str], ...] = (
    ("POST", "/avatar/api/coach/"),
    ("POST", "/avatar/api/help"),
    ("POST", "/avatar/api/assess"),
    ("POST", "/avatar/api/tts"),
    ("POST", "/avatar/api/translate"),
    ("POST", "/avatar/api/session/start"),
    ("POST", "/avatar/api/engine/keepalive"),
    ("POST", "/avatar/coach/webrtc/offer"),
    ("POST", "/avatar/duplex/webrtc/offer"),
)
_CORS_PREFIX = b"access-control-"
# Distinct Host headers seen (max 8) -- lets the Colab smoke test check what the share proxy sends.
SEEN_HOSTS: list[str] = []
_LOGIN_FAILURE_GAP_S = 2.0
_NO_REFERRER = (b"referrer-policy", b"no-referrer")


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def derive_key(secret: str, purpose: str, engine_id: str) -> str:
    """Purpose-bound key: base64url(HMAC-SHA256(secret, "oral-coach/<purpose>/v1|<engine_id>"))."""
    msg = f"oral-coach/{purpose}/v1|{engine_id}".encode("utf-8")
    return _b64(hmac.new(secret.encode("utf-8"), msg, hashlib.sha256).digest())


def is_active_request(method: str, path: str) -> bool:
    return any(method == m and path.startswith(p) for m, p in ACTIVE_ROUTES)


# --------------------------------------------------------------------------- hub callbacks


class BearerAuth:
    """Engine -> hub callbacks in auto mode: ``Authorization: Bearer <session_token>``."""

    def __init__(self, token: str) -> None:
        self._token = token

    def headers(self, method: str, path: str, body: bytes) -> dict[str, str]:
        return {"Authorization": f"Bearer {self._token}"}

    def __repr__(self) -> str:
        return "BearerAuth(***)"


def hmac_signature(secret: str, timestamp: str, nonce: str, method: str, path_with_query: str, body: bytes) -> str:
    """``hex(HMAC-SHA256(secret, ts \\n nonce \\n METHOD \\n path[?query] \\n sha256_hex(body)))``."""
    msg = "\n".join([timestamp, nonce, method.upper(), path_with_query, hashlib.sha256(body).hexdigest()])
    return hmac.new(secret.encode("utf-8"), msg.encode("utf-8"), hashlib.sha256).hexdigest()


class HmacAuth:
    """Engine -> hub callbacks in manual mode: the shared secret signs, never travels.

    ``path`` passed to :meth:`headers` must include the query string (``/x?a=1``).
    """

    def __init__(self, secret: str, engine_id: str, *, clock: Callable[[], float] = time.time) -> None:
        self._secret = secret
        self.engine_id = engine_id
        self._clock = clock

    def headers(self, method: str, path: str, body: bytes) -> dict[str, str]:
        ts = str(int(self._clock()))
        nonce = secrets.token_hex(12)
        return {
            "X-OC-Timestamp": ts,
            "X-OC-Nonce": nonce,
            "X-OC-Signature": hmac_signature(self._secret, ts, nonce, method, path, body),
        }

    def __repr__(self) -> str:
        return "HmacAuth(***)"


def verify_hmac_headers(
    secret: str,
    headers: dict[str, str],
    method: str,
    path_with_query: str,
    body: bytes,
    *,
    now: float | None = None,
    window_s: float = 300.0,
    seen_nonces: set[str] | None = None,
) -> bool:
    """Reference check for oral-hub (±5 min window; hub keeps nonces in SQLite)."""
    h = {k.lower(): v for k, v in headers.items()}
    ts, nonce, sig = h.get("x-oc-timestamp", ""), h.get("x-oc-nonce", ""), h.get("x-oc-signature", "")
    try:
        t = int(ts)
    except ValueError:
        return False
    if abs((time.time() if now is None else now) - t) > window_s or not nonce:
        return False
    if seen_nonces is not None and nonce in seen_nonces:
        return False
    ok = sig.isascii() and hmac.compare_digest(hmac_signature(secret, ts, nonce, method, path_with_query, body), sig)
    if ok and seen_nonces is not None:
        seen_nonces.add(nonce)
    return ok


# --------------------------------------------------------------------------- tickets / cookie


def make_ticket(client_token: str, *, scope: str = "login", ttl: float = LOGIN_TICKET_TTL_S, now: float | None = None) -> str:
    """``<scope>.<exp>.<nonce>.<sig>``; the scope is inside the HMAC, so it cannot be reused elsewhere."""
    exp = int((time.time() if now is None else now) + ttl)
    nonce = secrets.token_hex(6)
    sig = hmac.new(client_token.encode(), f"ticket|{scope}|{exp}|{nonce}".encode(), hashlib.sha256).digest()
    return f"{scope}.{exp}.{nonce}.{_b64(sig)[:32]}"


def parse_ticket(client_token: str, ticket: str, *, scope: str, now: float | None = None) -> tuple[str, int] | None:
    """``(nonce, exp)`` if ``ticket`` is valid for ``scope``, else ``None``."""
    try:
        t_scope, exp_s, nonce, sig = ticket.split(".", 3)
        exp = int(exp_s)
    except (ValueError, AttributeError):
        return None
    if not ticket.isascii() or t_scope != scope or exp < (time.time() if now is None else now):
        return None
    expected = _b64(hmac.new(client_token.encode(), f"ticket|{t_scope}|{exp}|{nonce}".encode(), hashlib.sha256).digest())[:32]
    return (nonce, exp) if hmac.compare_digest(expected, sig) else None


def verify_ticket(client_token: str, ticket: str, *, scope: str = "login", now: float | None = None) -> bool:
    return parse_ticket(client_token, ticket, scope=scope, now=now) is not None


def cookie_value(client_token: str) -> str:
    return _b64(hmac.new(client_token.encode(), b"cookie|v1", hashlib.sha256).digest())


def error_body(code: str, message: str | None = None) -> dict[str, Any]:
    """Error format shared with oral-hub: ``{"error": {"code", "message"}}``."""
    return {"error": {"code": code, "message": message or ERROR_MESSAGES.get(code, code)}}


def normalize_origin(value: str) -> str:
    """``scheme://host[:port]`` lower-cased, default ports dropped."""
    v = (value or "").strip().rstrip("/").lower()
    if "://" not in v:
        return v
    scheme, rest = v.split("://", 1)
    host = rest.split("/", 1)[0]
    if (scheme == "https" and host.endswith(":443")) or (scheme == "http" and host.endswith(":80")):
        host = host.rsplit(":", 1)[0]
    return f"{scheme}://{host}"


def safe_next(value: str) -> str:
    """Only same-site absolute paths: '/x' yes; '//x', '/\\x', control chars, 'http:' no."""
    if not value or not value.startswith("/") or value.startswith("//"):
        return "/"
    if "\\" in value or any(ord(c) < 32 or ord(c) == 127 for c in value):
        return "/"
    return value


class EngineGuard:
    """ASGI middleware: auth + CORS + activity tracking (see module docstring)."""

    def __init__(
        self,
        app: Any,
        *,
        token_provider: Callable[[], Any],
        allowed_origins: tuple[str, ...],
        auth_required: bool = True,
        expires_at: float | None = None,
        on_activity: Callable[[str], None] | None = None,
        secure_cookie: bool = True,
        self_origins: Callable[[], Iterable[str]] | None = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.app = app
        self.token_provider = token_provider
        self.allowed = tuple(normalize_origin(o) for o in allowed_origins)
        self.auth_required = auth_required
        self.expires_at = expires_at
        self.on_activity = on_activity
        self.secure_cookie = secure_cookie
        self.self_origins = self_origins
        self.clock = clock
        self._lock = threading.Lock()
        self._used_tickets: dict[str, int] = {}
        self._last_login_failure = -1e9

    # ----------------------------------------------------------------- helpers
    def _origin_allowed(self, origin: str) -> bool:
        o = normalize_origin(origin)
        if o in self.allowed:
            return True
        for a in self.allowed:  # dev: http://localhost / http://127.0.0.1 on any port
            if a in ("http://localhost", "http://127.0.0.1") and (o == a or o.startswith(a + ":")):
                return True
        return False

    def _same_origin(self, scope: dict[str, Any], origin: str, host: str) -> bool:
        o = normalize_origin(origin)
        own = {normalize_origin(f"{scope.get('scheme', 'http')}://{host}")} if host else set()
        if self.self_origins is not None:
            try:
                own |= {normalize_origin(x) for x in self.self_origins() if x}
            except Exception:
                pass
        return o in own

    @staticmethod
    def _headers(scope: dict[str, Any]) -> dict[str, str]:
        out: dict[str, str] = {}
        for k, v in scope.get("headers") or []:
            out[k.decode("latin-1").lower()] = v.decode("latin-1")
        return out

    def _expired(self) -> bool:
        return self.expires_at is not None and self.clock() > self.expires_at

    def _tokens(self) -> list[str]:
        value = self.token_provider()
        if not value:
            return []
        if isinstance(value, str):
            return [value]
        return [v for v in value if v]

    def _authenticated(self, headers: dict[str, str]) -> bool:
        tokens = self._tokens()
        if not tokens:
            return False
        auth = headers.get("authorization", "")
        if auth.lower().startswith("bearer "):
            given = auth[7:].strip()
            if given.isascii() and any(hmac.compare_digest(given, t) for t in tokens):
                return True
        cookie = headers.get("cookie", "")
        if cookie:
            wanted = [cookie_value(t) for t in tokens]
            for part in cookie.split(";"):
                name, _, value = part.strip().partition("=")
                if name == COOKIE_NAME and value.isascii() and any(hmac.compare_digest(value, w) for w in wanted):
                    return True
        return False

    def _cors_headers(self, origin: str | None) -> list[tuple[bytes, bytes]]:
        if origin and self._origin_allowed(origin):
            return [
                (b"access-control-allow-origin", origin.encode("latin-1")),
                (b"access-control-expose-headers", b"content-type"),
                (b"vary", b"Origin"),
            ]
        return []

    async def _send_json(self, send: Callable[..., Awaitable[None]], status: int, body: dict[str, Any],
                         origin: str | None, extra: list[tuple[bytes, bytes]] | None = None) -> None:
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        headers = [(b"content-type", b"application/json; charset=utf-8"), (b"content-length", str(len(data)).encode()),
                   (b"cache-control", b"no-store")]
        headers += self._cors_headers(origin) + (extra or [])
        await send({"type": "http.response.start", "status": status, "headers": headers})
        await send({"type": "http.response.body", "body": data})

    # ------------------------------------------------------------------- ASGI
    async def __call__(self, scope: dict[str, Any], receive: Callable[..., Any], send: Callable[..., Any]) -> None:
        if scope["type"] not in ("http", "websocket"):
            await self.app(scope, receive, send)
            return
        path = scope.get("path") or "/"
        method = scope.get("method", "GET")
        headers = self._headers(scope)
        origin = headers.get("origin")
        host = headers.get("host", "")
        is_ws = scope["type"] == "websocket"
        if host and host not in SEEN_HOSTS and len(SEEN_HOSTS) < 8:
            SEEN_HOSTS.append(host)

        if not is_ws and method == "OPTIONS" and "access-control-request-method" in headers:
            await self._preflight(send, origin)
            return
        if origin is not None and not self._same_origin(scope, origin, host) and not self._origin_allowed(origin):
            # foreign Origin -- including "null" (sandboxed iframes, file://)
            if is_ws:
                await send({"type": "websocket.close", "code": 4403})
                return
            await self._send_json(send, 403, error_body("origin_not_allowed"), None)
            return

        if not is_ws and path in EXEMPT_PATHS:
            await self.app(scope, receive, send)
            return
        if not is_ws and path == HEALTH_PATH and method in ("GET", "HEAD"):
            await self._send_json(send, 200, {"ok": True}, origin)
            return
        if not is_ws and path == LOGIN_PATH:
            await self._login(scope, receive, send, origin)
            return

        if self.auth_required:
            if self._expired():
                await self._deny(scope, send, origin, 401, "session_expired")
                return
            if not self._authenticated(headers):
                await self._deny(scope, send, origin, 401, "unauthorized")
                return

        if self.on_activity is not None and not is_ws and is_active_request(method, path):
            try:
                self.on_activity("api")
            except Exception:
                pass

        if is_ws:
            await self.app(scope, receive, send)
            return
        cors = self._cors_headers(origin)

        async def _send(message: dict[str, Any]) -> None:
            if message["type"] == "http.response.start":
                hdrs = [(k, v) for k, v in message.get("headers", []) if not k.lower().startswith(_CORS_PREFIX)
                        and not (cors and k.lower() == b"vary" and v.lower() == b"origin")]
                message = dict(message, headers=hdrs + cors)
            await send(message)

        await self.app(scope, receive, _send)

    async def _deny(self, scope: dict[str, Any], send: Callable[..., Any], origin: str | None, status: int, error: str) -> None:
        if scope["type"] == "websocket":
            await send({"type": "websocket.close", "code": 4401})
            return
        path = scope.get("path") or "/"
        headers = self._headers(scope)
        wants_html = "text/html" in headers.get("accept", "") and scope.get("method") == "GET" and origin is None
        if wants_html and error == "unauthorized":
            target = path + ("?" + scope["query_string"].decode("latin-1") if scope.get("query_string") else "")
            location = f"{LOGIN_PATH}?next={quote(target, safe='')}"
            await send({"type": "http.response.start", "status": 303,
                        "headers": [(b"location", location.encode("latin-1")), (b"cache-control", b"no-store"),
                                    _NO_REFERRER]})
            await send({"type": "http.response.body", "body": b""})
            return
        await self._send_json(send, status, error_body(error), origin)

    async def _preflight(self, send: Callable[..., Any], origin: str | None) -> None:
        if not origin or not self._origin_allowed(origin):
            await send({"type": "http.response.start", "status": 403, "headers": [(b"content-length", b"0")]})
            await send({"type": "http.response.body", "body": b""})
            return
        hdrs = [
            (b"access-control-allow-origin", origin.encode("latin-1")),
            (b"access-control-allow-methods", b"GET, POST, OPTIONS"),
            (b"access-control-allow-headers", ALLOW_HEADERS),
            (b"access-control-max-age", b"600"),
            (b"vary", b"Origin"),
            (b"content-length", b"0"),
        ]
        await send({"type": "http.response.start", "status": 204, "headers": hdrs})
        await send({"type": "http.response.body", "body": b""})

    # ------------------------------------------------------------------ login
    def _consume_ticket(self, ticket: str) -> str:
        """Token whose one-time ``login`` ticket this is ('' if invalid / already used)."""
        now = self.clock()
        for token in self._tokens():
            parsed = parse_ticket(token, ticket, scope="login", now=now)
            if parsed is None:
                continue
            nonce, exp = parsed
            with self._lock:
                self._used_tickets = {n: e for n, e in self._used_tickets.items() if e >= now}
                if nonce in self._used_tickets:
                    return ""
                self._used_tickets[nonce] = exp
            return token
        return ""

    async def _login(self, scope: dict[str, Any], receive: Callable[..., Any], send: Callable[..., Any],
                     origin: str | None) -> None:
        """Cookie login for the engine-served pages (classic Gradio UI, legacy /avatar/)."""
        qs = parse_qs((scope.get("query_string") or b"").decode("latin-1"))
        nxt = safe_next((qs.get("next") or ["/"])[0])
        method = scope.get("method")
        token = ""
        if method == "GET":
            ticket = (qs.get("ticket") or [""])[0]
            if not ticket:
                await self._login_page(send, nxt, "")
                return
            token = self._consume_ticket(ticket)
        elif method == "POST":
            if self.clock() - self._last_login_failure < _LOGIN_FAILURE_GAP_S:
                # global slow-down (frpc hides client IPs): never a long lock-out
                await self._send_json(send, 429, dict(error_body("too_many_attempts"), retry_after=_LOGIN_FAILURE_GAP_S),
                                      origin, [_NO_REFERRER])
                return
            body = b""
            while True:
                msg = await receive()
                body += msg.get("body", b"")
                if not msg.get("more_body") or len(body) > 8192:
                    break
            form = parse_qs(body.decode("utf-8", "replace"))
            given = (form.get("token") or [""])[0].strip()
            token = next((t for t in self._tokens() if given and given.isascii() and hmac.compare_digest(given, t)), "")
        else:
            await self._send_json(send, 405, error_body("method_not_allowed"), origin)
            return
        if not token or self._expired():
            self._last_login_failure = self.clock()
            await self._login_page(send, nxt, "令牌无效、已用过或已过期", status=401)
            return
        max_age = 3 * 3600
        if self.expires_at is not None:
            max_age = max(60, int(self.expires_at - self.clock()))
        cookie = f"{COOKIE_NAME}={cookie_value(token)}; Path=/; HttpOnly; SameSite=Lax; Max-Age={max_age}"
        if self.secure_cookie:
            cookie += "; Secure"
        await send({"type": "http.response.start", "status": 303, "headers": [
            (b"location", nxt.encode("latin-1")), (b"set-cookie", cookie.encode("latin-1")),
            (b"cache-control", b"no-store"), _NO_REFERRER]})
        await send({"type": "http.response.body", "body": b""})

    async def _login_page(self, send: Callable[..., Any], nxt: str, error: str, status: int = 200) -> None:
        page = f"""<!doctype html><html lang="zh"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>oral-coach 引擎</title></head>
<body style="font-family:system-ui;max-width:420px;margin:12vh auto;padding:0 16px">
<h3>oral-coach 引擎访问</h3><p style="color:#666">请从 oral.example.com 打开；手动调试时粘贴引擎令牌。</p>
{f'<p style="color:#c00">{html.escape(error)}</p>' if error else ''}
<form method="post" action="{LOGIN_PATH}?next={quote(nxt, safe='')}">
<input name="token" type="password" autocomplete="off" style="width:100%;padding:8px" placeholder="client token">
<button style="margin-top:12px;padding:8px 16px">进入</button></form></body></html>"""
        data = page.encode("utf-8")
        await send({"type": "http.response.start", "status": status, "headers": [
            (b"content-type", b"text/html; charset=utf-8"), (b"content-length", str(len(data)).encode()),
            (b"cache-control", b"no-store"), (b"x-frame-options", b"DENY"), _NO_REFERRER]})
        await send({"type": "http.response.body", "body": data})


def install_outermost_middleware(app: Any, middleware_cls: type, **options: Any) -> None:
    """Make ``middleware_cls`` the single outermost middleware, even after the app served requests.

    Starlette refuses ``add_middleware`` once the stack is built (Gradio's ``launch()`` already
    hit ``/gradio_api/startup-events``). Any earlier copy (the temporary guard passed to Gradio's
    constructor) is removed, the guard is inserted at ``user_middleware[0]`` (= outermost) and
    the stack rebuilt; requests in flight finish on the old stack.
    """
    from starlette.middleware import Middleware

    app.user_middleware[:] = [m for m in app.user_middleware if getattr(m, "cls", None) is not middleware_cls]
    app.user_middleware.insert(0, Middleware(middleware_cls, **options))
    app.middleware_stack = app.build_middleware_stack()
