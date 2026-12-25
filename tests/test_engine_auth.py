"""EngineGuard: token check + strict CORS on every route (fake tokens only)."""

from __future__ import annotations

import pytest

fastapi = pytest.importorskip("fastapi")
from fastapi import FastAPI, WebSocket  # noqa: E402
from fastapi.responses import PlainTextResponse, StreamingResponse  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from oral_coach.engine.auth import (  # noqa: E402
    COOKIE_NAME,
    EngineGuard,
    cookie_value,
    install_outermost_middleware,
    make_ticket,
    verify_ticket,
)

TOKEN = "engine-token-for-tests-" + "z" * 20
HUB = "https://oral.example.com"
EVIL = "https://evil.example"


class ReflectAnyOriginCORS:
    """Stand-in for Gradio's CustomCORSMiddleware (reflects any origin when not localhost)."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        origin = dict(scope.get("headers") or []).get(b"origin")
        if scope["type"] != "http" or origin is None:
            await self.app(scope, receive, send)
            return
        if scope["method"] == "OPTIONS":
            await send({"type": "http.response.start", "status": 200,
                        "headers": [(b"access-control-allow-origin", origin), (b"access-control-allow-credentials", b"true")]})
            await send({"type": "http.response.body", "body": b"OK"})
            return

        async def _send(msg):
            if msg["type"] == "http.response.start":
                msg = dict(msg, headers=list(msg.get("headers", [])) + [
                    (b"access-control-allow-origin", origin), (b"access-control-allow-credentials", b"true")])
            await send(msg)

        await self.app(scope, receive, _send)


def inner_cors():
    """Gradio's own CustomCORSMiddleware if gradio is installed (the real risk), else a stand-in."""
    try:
        from gradio.route_utils import CustomCORSMiddleware

        return CustomCORSMiddleware, {"strict_cors": True}
    except Exception:
        return ReflectAnyOriginCORS, {}


def make_app(*, clock=None, expires_at=None, activity=None, auth_required=True, tokens=None, base_url="https://abc123.gradio.live"):
    app = FastAPI()
    cls, kw = inner_cors()
    app.add_middleware(cls, **kw)

    @app.get("/")
    def root():
        return PlainTextResponse("gradio ui")

    @app.get("/gradio_api/info")
    def info():
        return {"api": True}

    @app.get("/gradio_api/startup-events")
    def startup():
        return True

    @app.get("/avatar/api/config")
    def cfg():
        return {"ok": True}

    @app.post("/avatar/coach/webrtc/offer")
    def offer(payload: dict):
        return {"sdp": "answer"}

    @app.get("/avatar/api/events")
    def events():
        def gen():
            yield "retry: 2000\n\n"

        return StreamingResponse(gen(), media_type="text/event-stream")

    client = TestClient(app, base_url=base_url)
    assert client.get("/").status_code == 200  # stack is now built ("app already started")
    opts = dict(token_provider=(lambda: tokens) if tokens is not None else (lambda: TOKEN), allowed_origins=(HUB,), expires_at=expires_at,
                on_activity=activity, auth_required=auth_required)
    if clock is not None:
        opts["clock"] = clock
    install_outermost_middleware(app, EngineGuard, **opts)
    return app, client


def bearer(**extra):
    return {"Authorization": f"Bearer {TOKEN}", **extra}


def test_every_route_requires_the_token() -> None:
    _app, c = make_app()
    for path in ("/", "/gradio_api/info", "/avatar/api/config", "/avatar/api/events"):
        r = c.get(path, follow_redirects=False)
        assert r.status_code == 401, path
        assert r.json()["error"]["code"] == "unauthorized" and r.json()["error"]["message"]
    assert c.post("/avatar/coach/webrtc/offer", json={}).status_code == 401
    assert c.get("/avatar/api/config", headers={"Authorization": "Bearer wrong"}).status_code == 401
    assert c.get("/avatar/api/config", headers=bearer()).json() == {"ok": True}
    assert c.post("/avatar/coach/webrtc/offer", json={"sdp": "x"}, headers=bearer()).json() == {"sdp": "answer"}


def test_health_and_startup_events_exempt() -> None:
    _app, c = make_app()
    assert c.get("/engine/health").json() == {"ok": True}
    assert c.get("/gradio_api/startup-events").status_code == 200


def test_cors_only_for_hub_origin_and_overrides_inner_reflection() -> None:
    _app, c = make_app()
    ok = c.options("/avatar/api/config", headers={"Origin": HUB, "Access-Control-Request-Method": "GET",
                                                   "Access-Control-Request-Headers": "authorization, x-evil"})
    assert ok.status_code == 204
    assert ok.headers["access-control-allow-origin"] == HUB
    assert ok.headers["access-control-allow-headers"] == "authorization, content-type, last-event-id"  # fixed list
    bad = c.options("/avatar/api/config", headers={"Origin": EVIL, "Access-Control-Request-Method": "GET"})
    assert bad.status_code == 403 and "access-control-allow-origin" not in bad.headers

    r = c.get("/avatar/api/config", headers=bearer(Origin=HUB))
    assert r.status_code == 200
    assert r.headers["access-control-allow-origin"] == HUB
    assert "access-control-allow-credentials" not in r.headers  # inner permissive header stripped
    # A foreign origin is refused even with a valid token
    r = c.get("/avatar/api/config", headers=bearer(Origin=EVIL))
    assert r.status_code == 403 and "access-control-allow-origin" not in r.headers
    assert c.get("/avatar/api/config", headers=bearer(Origin="null")).status_code == 403
    # Same-origin requests (pages served by the engine) are fine
    same = c.get("/avatar/api/config", headers=bearer(Origin="https://abc123.gradio.live"))
    assert same.status_code == 200 and "access-control-allow-origin" not in same.headers
    # 401 for the hub origin is readable by the page (CORS headers present)
    denied = c.get("/avatar/api/config", headers={"Origin": HUB})
    assert denied.status_code == 401 and denied.headers["access-control-allow-origin"] == HUB


def test_tickets_are_login_only_one_time_and_expire() -> None:
    now = [1000.0]
    _app, c = make_app(clock=lambda: now[0])
    ticket = make_ticket(TOKEN, scope="login", now=1000.0)
    assert verify_ticket(TOKEN, ticket, scope="login", now=1000.0)
    assert not verify_ticket(TOKEN, ticket, scope="sse", now=1000.0)  # scope is inside the HMAC
    assert not verify_ticket("other-token", ticket, now=1000.0)
    forged = ticket.replace("login.", "sse.", 1)
    assert not verify_ticket(TOKEN, forged, scope="sse", now=1000.0)
    # no query credentials anywhere except /engine/login
    assert c.get(f"/avatar/api/events?ticket={ticket}").status_code == 401
    assert c.get(f"/avatar/api/events?token={TOKEN}").status_code == 401
    r = c.get(f"/engine/login?ticket={ticket}&next=/avatar/", follow_redirects=False)
    assert r.status_code == 303 and r.headers["referrer-policy"] == "no-referrer"
    c2 = TestClient(_app, base_url="https://abc123.gradio.live")
    now[0] = 1003.0  # past the failure slow-down window of the first client? (none yet)
    assert c2.get(f"/engine/login?ticket={ticket}", follow_redirects=False).status_code == 401  # one-time
    late = make_ticket(TOKEN, scope="login", now=1000.0)
    now[0] = 1000.0 + 121
    assert c2.get(f"/engine/login?ticket={late}", follow_redirects=False).status_code == 401  # expired
    assert not verify_ticket(TOKEN, "garbage", now=1000.0)
    assert not verify_ticket(TOKEN, ticket + "错", now=1000.0)
    assert c2.post("/engine/login", data={"token": "错"}).status_code in (401, 429)


def test_cookie_login_flow_and_html_redirect() -> None:
    now = [1000.0]
    _app, c = make_app(clock=lambda: now[0], expires_at=1000.0 + 3600)
    r = c.get("/", headers={"Accept": "text/html"}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"].startswith("/engine/login?next=%2F")
    page = c.get("/engine/login?next=/avatar/")
    assert page.status_code == 200 and 'type="password"' in page.text and TOKEN not in page.text
    assert page.headers["referrer-policy"] == "no-referrer"
    bad = c.post("/engine/login?next=/avatar/", data={"token": "nope"}, follow_redirects=False)
    assert bad.status_code == 401
    now[0] += 3  # global slow-down window
    good = c.post("/engine/login?next=/avatar/", data={"token": TOKEN}, follow_redirects=False)
    assert good.status_code == 303 and good.headers["location"] == "/avatar/"
    set_cookie = good.headers["set-cookie"]
    assert f"{COOKIE_NAME}={cookie_value(TOKEN)}" in set_cookie and "HttpOnly" in set_cookie and "Secure" in set_cookie
    assert "Max-Age=3597" in set_cookie and TOKEN not in set_cookie
    assert c.get("/gradio_api/info").json() == {"api": True}  # cookie now set on the client
    # open redirects blocked: //host, /\host, control characters
    for nxt in ("//evil.example", "/%5Cevil.example", "/%0d%0aSet-Cookie:x", "https://evil.example"):
        c3 = TestClient(_app, base_url="https://abc123.gradio.live")
        t = make_ticket(TOKEN, now=now[0])
        r = c3.get(f"/engine/login?ticket={t}&next={nxt}", follow_redirects=False)
        assert r.status_code == 303 and r.headers["location"] == "/", nxt
    now[0] = 1000.0 + 3601  # expiry ends cookie sessions too
    assert c.get("/gradio_api/info").json()["error"]["code"] == "session_expired"


def test_safe_next() -> None:
    from oral_coach.engine.auth import safe_next

    assert safe_next("/avatar/?a=1") == "/avatar/?a=1"
    for bad in ("", "x", "//e.com", "/\\e.com", "/a\rb", "/a\x7f", "http://e.com"):
        assert safe_next(bad) == "/", bad


def test_login_failures_slow_down_but_never_lock_out() -> None:
    now = [1000.0]
    _app, c = make_app(clock=lambda: now[0])
    assert c.post("/engine/login", data={"token": "x"}, follow_redirects=False).status_code == 401
    r = c.post("/engine/login", data={"token": TOKEN}, follow_redirects=False)
    assert r.status_code == 429 and r.json()["retry_after"] == 2.0
    for _ in range(20):  # many failures spread out: still only a 2 s gap, no long lock-out
        now[0] += 2.1
        assert c.post("/engine/login", data={"token": "x"}, follow_redirects=False).status_code == 401
    now[0] += 2.1
    assert c.post("/engine/login", data={"token": TOKEN}, follow_redirects=False).status_code == 303


def test_activity_is_a_whitelist() -> None:
    hits: list[str] = []
    _app, c = make_app(activity=hits.append)
    c.get("/avatar/api/events", headers=bearer())
    c.get("/avatar/api/config", headers=bearer())  # polling never counts
    c.get("/engine/health")
    assert hits == []
    c.post("/avatar/coach/webrtc/offer", json={"sdp": "x"})  # unauthenticated: no activity
    assert hits == []
    c.post("/avatar/coach/webrtc/offer", json={"sdp": "x"}, headers=bearer())
    assert hits == ["api"]
    from oral_coach.engine.auth import is_active_request

    assert is_active_request("POST", "/avatar/api/engine/keepalive") and is_active_request("POST", "/avatar/api/coach/text")
    assert not is_active_request("GET", "/avatar/api/transcript") and not is_active_request("GET", "/avatar/api/assessments")


def test_websocket_auth_origin_null_and_no_query_tokens() -> None:
    from starlette.websockets import WebSocketDisconnect

    app, c = make_app()

    @app.websocket("/avatar/coach/websocket/offer")
    async def ws(websocket: WebSocket):
        await websocket.accept()
        await websocket.send_text("hi")
        await websocket.close()

    app.middleware_stack = app.build_middleware_stack()
    with pytest.raises(WebSocketDisconnect):
        with c.websocket_connect("/avatar/coach/websocket/offer") as w:
            w.receive_text()
    with pytest.raises(WebSocketDisconnect) as exc:  # Origin: null must close cleanly (4403), not crash
        with c.websocket_connect("/avatar/coach/websocket/offer", headers={"Origin": "null", **bearer()}) as w:
            w.receive_text()
    assert exc.value.code == 4403
    with pytest.raises(WebSocketDisconnect):
        with c.websocket_connect(f"/avatar/coach/websocket/offer?ticket={make_ticket(TOKEN)}") as w:
            w.receive_text()
    with c.websocket_connect("/avatar/coach/websocket/offer", headers=bearer()) as w:
        assert w.receive_text() == "hi"


def test_same_origin_uses_full_origin_when_proxy_rewrites_host() -> None:
    """frpc may send Host: 127.0.0.1 -- the engine's own pages (Origin = share URL) must still work."""
    app = FastAPI()

    @app.post("/avatar/api/coach/text")
    def text(payload: dict):
        return {"ok": True}

    install_outermost_middleware(app, EngineGuard, token_provider=lambda: TOKEN, allowed_origins=(HUB,),
                                 self_origins=lambda: ["https://abc123.gradio.live"])
    c = TestClient(app, base_url="http://127.0.0.1:7860")
    ok = c.post("/avatar/api/coach/text", json={}, headers=bearer(Origin="https://abc123.gradio.live"))
    assert ok.status_code == 200
    # scheme matters: http://abc123.gradio.live is not the engine's origin
    assert c.post("/avatar/api/coach/text", json={}, headers=bearer(Origin="http://abc123.gradio.live")).status_code == 403
    assert c.post("/engine/login", data={"token": TOKEN}, headers={"Origin": "https://abc123.gradio.live"},
                  follow_redirects=False).status_code == 303


def test_outermost_install_removes_the_inner_guard() -> None:
    from starlette.middleware import Middleware

    app = FastAPI(middleware=[Middleware(EngineGuard, token_provider=lambda: TOKEN, allowed_origins=(HUB,))])
    install_outermost_middleware(app, EngineGuard, token_provider=lambda: TOKEN, allowed_origins=(HUB,))
    assert sum(1 for m in app.user_middleware if m.cls is EngineGuard) == 1
    assert app.user_middleware[0].cls is EngineGuard


def test_dev_mode_without_auth_still_enforces_cors() -> None:
    _app, c = make_app(auth_required=False)
    assert c.get("/avatar/api/config").status_code == 200
    assert c.get("/avatar/api/config", headers={"Origin": EVIL}).status_code == 403


def test_real_gradio_app_is_fully_guarded() -> None:
    """Launch a tiny real Gradio app (local only) with the guard like launch_app() does."""
    gr = pytest.importorskip("gradio")
    import httpx
    from starlette.middleware import Middleware

    with gr.Blocks() as demo:
        gr.Markdown("hi")
    opts = dict(token_provider=lambda: TOKEN, allowed_origins=(HUB,), secure_cookie=False)
    demo.launch(prevent_thread_lock=True, share=False, quiet=True, ssr_mode=False,
                app_kwargs={"middleware": [Middleware(EngineGuard, **opts)]})
    try:
        install_outermost_middleware(demo.app, EngineGuard, **opts)
        base = demo.local_url.rstrip("/")
        with httpx.Client(timeout=10) as h:
            assert h.get(base + "/", headers={"Accept": "text/html"}).status_code == 303
            for path in ("/config", "/gradio_api/info", "/gradio_api/queue/data?session_hash=x", "/theme.css"):
                assert h.get(base + path).status_code == 401, path
            assert h.get(base + "/config", headers={"Authorization": f"Bearer {TOKEN}"}).status_code == 200
            pre = h.options(base + "/gradio_api/info", headers={"Origin": EVIL, "Access-Control-Request-Method": "GET"})
            assert pre.status_code == 403 and "access-control-allow-origin" not in pre.headers
            ok = h.get(base + "/config", headers={"Authorization": f"Bearer {TOKEN}", "Origin": HUB})
            assert ok.headers.get("access-control-allow-origin") == HUB
            assert "access-control-allow-credentials" not in ok.headers
            for host in ("abc123.gradio.live", "127.0.0.1"):  # what the share proxy may send as Host
                pre = h.options(base + "/gradio_api/info", headers={
                    "Host": host, "Origin": HUB, "Access-Control-Request-Method": "GET",
                    "Access-Control-Request-Headers": "authorization"})
                assert pre.status_code == 204 and pre.headers["access-control-allow-origin"] == HUB, host
                assert "access-control-allow-credentials" not in pre.headers
                got = h.get(base + "/config", headers={"Host": host, "Origin": HUB, "Authorization": f"Bearer {TOKEN}"})
                assert got.status_code == 200 and got.headers["access-control-allow-origin"] == HUB, host
                evil = h.get(base + "/config", headers={"Host": host, "Origin": EVIL, "Authorization": f"Bearer {TOKEN}"})
                assert evil.status_code == 403 and "access-control-allow-origin" not in evil.headers, host
    finally:
        demo.close()


@pytest.mark.parametrize("base_url", ["https://abc123.gradio.live", "http://127.0.0.1:7860"])
def test_cors_overrides_gradio_for_both_host_cases(base_url: str) -> None:
    """Gradio reflects any Origin when Host is not localhost and rejects foreign Origins when
    the proxy rewrites Host to 127.0.0.1; with our guard outermost both cases behave the same."""
    gr_cors = pytest.importorskip("gradio.route_utils")
    assert hasattr(gr_cors, "CustomCORSMiddleware")
    _app, c = make_app(base_url=base_url)
    pre = c.options("/avatar/coach/webrtc/offer", headers={"Origin": HUB, "Access-Control-Request-Method": "POST",
                                                          "Access-Control-Request-Headers": "authorization, content-type"})
    assert pre.status_code == 204 and pre.headers["access-control-allow-origin"] == HUB
    assert "access-control-allow-credentials" not in pre.headers
    bad = c.options("/avatar/coach/webrtc/offer", headers={"Origin": EVIL, "Access-Control-Request-Method": "POST"})
    assert bad.status_code == 403 and "access-control-allow-origin" not in bad.headers
    r = c.post("/avatar/coach/webrtc/offer", json={"sdp": "x"}, headers=bearer(Origin=HUB))
    assert r.status_code == 200 and r.headers["access-control-allow-origin"] == HUB
    assert "access-control-allow-credentials" not in r.headers
    assert c.post("/avatar/coach/webrtc/offer", json={}, headers=bearer(Origin=EVIL)).status_code == 403


def test_multiple_accepted_tokens() -> None:
    other = "second-client-token-" + "w" * 20
    _app, c = make_app(tokens=[TOKEN, other])
    assert c.get("/avatar/api/config", headers={"Authorization": f"Bearer {other}"}).status_code == 200
    t = make_ticket(other, scope="login")
    assert c.get(f"/engine/login?ticket={t}", follow_redirects=False).status_code == 303
    _app2, c2 = make_app(tokens=[])
    assert c2.get("/avatar/api/config", headers=bearer()).status_code == 401  # no tokens configured -> nothing passes
