"""Login, cookies, CSRF, rate limits, security headers."""

from __future__ import annotations

from fastapi.testclient import TestClient

from oral_hub.config import Settings
from oral_hub.security import LoginRateLimiter, client_ip, csrf_failure
from tests.conftest import ORIGIN, TEST_PASSWORD, TEST_SHARED_SECRET, csrf_headers, login


def test_login_sets_hardened_cookie_and_me_works(client: TestClient) -> None:
    assert client.get("/api/me").status_code == 401
    r = login(client)
    assert r.status_code == 200
    cookie = r.headers["set-cookie"]
    assert cookie.startswith("__Host-oral_session=")
    for attr in ("HttpOnly", "Secure", "SameSite=Lax", "Path=/", "Max-Age=2592000"):
        assert attr in cookie
    assert "Domain" not in cookie
    me = client.get("/api/me")
    assert me.status_code == 200
    assert me.json()["features"]["engine_manual"] is True
    assert me.headers["cache-control"] == "no-store"


def test_short_session_without_remember(client: TestClient) -> None:
    r = login(client, remember=False)
    assert r.status_code == 200
    assert "Max-Age" not in r.headers["set-cookie"]


def test_logout_revokes_server_side(client: TestClient) -> None:
    login(client)
    value = client.cookies.get("__Host-oral_session")
    r = client.post("/api/auth/logout", json={}, headers=csrf_headers())
    assert r.status_code == 200 and "Max-Age=0" in r.headers["set-cookie"]
    client.cookies.set("__Host-oral_session", value, domain="oral.example.com")  # replay the old cookie
    assert client.get("/api/me").status_code == 401


def test_wrong_password_counts_down_then_429(client: TestClient) -> None:
    remaining = []
    for _ in range(4):
        r = login(client, "wrong-password")
        assert r.status_code == 401
        assert r.json()["error"]["code"] == "bad_password"
        remaining.append(r.json()["error"]["remaining"])
    assert remaining == [4, 3, 2, 1]
    r = login(client, "wrong-password")
    assert r.status_code == 429
    assert r.json()["error"]["retry_after"] > 0 and "Retry-After" in r.headers
    # even the right password is refused while locked
    assert login(client).status_code == 429


def test_rate_limit_is_per_cf_connecting_ip_from_trusted_proxy(settings: Settings, hub, tmp_path) -> None:  # type: ignore[no-untyped-def]
    from oral_hub.app import create_app

    s = settings.with_(trusted_proxies=("testclient",))
    hub.settings = s
    with TestClient(create_app(s, hub=hub), base_url=ORIGIN) as c:
        for _ in range(5):
            login(c, "nope", headers={"CF-Connecting-IP": "203.0.113.7"})
        assert login(c, "nope", headers={"CF-Connecting-IP": "203.0.113.7"}).status_code == 429
        # the owner on another IP is not locked out
        assert login(c, headers={"CF-Connecting-IP": "198.51.100.2"}).status_code == 200


def test_cf_header_ignored_from_untrusted_peer() -> None:
    assert client_ip("10.0.0.5", {"cf-connecting-ip": "1.2.3.4"}, ("127.0.0.1",)) == "10.0.0.5"
    assert client_ip("127.0.0.1", {"cf-connecting-ip": "1.2.3.4"}, ("127.0.0.1",)) == "1.2.3.4"
    assert client_ip("127.0.0.1", {"cf-connecting-ip": "not-an-ip"}, ("127.0.0.1",)) == "invalid"
    assert client_ip("127.0.0.1", {}, ("127.0.0.1",)) == "127.0.0.1"


def test_global_limiter() -> None:
    t = [0.0]
    lim = LoginRateLimiter(global_max=10, clock=lambda: t[0])
    for i in range(10):
        lim.fail(f"10.0.0.{i}")
    assert not lim.check("192.0.2.1").allowed
    t[0] += 301
    assert lim.check("192.0.2.1").allowed


def test_csrf_checks(client: TestClient) -> None:
    good = csrf_headers()
    cases = [
        ({k: v for k, v in good.items() if k != "Origin"}, "origin"),
        ({**good, "Origin": "https://evil.example.com"}, "origin"),
        ({**good, "Sec-Fetch-Site": "same-site"}, "sec-fetch-site"),
        ({**good, "Sec-Fetch-Site": "cross-site"}, "sec-fetch-site"),
        ({k: v for k, v in good.items() if k != "Sec-Fetch-Site"}, "sec-fetch-site"),
        ({k: v for k, v in good.items() if k != "X-Requested-With"}, "x-requested-with"),
    ]
    for headers, check in cases:
        r = client.post("/api/auth/login", json={"password": TEST_PASSWORD}, headers=headers)
        assert r.status_code == 403, headers
        assert r.json()["error"] == {"code": "csrf_failed", "message": "请求来源校验失败", "check": check}
    # logged-in writes are protected too
    login(client)
    r = client.post("/api/engine/start", json={}, headers={**good, "Origin": "https://other.example.com"})
    assert r.status_code == 403
    r = client.put("/api/settings", json={"level": "B2"}, headers={"Origin": ORIGIN, "Sec-Fetch-Site": "same-origin"})
    assert r.status_code == 403


def test_json_content_type_required(authed: TestClient) -> None:
    r = authed.put("/api/settings", content=b'{"level":"B2"}', headers={"Content-Type": "text/plain"})
    assert r.status_code == 415


def test_csrf_helper_dev_origins() -> None:
    s = Settings(dev=True, port=9999)
    assert csrf_failure(s, {"origin": "http://127.0.0.1:9999", "sec-fetch-site": "same-origin",
                            "x-requested-with": "oral-hub"}) is None
    assert csrf_failure(Settings(), {"origin": "http://127.0.0.1:9999", "sec-fetch-site": "same-origin",
                                     "x-requested-with": "oral-hub"}) == "origin"


def test_settings_repr_hides_secrets(settings: Settings) -> None:
    text = repr(settings)
    assert TEST_SHARED_SECRET not in text and settings.password_hash not in text
    assert "shared_secret='***'" in text


def test_settings_problems() -> None:
    bad = Settings(password_hash="plaintext", shared_secret="short")
    probs = bad.problems()
    assert any("argon2id" in p for p in probs) and any("24" in p for p in probs)


def test_from_env_reads_quoted_hash(tmp_path) -> None:  # type: ignore[no-untyped-def]
    f = tmp_path / "secret"
    f.write_text("x" * 30 + "\n")
    s = Settings.from_env({"ORAL_HUB_PASSWORD_HASH": "'$argon2id$v=19$m=65536,t=3,p=4$abc$def'",
                           "ORAL_HUB_SHARED_SECRET_FILE": str(f), "ORAL_HUB_DATA_DIR": str(tmp_path)})
    assert s.password_hash.startswith("$argon2id$") and s.shared_secret == "x" * 30


def test_security_headers_and_static(client: TestClient) -> None:
    r = client.get("/")
    assert r.status_code == 200 and "shell" in r.text
    assert r.headers["x-content-type-options"] == "nosniff"
    assert r.headers["x-frame-options"] == "DENY"
    assert "frame-ancestors 'none'" in r.headers["content-security-policy"]
    assert r.headers["cache-control"] == "no-cache"
    assert client.get("/home/deep/link").text == r.text  # SPA fallback
    assert client.get("/missing.js").status_code == 404
    assert client.get("/app.3f9a1c2b.js").headers["cache-control"].endswith("immutable")
    assert client.get("/sw.js").headers["cache-control"] == "no-cache"
    assert "root:" not in client.get("/../../etc/passwd").text  # normalised by the client -> SPA shell
    assert client.get("/%2e%2e/%2e%2e/etc/passwd").status_code == 404
    assert client.get("/healthz").json() == {"ok": True}
    assert client.get("/api/nope").status_code == 404
