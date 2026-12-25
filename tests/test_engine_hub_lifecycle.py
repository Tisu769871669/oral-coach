"""Hub client against a fake oral-hub (docs/protocol.md §4) + lifecycle timers / watchdog (fake clocks)."""

from __future__ import annotations

import hashlib
import json
import threading
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from oral_coach.engine.auth import verify_hmac_headers
from oral_coach.engine.config import EngineConfig
from oral_coach.engine.hub_client import HubClient, HubError, is_gradio_live_url
from oral_coach.engine.lifecycle import REASON_HARD, REASON_HUB, REASON_IDLE, Lifecycle, Watchdog

FAKE_TOKEN = "test-session-token-" + "q" * 24
FAKE_CLIENT = "test-client-token-" + "k" * 24
FAKE_SHARED = "test-shared-secret-" + "m" * 24


def cfg(**extra: str) -> EngineConfig:
    env = {"ORAL_SESSION_TOKEN": FAKE_TOKEN, "ORAL_CLIENT_TOKEN": FAKE_CLIENT, "ORAL_ENGINE_ID": "eng-1",
           "ORAL_STARTED_AT": "1000", "ORAL_HUB_URL": "https://hub.test"}
    env.update(extra)
    return EngineConfig.from_env(env, secret_reader=None, now=1000.0)


# ----------------------------------------------------------------------------- fake hub


class FakeHub:
    """Minimal oral-hub implementing the engine callbacks of docs/protocol.md §4."""

    def __init__(self, expected_token: str | None = None, *, shared_secret: str | None = None) -> None:
        self.expected = expected_token
        self.shared = shared_secret
        self.nonces: set[str] = set()
        self.calls: list[tuple[str, dict, dict]] = []
        self.fail_paths: set[str] = set()
        self.heartbeat_action = ""
        self.blobs: dict[str, dict] = {}
        self.turns: dict[tuple[str, int], dict] = {}
        self.sessions: dict[str, dict] = {}
        self.targets: list[dict] = []
        hub = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *a):  # silence
                pass

            def _auth(self, raw: bytes, headers: dict) -> bool:
                if hub.shared is not None:
                    return verify_hmac_headers(hub.shared, headers, self.command, self.path, raw, seen_nonces=hub.nonces)
                return headers.get("authorization") == f"Bearer {hub.expected}"

            def do_GET(self):  # noqa: N802
                headers = {k.lower(): v for k, v in self.headers.items()}
                url = urllib.parse.urlparse(self.path)
                qs = dict(urllib.parse.parse_qsl(url.query))
                hub.calls.append((url.path, qs, headers))
                if not self._auth(b"", headers):
                    return self._send(401, {"error": {"code": "unauthorized", "message": "x"}})
                if url.path == "/api/engine/context":
                    return self._send(200, {"ok": True, "targets": hub.targets})
                return self._send(404, {})

            def do_POST(self):  # noqa: N802
                raw = self.rfile.read(int(self.headers["Content-Length"] or 0))
                headers = {k.lower(): v for k, v in self.headers.items()}
                url = urllib.parse.urlparse(self.path)
                qs = dict(urllib.parse.parse_qsl(url.query))
                if url.path == "/api/engine/ingest/blob":
                    body = {"query": qs, "size": len(raw)}
                else:
                    body = json.loads(raw or b"{}")
                hub.calls.append((url.path, body, headers))
                if not self._auth(raw, headers):
                    return self._send(401, {"error": {"code": "unauthorized", "message": "x"}})
                if url.path != "/api/engine/ingest/blob" and headers.get("x-engine-id") != body.get("engine_id"):
                    return self._send(400, {"error": {"code": "engine_mismatch", "message": "x"}})
                if url.path in hub.fail_paths:
                    return self._send(503, {"error": {"code": "unavailable", "message": "x"}})
                if url.path == "/api/engine/register":
                    if not is_gradio_live_url(body.get("engine_url", "")):
                        return self._send(400, {"error": {"code": "bad_url", "message": "x"}})
                    return self._send(200, {"ok": True})
                if url.path == "/api/engine/heartbeat":
                    return self._send(200, {"ok": True, "action": hub.heartbeat_action})
                if url.path == "/api/engine/stage":
                    return self._send(200, {"ok": True})
                if url.path == "/api/engine/ingest/turn":
                    key = (body["session_id"], body["turn_index"])
                    dup = key in hub.turns
                    hub.turns[key] = body
                    return self._send(200, {"ok": True, "duplicate": dup})
                if url.path == "/api/engine/ingest/blob":
                    if hashlib.sha256(raw).hexdigest() != headers.get("x-content-sha256"):
                        return self._send(400, {"error": {"code": "bad_hash", "message": "x"}})
                    prev = hub.blobs.get(qs["clip_id"])
                    if prev is not None and prev["sha256"] != headers["x-content-sha256"]:
                        return self._send(409, {"error": {"code": "clip_conflict", "message": "x"}})
                    hub.blobs[qs["clip_id"]] = {**qs, "sha256": headers["x-content-sha256"], "data": raw}
                    return self._send(200, {"ok": True, "duplicate": prev is not None})
                if url.path == "/api/engine/ingest/session":
                    missing = [c for c in body.get("clips", []) if c not in hub.blobs]
                    if missing:
                        return self._send(409, {"error": {"code": "missing_clips", "message": "x"}, "missing": missing})
                    prev = hub.sessions.get(body["session_id"])
                    dup = prev is not None and prev["status"] == "finalized"
                    if not dup:
                        hub.sessions[body["session_id"]] = body
                    return self._send(200, {"ok": True, "duplicate": dup})
                return self._send(404, {})

            def _send(self, status, obj):
                data = json.dumps(obj).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()

    def paths(self) -> list[str]:
        return [p for p, _b, _h in self.calls]


@pytest.fixture()
def hub():
    c = cfg()
    h = FakeHub(FAKE_TOKEN)
    yield h, c
    h.close()


def client(h: FakeHub, c: EngineConfig, logs: list[str] | None = None) -> HubClient:
    return HubClient(h.url, c.engine_id, c.hub_auth(), sleep=lambda s: None,
                     log=(logs.append if logs is not None else (lambda m: None)))


def test_register_stage_heartbeat_against_fake_hub(hub) -> None:
    h, c = hub
    logs: list[str] = []
    hc = client(h, c, logs)
    assert hc.register("https://abc123.gradio.live/", {"auth_mode": "auto"})["ok"]
    assert hc.registered_url == "https://abc123.gradio.live"
    assert hc.stage("warmup", progress=0.42, message="loading") is True
    assert hc.heartbeat({"idle_s": 3, "stage": "ready"}) == {"ok": True, "action": ""}
    assert h.paths() == ["/api/engine/register", "/api/engine/stage", "/api/engine/heartbeat"]
    for _path, body, headers in h.calls:
        assert body["engine_id"] == "eng-1" and body["protocol"] == 1 and "sent_at" in body
        assert headers["x-engine-id"] == "eng-1"
        assert headers["authorization"] == f"Bearer {FAKE_TOKEN}"
    assert h.calls[0][1]["engine_url"] == "https://abc123.gradio.live"
    assert h.calls[1][1]["progress"] == 0.42 and h.calls[1][1]["stage"] == "warmup"
    assert h.calls[2][1]["idle_s"] == 3 and h.calls[2][1]["stage"] == "ready"  # heartbeat fields are top-level
    assert all(FAKE_TOKEN not in line and FAKE_CLIENT not in line for line in logs)


def test_ingest_turn_blob_session_and_missing_clips(hub) -> None:
    h, c = hub
    hc = client(h, c)
    turn = {"session_id": "01JF9A0B1C2D3E4F5G6H7J8K9M", "turn_index": 0, "user": {"text": "hi"}, "ai": {"text": "hello"}}
    assert hc.ingest_turn(turn) and hc.ingest_turn(turn)  # idempotent
    data = b"\x00\x00\x00\x18ftypM4A fake"
    sha = hashlib.sha256(data).hexdigest()
    assert hc.ingest_blob(data, session_id=turn["session_id"], clip_id="01JF9A2", kind="user", turn_index=0,
                          duration_s=1.2, sha256=sha)
    assert h.blobs["01JF9A2"]["data"] == data and h.blobs["01JF9A2"]["kind"] == "user"
    res = hc.ingest_session({"session_id": turn["session_id"], "status": "finalized", "clips": ["01JF9A2", "01JF9A9"]})
    assert res == {"ok": False, "missing": ["01JF9A9"], "status": 409}
    assert h.paths().count("/api/engine/ingest/session") == 1  # 409 is not retried
    res = hc.ingest_session({"session_id": turn["session_id"], "status": "finalized", "clips": ["01JF9A2"]})
    assert res == {"ok": True, "duplicate": False}
    assert hc.ingest_session({"session_id": turn["session_id"], "status": "finalized", "clips": []})["duplicate"] is True
    h.targets = [{"item_id": "x", "expression": "look forward to"}]
    assert hc.context(turn["session_id"]) == h.targets


def test_register_only_gradio_live(hub) -> None:
    h, c = hub
    hc = client(h, c)
    for bad in ("http://abc.gradio.live", "https://evil.example", "https://abc.gradio.live.evil.example",
                "https://127.0.0.1:7860", "https://a.b.gradio.live", "https://-abc.gradio.live", ""):
        with pytest.raises(HubError):
            hc.register(bad, {})
    assert h.calls == []


GOOD_SHARE_URLS = ("https://abc123.gradio.live", "https://ab-c.gradio.live", "https://a.gradio.live",
                   "https://0a1b2c3d4e5f6a7b8c.gradio.live/", "https://x-1-y.gradio.live",
                   "https://" + "a" * 63 + ".gradio.live", "https://a" + "-" * 61 + "b.gradio.live")
BAD_SHARE_URLS = ("https://-abc.gradio.live", "https://abc-.gradio.live", "https://a.b.gradio.live",
                  "https://ab..gradio.live", "https://.gradio.live", "https://Abc.gradio.live", "https://ab_c.gradio.live",
                  "https://" + "a" * 64 + ".gradio.live", "http://abc.gradio.live", "https://abc.gradio.live.evil.example",
                  "https://abc.gradio.live:443", "https://abc.gradio.live/x", "https://abc.gradio.live//",
                  "https://abc.gradio.liv", "https://abcgradio.live", "https://abc.gradio.live\nx", "")


@pytest.mark.parametrize("url", GOOD_SHARE_URLS)
def test_share_url_accepted(url: str) -> None:
    assert is_gradio_live_url(url)
    assert is_gradio_live_url(f"  {url}\n")  # surrounding whitespace is stripped


@pytest.mark.parametrize("url", BAD_SHARE_URLS)
def test_share_url_rejected(url: str) -> None:
    assert not is_gradio_live_url(url)


def test_engine_smoke_uses_the_same_share_regex() -> None:
    import importlib.util
    from pathlib import Path

    from oral_coach.engine.hub_client import GRADIO_LIVE_RE

    spec = importlib.util.spec_from_file_location("engine_smoke_re", Path(__file__).resolve().parent.parent / "tools" / "engine_smoke.py")
    mod = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(mod)
    assert mod.GRADIO_LIVE_RE.pattern == GRADIO_LIVE_RE.pattern


def test_wrong_token_retries_and_failures(hub) -> None:
    h, c = hub
    from oral_coach.engine.auth import BearerAuth

    bad = HubClient(h.url, c.engine_id, BearerAuth("wrong-token"), sleep=lambda s: None, log=lambda m: None)
    with pytest.raises(HubError, match="401"):
        bad.register("https://abc.gradio.live", {})
    assert len(h.calls) == 1  # 401 is not retried
    assert bad.stage("ready") is False  # best effort, no exception
    h.fail_paths.add("/api/engine/ingest/session")
    hc = client(h, c)
    res = hc.ingest_session({"session_id": "s", "status": "partial", "clips": []}, attempts=3)
    assert res["ok"] is False and res["status"] == 503
    assert h.paths().count("/api/engine/ingest/session") == 3  # retried on 503


def test_hub_down_and_disabled() -> None:
    c = cfg()
    hc = HubClient("http://127.0.0.1:9", c.engine_id, c.hub_auth(), sleep=lambda s: None, log=lambda m: None, timeout=1)
    assert hc.stage("deps") is False and hc.heartbeat({}) == {}
    assert hc.ingest_turn({"session_id": "s", "turn_index": 0}) is False
    assert hc.ingest_session({"session_id": "s"}, attempts=1)["ok"] is False
    assert hc.context("s") == []
    off = HubClient(None, "s", None, log=lambda m: None)
    assert off.register("https://x.gradio.live", {})["hub"] == "disabled"
    assert off.ingest_blob(b"x", session_id="s", clip_id="c", kind="user", turn_index=0, duration_s=1, sha256="") is False
    with pytest.raises(ValueError):
        off.stage("bogus")


def test_manual_mode_signs_path_query_and_body(tmp_path: Path) -> None:
    c = EngineConfig.from_env({"ORAL_SHARED_SECRET": FAKE_SHARED, "ORAL_HUB_URL": "https://hub.test"}, secret_reader=None)
    h = FakeHub(shared_secret=FAKE_SHARED)
    try:
        hc = HubClient(h.url, c.engine_id, c.hub_auth(), sleep=lambda s: None, log=lambda m: None)
        assert hc.register("https://abc123.gradio.live", {})["ok"]
        assert hc.stage("ready") is True
        data = b"clip-bytes"
        assert hc.ingest_blob(data, session_id="s1", clip_id="c1", kind="user", turn_index=3, duration_s=1.0,
                              sha256=hashlib.sha256(data).hexdigest())
        h.targets = [{"expression": "x"}]
        assert hc.context("s1") == [{"expression": "x"}]  # GET with signed query
        for _p, _b, headers in h.calls:
            assert "authorization" not in headers and headers["x-oc-signature"] and headers["x-oc-nonce"]
            assert FAKE_SHARED not in json.dumps(headers)
        wrong = HubClient(h.url, c.engine_id, EngineConfig.from_env(
            {"ORAL_SHARED_SECRET": "another-shared-secret-" + "n" * 20}, secret_reader=None).hub_auth(),
            sleep=lambda s: None, log=lambda m: None)
        assert wrong.stage("ready") is False
    finally:
        h.close()


def test_signature_covers_query() -> None:
    from oral_coach.engine.auth import HmacAuth

    auth = HmacAuth(FAKE_SHARED, "e1")
    hdrs = auth.headers("GET", "/api/engine/context?session_id=a&limit=3", b"")
    assert verify_hmac_headers(FAKE_SHARED, hdrs, "GET", "/api/engine/context?session_id=a&limit=3", b"")
    assert not verify_hmac_headers(FAKE_SHARED, hdrs, "GET", "/api/engine/context?session_id=b&limit=3", b"")


# ----------------------------------------------------------------------------- lifecycle


class Clock:
    def __init__(self) -> None:
        self.mono = 0.0
        self.wall = 1000.0

    def advance(self, s: float) -> None:
        self.mono += s
        self.wall += s


def make_lifecycle(c: EngineConfig | None = None):
    clk = Clock()
    events: list[tuple[str, dict]] = []
    lc = Lifecycle(c or cfg(), publish=lambda t, **p: events.append((t, p)), clock=lambda: clk.mono, wall=lambda: clk.wall)
    return lc, clk, events


def types(events) -> list[str]:
    return [t for t, _ in events]


def test_idle_warning_at_13_min_reset_and_shutdown_at_15() -> None:
    lc, clk, events = make_lifecycle()
    clk.advance(12 * 60 + 59)
    assert lc.tick() is None and events == []
    clk.advance(1)
    lc.tick()
    lc.tick()  # warning only once
    assert types(events) == ["idle_warning"]
    assert events[0][1]["shutdown_in_s"] == 120.0
    lc.touch("audio")  # any activity resets the timer
    assert types(events) == ["idle_warning", "idle_cleared"]
    clk.advance(14 * 60)
    assert lc.tick() is None
    clk.advance(60)
    assert lc.tick() == REASON_IDLE
    assert lc.shutting_down and lc.reason == REASON_IDLE == "idle" and types(events)[-1] == "shutdown"
    assert events[-1][1]["reason"] == "idle"
    assert lc.request_shutdown("user") is False  # idempotent: first reason wins


def test_hard_limit_two_hours_not_extendable() -> None:
    lc, clk, events = make_lifecycle()
    for _ in range(int((2 * 3600 - 121) / 60)):
        clk.advance(60)
        lc.touch("api")  # stay active
        assert lc.tick() is None
    clk.advance(61)  # now 1:58:00 from the start
    lc.touch("api")
    lc.tick()
    warn = [p for t, p in events if t == "max_duration_warning"]
    assert len(warn) == 1 and warn[0]["extendable"] is False and 118 <= warn[0]["shutdown_in_s"] <= 120
    assert lc.status()["extendable"] is False
    clk.advance(120)
    lc.touch("api")
    assert lc.tick() == REASON_HARD == "max_duration"


def test_hard_limit_counts_from_hub_start_time() -> None:
    c = cfg(ORAL_STARTED_AT="1000")
    lc, clk, _ = make_lifecycle(c)
    clk.wall = 1000 + 7200  # engine booted late; the deadline is still start + 2 h
    assert lc.tick() == REASON_HARD


def test_status_fields() -> None:
    lc, clk, _ = make_lifecycle()
    clk.advance(30)
    st = lc.status()
    assert st["idle_s"] == 30.0 and st["idle_shutdown_in_s"] == 870.0 and st["hard_remaining_s"] == 7170.0
    assert st["engine_id"] == "eng-1" and st["stage"] == "gpu" and st["shutting_down"] is False
    assert st["deadline"].startswith("1970-01-01T02:16:40")


def test_heartbeat_loop_stops_on_hub_action() -> None:
    lc, _clk, _ = make_lifecycle(cfg(ORAL_HEARTBEAT_S="0.01"))
    sent: list[dict] = []

    def send(status):
        sent.append(status)
        return {"action": "stop"} if len(sent) >= 2 else {}

    t = lc.run_heartbeat(send, extra=lambda: {"mode": "coach"}, log=None)
    assert lc.wait(5) == REASON_HUB
    t.join(2)
    assert sent[0]["mode"] == "coach" and "idle_s" in sent[0]


def test_timer_thread_fires_idle_shutdown() -> None:
    lc, clk, _ = make_lifecycle(cfg(ORAL_IDLE_TIMEOUT_S="1"))
    lc.run_timers(interval=0.01)
    clk.advance(2)
    assert lc.wait(5) == REASON_IDLE


def test_manual_mode_signs_callbacks_with_hmac(tmp_path: Path) -> None:
    c = EngineConfig.from_env({"ORAL_SHARED_SECRET": FAKE_SHARED, "ORAL_HUB_URL": "https://hub.test"}, secret_reader=None)
    h = FakeHub(shared_secret=FAKE_SHARED)
    try:
        hc = HubClient(h.url, c.engine_id, c.hub_auth(), outbox_dir=tmp_path, sleep=lambda s: None, log=lambda m: None)
        assert hc.register("https://abc123.gradio.live", {})["ok"]
        assert hc.stage("ready") is True
        for _p, _b, headers in h.calls:
            assert "authorization" not in headers and headers["x-oc-signature"] and headers["x-oc-nonce"]
            assert FAKE_SHARED not in json.dumps(headers)
        wrong = HubClient(h.url, c.engine_id, EngineConfig.from_env(
            {"ORAL_SHARED_SECRET": "another-shared-secret-" + "n" * 20}, secret_reader=None).hub_auth(),
            outbox_dir=tmp_path, sleep=lambda s: None, log=lambda m: None)
        assert wrong.stage("ready") is False
    finally:
        h.close()


def test_watchdog_deadline_and_stage_timeouts() -> None:
    now = [1000.0]
    fired: list[str] = []
    wd = Watchdog(2000.0, grace_s=60, on_fire=fired.append, wall=lambda: now[0], interval=0.01)
    assert wd.check() is None
    wd.stage("deps", 500)
    now[0] = 1600.0
    assert wd.check() == "stage_timeout:deps"
    wd.stage(None)
    assert wd.check() is None
    now[0] = 2061.0
    assert wd.check() == "watchdog"  # past deadline + 60 s grace
    now[0] = 2050.0
    assert wd.check() is None  # within the finalize grace
    now[0] = 3000.0
    wd.start()
    import time as _t

    deadline = _t.monotonic() + 2
    while not fired and _t.monotonic() < deadline:
        _t.sleep(0.01)
    wd.stop()
    assert fired == ["watchdog"]


def test_budgets() -> None:
    lc, _clk, _ = make_lifecycle()
    lc.request_shutdown("signal")
    assert lc.budget().fast and lc.budget().total_s <= 20
    lc2, _c, _ = make_lifecycle()
    lc2.request_shutdown(REASON_HARD)
    assert not lc2.budget().fast and lc2.budget().total_s < 60
