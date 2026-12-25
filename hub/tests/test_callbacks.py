"""Engine → hub callback auth: Bearer, HMAC (window, nonce replay, signed query), register probe."""

from __future__ import annotations

import json
import secrets
from typing import Any

from fastapi.testclient import TestClient

from oral_hub.engine.manager import derive_client_token, hmac_signature
from tests.conftest import TEST_SHARED_SECRET, Clock, EngineStub, FakeRunner
from tests.test_engine import _env

MANUAL_ID = "01JF8Z6Q3W8K2M5N7P9R1T3V5X"


def signed(clock: Clock, method: str, path_with_query: str, body: bytes, *, secret: str = TEST_SHARED_SECRET,
           nonce: str | None = None, ts: int | None = None, engine_id: str = MANUAL_ID) -> dict[str, str]:
    t = str(int(clock()) if ts is None else ts)
    n = nonce or secrets.token_hex(12)
    return {"X-OC-Timestamp": t, "X-OC-Nonce": n, "X-Engine-Id": engine_id, "Content-Type": "application/json",
            "X-OC-Signature": hmac_signature(secret, t, n, method, path_with_query, body)}


def post_signed(client: TestClient, clock: Clock, path: str, data: dict[str, Any], **kw: Any):  # type: ignore[no-untyped-def]
    body = json.dumps({"protocol": 1, "engine_id": MANUAL_ID, **data}).encode()
    return client.post(path, content=body, headers=signed(clock, "POST", path, body, **kw))


def test_reference_signature_matches_engine_implementation() -> None:
    """Same algorithm as oral_coach/engine/auth.py (docs/protocol.md §2) incl. the query string."""
    import hashlib
    import hmac

    body = b'{"a":1}'
    msg = "\n".join(["1700000000", "abcd" * 6, "GET", "/api/engine/context?session_id=X&limit=3",
                     hashlib.sha256(body).hexdigest()])
    expected = hmac.new(b"k" * 32, msg.encode(), hashlib.sha256).hexdigest()
    assert hmac_signature("k" * 32, "1700000000", "abcd" * 6, "get", "/api/engine/context?session_id=X&limit=3",
                          body) == expected
    # client token derivation (manual mode)
    import base64
    d = hmac.new(b"s" * 32, b"oral-coach/client/v1|E1", hashlib.sha256).digest()
    assert derive_client_token("s" * 32, "E1") == base64.urlsafe_b64encode(d).rstrip(b"=").decode()


def test_hmac_manual_flow_replay_and_window(client: TestClient, clock: Clock, hub, engine_stub: EngineStub) -> None:  # type: ignore[no-untyped-def]
    r = post_signed(client, clock, "/api/engine/stage", {"stage": "gpu"})
    assert r.status_code == 200, r.text
    run = hub.engine.row(MANUAL_ID)
    assert run["mode"] == "manual" and run["state"] == "starting"
    # replaying the exact same request (same nonce) is refused
    body = json.dumps({"protocol": 1, "engine_id": MANUAL_ID, "stage": "deps"}).encode()
    h = signed(clock, "POST", "/api/engine/stage", body, nonce="f" * 24)
    assert client.post("/api/engine/stage", content=body, headers=h).status_code == 200
    r = client.post("/api/engine/stage", content=body, headers=h)
    assert r.status_code == 401 and r.json()["error"]["code"] == "replay"
    # outside ±300 s
    assert post_signed(client, clock, "/api/engine/stage", {"stage": "deps"}, ts=int(clock()) - 301).status_code == 401
    assert post_signed(client, clock, "/api/engine/stage", {"stage": "deps"}, ts=int(clock()) + 301).status_code == 401
    # wrong secret / tampered body
    assert post_signed(client, clock, "/api/engine/stage", {"stage": "deps"}, secret="x" * 32).status_code == 401
    h = signed(clock, "POST", "/api/engine/stage", body)
    tampered = body.replace(b"deps", b"ready")
    assert client.post("/api/engine/stage", content=tampered, headers=h).status_code == 401
    # register with probe using the derived client token
    engine_stub.engine_id = MANUAL_ID
    engine_stub.token = derive_client_token(TEST_SHARED_SECRET, MANUAL_ID)
    r = post_signed(client, clock, "/api/engine/register", {"engine_url": "https://m4nual.gradio.live"})
    assert r.status_code == 200, r.text
    assert hub.engine.row(MANUAL_ID)["engine_url"] == "https://m4nual.gradio.live"
    # nonces are purged after they expire
    clock.advance(601)
    hub.engine.tick()
    assert hub.db.scalar("SELECT COUNT(*) FROM hmac_nonces") == 0


def test_hmac_covers_query_string(client: TestClient, clock: Clock) -> None:
    assert post_signed(client, clock, "/api/engine/stage", {"stage": "ready"}).status_code == 200
    path = "/api/engine/context?session_id=01JF9A0B1C2D3E4F5G6H7J8K9M&limit=3"
    h = signed(clock, "GET", path, b"")
    h.pop("Content-Type")
    assert client.get(path, headers=h).status_code == 200
    h = signed(clock, "GET", path, b"")
    h.pop("Content-Type")
    r = client.get(path.replace("limit=3", "limit=9"), headers=h)
    assert r.status_code == 401


def test_bearer_checks(client: TestClient, runner: FakeRunner, hub) -> None:  # type: ignore[no-untyped-def]
    from tests.conftest import csrf_headers, login

    login(client)
    eid = client.post("/api/engine/start", json={}, headers=csrf_headers()).json()["engine_id"]
    st = _env(runner.submits[0]["env"])["ORAL_SESSION_TOKEN"]
    ct = _env(runner.submits[0]["env"])["ORAL_CLIENT_TOKEN"]
    ok = {"Authorization": f"Bearer {st}", "X-Engine-Id": eid}
    assert client.post("/api/engine/stage", json={"engine_id": eid, "stage": "deps"}, headers=ok).status_code == 200
    # the browser's client_token cannot impersonate the engine
    r = client.post("/api/engine/stage", json={"engine_id": eid, "stage": "deps"},
                    headers={"Authorization": f"Bearer {ct}", "X-Engine-Id": eid})
    assert r.status_code == 401
    assert client.post("/api/engine/stage", json={"stage": "deps"}, headers={"X-Engine-Id": eid}).status_code == 401
    # body engine_id must match the header
    r = client.post("/api/engine/stage", json={"engine_id": "01OTHER000000000000000000A", "stage": "deps"}, headers=ok)
    assert r.status_code == 400
    # unknown stage
    assert client.post("/api/engine/stage", json={"engine_id": eid, "stage": "nope"}, headers=ok).status_code == 400
    # auto engines cannot switch to HMAC (manual) auth
    body = json.dumps({"engine_id": eid, "stage": "deps"}).encode()
    h = signed(Clock(hub.engine.clock()), "POST", "/api/engine/stage", body, engine_id=eid)
    assert client.post("/api/engine/stage", content=body, headers=h).status_code == 401
    # an expired engine is not active
    hub.engine.clock.advance(3 * 3600 + 1)
    r = client.post("/api/engine/stage", json={"engine_id": eid, "stage": "deps"}, headers=ok)
    assert r.status_code == 409 and r.json()["error"]["code"] == "engine_not_active"


def test_register_probe_guards(client: TestClient, runner: FakeRunner, engine_stub: EngineStub) -> None:
    from tests.conftest import csrf_headers, login

    login(client)
    eid = client.post("/api/engine/start", json={}, headers=csrf_headers()).json()["engine_id"]
    env = _env(runner.submits[0]["env"])
    engine_stub.engine_id, engine_stub.token = eid, env["ORAL_CLIENT_TOKEN"]
    h = {"Authorization": f"Bearer {env['ORAL_SESSION_TOKEN']}", "X-Engine-Id": eid}

    def reg(url: str):  # type: ignore[no-untyped-def]
        return client.post("/api/engine/register", json={"engine_id": eid, "engine_url": url}, headers=h)

    assert reg("http://abc.gradio.live").status_code == 400
    assert reg("https://abc.gradio.live:444").status_code == 400
    assert reg("https://127.0.0.1").status_code == 400
    engine_stub.mode = "redirect"
    r = reg("https://abc.gradio.live")
    assert r.status_code == 502 and r.json()["error"]["detail"] == "HTTP 302"
    assert all("169.254" not in u for _, u in engine_stub.calls)  # redirect never followed
    engine_stub.mode = "huge"
    assert reg("https://abc.gradio.live").json()["error"]["detail"] == "response too large"
    engine_stub.mode = "ok"
    engine_stub.engine_id = "someone-else"
    assert reg("https://abc.gradio.live").json()["error"]["detail"] == "engine_id mismatch"
    engine_stub.engine_id = eid
    assert reg("https://abc.gradio.live").status_code == 200
    assert ("GET", "https://abc.gradio.live/avatar/api/health") in engine_stub.calls


def test_unknown_engine_bearer_is_401(client: TestClient) -> None:
    r = client.post("/api/engine/heartbeat", json={}, headers={"Authorization": "Bearer x" * 3,
                                                               "X-Engine-Id": "01JF8Z6Q3W8K2M5N7P9R1T3V5X"})
    assert r.status_code == 401


def test_malformed_signature_fails_closed(hub, clock):
    from oral_hub.util import ApiError

    headers = {"x-engine-id": MANUAL_ID, "x-oc-timestamp": str(int(clock())),
               "x-oc-nonce": "f" * 24, "x-oc-signature": "é"}
    try:
        hub.engine.authenticate(method="POST", path_with_query="/api/engine/stage", headers=headers, body=b"")
    except ApiError as exc:
        assert exc.status == 401
    else:
        raise AssertionError("invalid signature accepted")
