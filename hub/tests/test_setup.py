"""First-run passphrase setup (one-time code), change passphrase, env-hash precedence."""

from __future__ import annotations

import logging
import stat
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from oral_hub.app import build_hub, create_app
from oral_hub.config import Settings
from oral_hub.engine.probe import EngineHttp
from oral_hub.passwords import SETUP_CODE_TTL_S
from oral_hub.rclone import Rclone
from oral_hub.util import sha256_hex
from tests.conftest import ORIGIN, TEST_PASSWORD, Clock, FakeRunner, csrf_headers, login

NEW_PW = "my new test passphrase"  # throwaway


def _code(settings: Settings) -> str:
    return settings.setup_code_path.read_text().splitlines()[0]


@pytest.fixture
def fresh(settings: Settings, clock: Clock, caplog, capsys):  # type: ignore[no-untyped-def]
    caplog.set_level(logging.DEBUG)
    s = settings.with_(password_hash="")
    hub = build_hub(s, runner=FakeRunner(), rclone=Rclone(s.rclone_bin),
                    http=EngineHttp(httpx.MockTransport(lambda r: httpx.Response(404))), clock=clock, inline=True)
    with TestClient(create_app(s, hub=hub), base_url=ORIGIN) as c:
        yield c, hub, s
    hub.db.close()


def test_setup_code_file_and_secrecy(fresh, caplog, capsys) -> None:  # type: ignore[no-untyped-def]
    _, hub, s = fresh
    path = s.setup_code_path
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    code = _code(s)
    assert len(code) >= 32
    assert hub.db.kv_get("setup_code_hash") == sha256_hex(code)
    setup_logs = "\n".join(r.getMessage() for r in caplog.get_records("setup"))
    assert str(path) in setup_logs and code not in setup_logs and code not in caplog.text
    out = capsys.readouterr()
    assert code not in out.out and code not in out.err
    # restart while still valid: same code, file untouched
    assert hub.password.ensure_setup_code() is False and _code(s) == code


def test_gate_only_setup_and_health(fresh) -> None:  # type: ignore[no-untyped-def]
    c, _, _ = fresh
    assert c.get("/healthz").json() == {"ok": True}
    st = c.get("/api/setup/status").json()
    assert st["setup_required"] is True and st["code_expires_at"]
    # /setup is the PWA's index.html (its own setup page), never cached
    page = c.get("/setup")
    assert page.status_code == 200 and "shell" in page.text and page.headers["cache-control"] == "no-store"
    assert "script-src 'self'" in page.headers["content-security-policy"]
    # the public shell is let through: "/" (index.html) and real files of the build
    for path in ("/", "/index.html"):
        r = c.get(path, follow_redirects=False)
        assert r.status_code == 200 and "shell" in r.text, path
    assert c.get("/sw.js").status_code == 200 and c.get("/app.3f9a1c2b.js").status_code == 200
    assert c.get("/setup/account.js").status_code == 200  # fallback page's script
    r = c.get("/api/me")
    assert r.status_code == 503 and r.json()["error"]["code"] == "setup_required"
    # other pages → /setup; missing files too (no SPA fallback, no 404 probing)
    for path in ("/home", "/password", "/missing.js", "/%2e%2e/etc/passwd"):
        r = c.get(path, follow_redirects=False)
        assert r.status_code == 303 and r.headers["location"] == "/setup", path
    assert c.post("/api/auth/login", json={"password": "x"}, headers=csrf_headers()).status_code == 503
    assert c.post("/api/engine/stage", json={}, headers={"X-Engine-Id": "x"}).status_code == 503
    for api in ("/api/avatars/maple/manifest.json", "/api/vendor/0123456789/live2dcubismcore.min.js",
                "/api/catalog", "/api/sessions", "/api/engine/status"):
        assert c.get(api).status_code == 503, api
    assert c.post("/index.html").status_code in (403, 405, 503)  # only GET/HEAD pages pass


def test_setup_falls_back_to_hub_page_without_frontend(settings: Settings, clock: Clock, tmp_path: Path) -> None:
    """No webapp build deployed: /setup is the hub's minimal page, so first-run setup still works."""
    s = settings.with_(password_hash="", webapp_dir=tmp_path / "no-dist")
    hub = build_hub(s, runner=FakeRunner(), rclone=Rclone(s.rclone_bin),
                    http=EngineHttp(httpx.MockTransport(lambda r: httpx.Response(404))), clock=clock, inline=True)
    with TestClient(create_app(s, hub=hub), base_url=ORIGIN) as c:
        page = c.get("/setup")
        assert page.status_code == 200 and "设置码" in page.text and page.headers["cache-control"] == "no-store"
        assert c.get("/setup/account.js").status_code == 200
        r = c.get("/", follow_redirects=False)
        assert r.status_code == 303 and r.headers["location"] == "/setup"
    hub.db.close()


def test_setup_flow(fresh) -> None:  # type: ignore[no-untyped-def]
    c, hub, s = fresh
    code = _code(s)
    body = {"code": code, "password": NEW_PW, "password2": NEW_PW}
    assert c.post("/api/setup", json=body).status_code == 403  # CSRF applies
    h = csrf_headers()
    r = c.post("/api/setup", json={**body, "code": "wrong-code-123"}, headers=h)
    assert r.status_code == 401 and r.json()["error"]["code"] == "bad_code" and r.json()["error"]["remaining"] == 4
    r = c.post("/api/setup", json={**body, "password": "short", "password2": "short"}, headers=h)
    assert r.status_code == 400 and "12" in r.json()["error"]["message"]
    r = c.post("/api/setup", json={**body, "password2": NEW_PW + "x"}, headers=h)
    assert r.status_code == 400 and r.json()["error"]["code"] == "invalid_password"
    r = c.post("/api/setup", json=body, headers=h)
    assert r.status_code == 200, r.text
    assert r.headers["set-cookie"].startswith("__Host-oral_session=")
    assert c.get("/api/me").status_code == 200  # logged in straight away
    assert c.get("/api/me").json()["features"]["password_change"] is True
    assert not s.setup_code_path.exists()
    assert hub.db.kv_get("setup_code_hash") is None
    stored = hub.db.kv_get("password_hash")
    assert stored.startswith("$argon2id$") and NEW_PW not in stored
    # the code cannot be used again; /setup now bounces to the app
    r = c.post("/api/setup", json=body, headers=h)
    assert r.status_code == 409 and r.json()["error"]["code"] == "already_set"
    assert c.get("/setup", follow_redirects=False).headers["location"] == "/"
    c.post("/api/auth/logout", json={}, headers=h)
    assert login(c, NEW_PW).status_code == 200
    # survives a restart (hash comes from the DB)
    from oral_hub.passwords import PasswordStore
    again = PasswordStore("", hub.db, s.setup_code_path)
    assert again.source == "db" and again.verify(NEW_PW) and not again.verify(TEST_PASSWORD)


def test_setup_rate_limit(fresh) -> None:  # type: ignore[no-untyped-def]
    c, _, s = fresh
    h = csrf_headers()
    bad = {"code": "nope-nope-nope", "password": NEW_PW, "password2": NEW_PW}
    codes = [c.post("/api/setup", json=bad, headers=h).status_code for _ in range(5)]
    assert codes == [401, 401, 401, 401, 429]
    # locked: even the right code is refused for now
    r = c.post("/api/setup", json={**bad, "code": _code(s)}, headers=h)
    assert r.status_code == 429 and "Retry-After" in r.headers


def test_setup_code_expires_and_rotates(fresh, clock: Clock) -> None:  # type: ignore[no-untyped-def]
    c, hub, s = fresh
    old = _code(s)
    clock.advance(SETUP_CODE_TTL_S + 1)
    r = c.post("/api/setup", json={"code": old, "password": NEW_PW, "password2": NEW_PW}, headers=csrf_headers())
    assert r.status_code == 401 and r.json()["error"]["code"] == "code_expired"
    assert hub.password.ensure_setup_code() is True  # background job / restart issues a new one
    new = _code(s)
    assert new != old and stat.S_IMODE(s.setup_code_path.stat().st_mode) == 0o600
    r = c.post("/api/setup", json={"code": new, "password": NEW_PW, "password2": NEW_PW}, headers=csrf_headers())
    assert r.status_code == 200


def test_no_setup_code_when_env_hash(settings: Settings, hub) -> None:  # type: ignore[no-untyped-def]
    assert hub.password.source == "env" and not hub.password.setup_required
    assert not settings.setup_code_path.exists()


def test_env_hash_wins_and_blocks_web_change(authed: TestClient, hub) -> None:  # type: ignore[no-untyped-def]
    hub.db.kv_set("password_hash", "$argon2id$v=19$m=8,t=1,p=1$c2FsdHNhbHQ$aGFzaGhhc2hoYXNo")  # stale DB hash
    from oral_hub.passwords import PasswordStore
    store = PasswordStore(hub.settings.password_hash, hub.db, hub.settings.setup_code_path)
    assert store.source == "env" and store.verify(TEST_PASSWORD)
    r = authed.post("/api/auth/password", json={"current": TEST_PASSWORD, "password": NEW_PW, "password2": NEW_PW})
    assert r.status_code == 409 and r.json()["error"]["code"] == "password_managed_by_env"
    assert authed.get("/api/me").json()["features"]["password_change"] is False


def test_change_password(fresh) -> None:  # type: ignore[no-untyped-def]
    c, hub, s = fresh
    h = csrf_headers()
    c.post("/api/setup", json={"code": _code(s), "password": NEW_PW, "password2": NEW_PW}, headers=h)
    # a second device
    with TestClient(c.app, base_url=ORIGIN) as other:
        assert login(other, NEW_PW).status_code == 200
        assert other.get("/api/me").status_code == 200
        newer = "an even newer test passphrase"
        assert c.post("/api/auth/password", json={"current": NEW_PW, "password": newer, "password2": newer}).status_code == 403
        r = c.post("/api/auth/password", json={"current": "wrong", "password": newer, "password2": newer}, headers=h)
        assert r.status_code == 401 and r.json()["error"]["remaining"] == 4
        r = c.post("/api/auth/password", json={"current": NEW_PW, "password": "short", "password2": "short"}, headers=h)
        assert r.status_code == 400
        r = c.post("/api/auth/password", json={"current": NEW_PW, "password": newer, "password2": newer}, headers=h)
        assert r.status_code == 200 and r.json()["signed_out_sessions"] == 1
        assert c.get("/api/me").status_code == 200        # this device stays signed in
        assert other.get("/api/me").status_code == 401    # the other one is signed out
        assert login(other, NEW_PW).status_code == 401
        assert login(other, newer).status_code == 200
    assert c.get("/password").status_code == 200


def test_change_password_requires_login(client: TestClient) -> None:
    r = client.post("/api/auth/password", json={"current": "x", "password": NEW_PW, "password2": NEW_PW},
                    headers=csrf_headers())
    assert r.status_code == 401


def test_problems_allow_empty_hash() -> None:
    assert not any("PASSWORD" in p for p in Settings(password_hash="").problems())
    assert any("PASSWORD" in p for p in Settings(password_hash="plain").problems())


def test_setup_code_path_permissions_even_if_umask_loose(tmp_path: Path, clock: Clock) -> None:
    import os

    from oral_hub.db import Database
    from oral_hub.passwords import PasswordStore

    db = Database(tmp_path / "x.db")
    db.migrate()
    old = os.umask(0)
    try:
        PasswordStore("", db, tmp_path / "code.txt", clock=clock).ensure_setup_code()
    finally:
        os.umask(old)
    assert stat.S_IMODE((tmp_path / "code.txt").stat().st_mode) == 0o600
    db.close()


def test_setup_and_login_serialize_concurrent_attempts(fresh, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor

    c, hub, settings = fresh
    body = {"code": _code(settings), "password": NEW_PW, "password2": NEW_PW}
    with ThreadPoolExecutor(8) as pool:
        setup = lambda _: c.post("/api/setup", json=body, headers=csrf_headers()).status_code
        assert sorted(pool.map(setup, range(2))) == [200, 409]
        calls = []
        monkeypatch.setattr(hub.password, "verify", lambda _: calls.append(True))
        codes = list(pool.map(lambda _: login(c, "invalid").status_code, range(8)))
        assert codes.count(429) == 4
        assert len(calls) == 5
