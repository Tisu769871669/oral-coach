"""End to end over real HTTP: the engine's own ``hub_client`` talks to a running oral-hub.

* oral-hub runs under uvicorn on 127.0.0.1 (dev settings: http origin, non-Secure cookie).
* A fake engine (stdlib HTTP server) answers the hub's health probe and shutdown call.
* The "Colab job" is a thread started by a fake runner: it reads ``oral_engine.env`` from the
  snapshot the hub built and drives ``oral_coach.engine.hub_client.HubClient`` (imported from
  this repo without the heavy ``oral_coach`` package init) through stage → register → ready →
  heartbeat → ingest/turn + blob → shutdown → ingest/session → stopped.
* The browser side is plain httpx: login, start, SSE, connection, stop, review, audio, SRS.
A second test does the same for a manual notebook engine signing every callback with HMAC.
"""

from __future__ import annotations

import hashlib
import importlib
import json
import re
import socket
import sys
import threading
import time
import types
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable

import httpx
import pytest
import uvicorn

from oral_hub.app import build_hub, create_app
from oral_hub.config import Settings
from oral_hub.rclone import Rclone
from oral_hub.util import new_ulid
from tests.conftest import REPO, TEST_PASSWORD, TEST_SHARED_SECRET, FakeRunner

AUDIO = b"\x00\x00\x00\x1cftypM4A " + bytes(range(256)) * 4


def _engine_modules() -> tuple[Any, Any]:
    """Import oral_coach.engine.{hub_client,auth} without running oral_coach/__init__ (numpy etc.)."""
    if "oral_coach" not in sys.modules:
        pkg = types.ModuleType("oral_coach")
        pkg.__path__ = [str(REPO / "oral_coach")]  # type: ignore[attr-defined]
        sys.modules["oral_coach"] = pkg
    if "oral_coach.engine" not in sys.modules:
        sub = types.ModuleType("oral_coach.engine")
        sub.__path__ = [str(REPO / "oral_coach" / "engine")]  # type: ignore[attr-defined]
        sys.modules["oral_coach.engine"] = sub
    return importlib.import_module("oral_coach.engine.hub_client"), importlib.import_module("oral_coach.engine.auth")


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def wait_for(pred: Callable[[], Any], timeout: float = 20.0, what: str = "") -> Any:
    end = time.time() + timeout
    while time.time() < end:
        v = pred()
        if v:
            return v
        time.sleep(0.05)
    raise AssertionError(f"timed out waiting for {what}")


class FakeEngineServer:
    """Answers GET /avatar/api/health and POST /avatar/api/engine/shutdown (Bearer client_token)."""

    def __init__(self) -> None:
        self.engine_id = ""
        self.client_token = ""
        self.shutdown = threading.Event()
        self.seen_auth: list[str] = []
        outer = self

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a: Any) -> None:
                pass

            def _send(self, code: int, body: dict[str, Any]) -> None:
                data = json.dumps(body).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def _ok(self) -> bool:
                auth = self.headers.get("Authorization", "")
                outer.seen_auth.append(auth)
                return auth == f"Bearer {outer.client_token}"

            def do_GET(self) -> None:  # noqa: N802
                if self.path == "/avatar/api/health" and self._ok():
                    return self._send(200, {"ok": True, "engine_id": outer.engine_id, "ready": True,
                                            "warmup": {"state": "ready", "progress": 1.0}})
                self._send(401, {"error": {"code": "unauthorized"}})

            def do_POST(self) -> None:  # noqa: N802
                self.rfile.read(int(self.headers.get("Content-Length") or 0))
                if self.path == "/avatar/api/engine/shutdown" and self._ok():
                    outer.shutdown.set()
                    return self._send(202, {"ok": True, "accepted": True, "stage": "stopping"})
                self._send(401, {"error": {"code": "unauthorized"}})

        self.port = free_port()
        self.server = ThreadingHTTPServer(("127.0.0.1", self.port), H)
        self.url = f"http://127.0.0.1:{self.port}"
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()


class EngineScript:
    """What the Colab engine does, through the real hub_client."""

    def __init__(self, client: Any, engine: FakeEngineServer, hub_client_mod: Any) -> None:
        self.c = client
        self.engine = engine
        self.hc = hub_client_mod
        self.session_id = new_ulid()
        self.clips = {"u0": new_ulid(), "u1": new_ulid(), "n0": new_ulid()}
        self.done = threading.Event()
        self.errors: list[str] = []
        self.talked = threading.Event()
        self.context: list[dict[str, Any]] = []

    def blob(self, key: str, kind: str, turn: int) -> None:
        data = AUDIO + key.encode()
        ok = self.c.ingest_blob(data, session_id=self.session_id, clip_id=self.clips[key], kind=kind, turn_index=turn,
                                duration_s=2.0, sha256=hashlib.sha256(data).hexdigest())
        if not ok:
            self.errors.append(f"blob {key}")

    def run(self) -> None:
        try:
            c = self.c
            for st, p in (("gpu", 1.0), ("deps", 0.5), ("weights", 0.4)):
                assert c.stage(st, progress=p, message=f"{st} …")
            c.register(self.engine.url, {"auth_mode": "x", "gpu": "NVIDIA L4", "versions": {"protocol": 1},
                                         "capabilities": {"coach": True, "duplex": True, "assess": False}})
            assert c.stage("warmup", progress=0.7)
            assert c.stage("ready", progress=1.0, detail={"llm": "ready"})
            c.heartbeat({"stage": "ready", "idle_s": 3.0, "idle_shutdown_in_s": 897.0, "hard_remaining_s": 7000.0,
                         "conversation_state": "listening", "mode": "coach", "active_session": self.session_id})
            self.context = c.context(self.session_id, limit=3)
            # two turns, each with its user clip
            texts = ["I have a meeting yesterday.", "He very like the plan."]
            for i, text in enumerate(texts):
                self.blob(f"u{i}", "user", i)
                ok = c.ingest_turn({"session_id": self.session_id, "turn_index": i,
                                    "user": {"text": text, "t_offset_s": 5.0 + 10 * i, "audio_seconds": 2.0,
                                             "clip_id": self.clips[f"u{i}"], "assessment": None},
                                    "ai": {"text": "Oh nice!", "t_offset_s": 8.0 + 10 * i, "interrupted": False,
                                           "reply_id": i}, "silent_note_count": 0})
                if not ok:
                    self.errors.append(f"turn {i}")
            self.talked.set()
            # keep heart-beating until the hub asks us to shut down
            while not self.engine.shutdown.wait(0.2):
                resp = c.heartbeat({"stage": "ready", "idle_s": 1.0})
                if resp.get("action") == "stop":
                    break
            assert c.stage("stopping", message="收尾")
            self.blob("n0", "native", 0)
            body = {"session_id": self.session_id, "status": "finalized", "reason": "hub",
                    "clips": list(self.clips.values()),
                    "turns": [{"session_id": self.session_id, "turn_index": i,
                               "user": {"text": t, "clip_id": self.clips[f"u{i}"]}, "ai": {"text": "Oh nice!"},
                               "silent_note_count": 1} for i, t in enumerate(texts)],
                    "review": self.review(texts)}
            res = c.ingest_session(body)
            if not res.get("ok"):
                self.errors.append(f"session {res}")
            assert c.stage("stopped", detail={"reason": "hub", "sessions": [{"session_id": self.session_id,
                                                                            "hub_saved": bool(res.get("ok"))}]})
        except Exception as exc:  # noqa: BLE001
            self.errors.append(repr(exc))
        finally:
            self.done.set()

    def review(self, texts: list[str]) -> dict[str, Any]:
        return {
            "schema": "oral-coach.review.v1", "session_id": self.session_id, "character": "maple",
            "scenario": "free_talk", "level": "B1", "mode": "coach", "started_at": "2026-12-11T08:01:02+00:00",
            "ended_at": "2026-12-11T08:15:04+00:00", "duration_s": 842, "words": 12, "turns": 2,
            "scores": {"overall": 70, "pron": None, "fluency": None, "grammar": 64, "vocab": 74, "cefr": "B1"},
            "pron_validated": False, "fluency_validated": False, "summary_zh": "不错",
            "fluency": {"wpm": 100, "pauses_gt1s": 2, "fillers": [{"w": "um", "n": 1}]},
            "sentences": [
                {"id": "c1", "turn_index": 0, "original": texts[0], "natural": "I had a meeting yesterday.",
                 "prompt_zh": "我昨天开了个会。", "categories": ["tense"], "explanation_zh": "过去式",
                 "user_audio": self.clips["u0"], "native_audio": self.clips["n0"]},
                {"id": "c2", "turn_index": 1, "original": texts[1], "natural": "He really likes the plan.",
                 "prompt_zh": "他很喜欢这个计划。", "categories": ["agreement"], "explanation_zh": "…",
                 "user_audio": self.clips["u1"], "native_audio": None}],
            "targets": [], "tips_zh": ["多练过去式"],
            "transcript": [{"role": "ai", "text": "Hi!", "zh": "嗨", "t": 0.0},
                           {"role": "user", "text": texts[0], "t": 5.0, "turn_index": 0, "clip_id": self.clips["u0"]},
                           {"role": "ai", "text": "Oh nice!", "t": 8.0}],
            "legacy_markdown": "# 复盘"}


class HubServer:
    def __init__(self, settings: Settings, hub: Any) -> None:
        cfg = uvicorn.Config(create_app(settings, hub=hub), host="127.0.0.1", port=settings.port, log_level="warning",
                             lifespan="on")
        self.server = uvicorn.Server(cfg)
        self.thread = threading.Thread(target=self.server.run, daemon=True)
        self.thread.start()
        wait_for(lambda: self.server.started, 10, "uvicorn start")

    def close(self) -> None:
        self.server.should_exit = True
        self.thread.join(10)


@pytest.fixture
def e2e(tmp_path: Path, settings: Settings):  # type: ignore[no-untyped-def]
    hub_client_mod, auth_mod = _engine_modules()
    port = free_port()
    s = settings.with_(dev=True, port=port, cookie_secure=False, public_origin=f"http://127.0.0.1:{port}",
                       engine_url_re=r"^http://127\.0\.0\.1:\d+/?$")
    runner = FakeRunner()
    engine = FakeEngineServer()
    hub = build_hub(s, runner=runner, rclone=Rclone(s.rclone_bin))
    server = HubServer(s, hub)
    old_re = hub_client_mod.GRADIO_LIVE_RE
    hub_client_mod.GRADIO_LIVE_RE = re.compile(r"^http://127\.0\.0\.1:\d+/?$")  # the fake engine is local http
    base = f"http://127.0.0.1:{port}"
    browser = httpx.Client(base_url=base, timeout=10, headers={
        "Origin": base, "Sec-Fetch-Site": "same-origin", "X-Requested-With": "oral-hub"})
    ctx = types.SimpleNamespace(settings=s, hub=hub, runner=runner, engine=engine, base=base, browser=browser,
                                hc=hub_client_mod, auth=auth_mod)
    try:
        yield ctx
    finally:
        browser.close()
        hub_client_mod.GRADIO_LIVE_RE = old_re
        server.close()
        engine.close()


class SSEReader(threading.Thread):
    def __init__(self, base: str, cookies: httpx.Cookies) -> None:
        super().__init__(daemon=True)
        self.client = httpx.Client(base_url=base, cookies=cookies, timeout=httpx.Timeout(30, read=30))
        self.events: list[dict[str, Any]] = []
        self.headers: dict[str, str] = {}
        self.stop = threading.Event()

    def run(self) -> None:
        try:
            with self.client.stream("GET", "/api/engine/events") as r:
                self.headers = dict(r.headers)
                buf = ""
                for chunk in r.iter_text():
                    buf += chunk
                    while "\n\n" in buf:
                        frame, buf = buf.split("\n\n", 1)
                        for line in frame.splitlines():
                            if line.startswith("data: "):
                                self.events.append(json.loads(line[6:]))
                    if self.stop.is_set():
                        break
        except httpx.HTTPError:
            pass
        finally:
            self.client.close()


def test_e2e_auto_engine_full_flow(e2e, caplog) -> None:  # type: ignore[no-untyped-def]
    import logging
    caplog.set_level(logging.DEBUG)
    b = e2e.browser
    assert b.get("/api/me").status_code == 401
    r = b.post("/api/auth/login", json={"password": TEST_PASSWORD, "remember": True})
    assert r.status_code == 200, r.text
    sse = SSEReader(e2e.base, b.cookies)
    sse.start()
    wait_for(lambda: sse.events, 10, "first SSE frame")
    assert sse.events[0]["type"] == "status" and sse.events[0]["state"] == "off"
    assert sse.headers["content-type"].startswith("text/event-stream")
    assert sse.headers["cache-control"] == "no-cache, no-transform" and sse.headers["x-accel-buffering"] == "no"

    scripts: list[EngineScript] = []

    def on_submit(env_text: str, job: dict[str, Any]) -> None:
        env = dict(line.split("=", 1) for line in env_text.strip().splitlines())
        e2e.engine.engine_id, e2e.engine.client_token = env["ORAL_ENGINE_ID"], env["ORAL_CLIENT_TOKEN"]
        client = e2e.hc.HubClient(env["ORAL_HUB_URL"], env["ORAL_ENGINE_ID"], e2e.auth.BearerAuth(env["ORAL_SESSION_TOKEN"]),
                                  timeout=10.0, log=lambda m: None, sleep=lambda s: time.sleep(min(s, 0.1)))
        script = EngineScript(client, e2e.engine, e2e.hc)
        scripts.append(script)
        threading.Thread(target=script.run, daemon=True).start()

    e2e.runner.on_submit = on_submit
    r = b.post("/api/engine/start", json={})
    assert r.status_code == 202, r.text
    eid = r.json()["engine_id"]
    assert b.post("/api/engine/start", json={}).json()["existing"] is True
    wait_for(lambda: scripts and scripts[0].talked.is_set(), 20, "engine talked")
    script = scripts[0]
    snap = b.get("/api/engine/status").json()
    assert snap["state"] == "ready" and snap["engine_id"] == eid and snap["gpu"] == "NVIDIA L4"
    conn = b.get("/api/engine/connection").json()
    assert conn["engine_url"] == e2e.engine.url and conn["client_token"] == e2e.engine.client_token
    assert f"Bearer {e2e.engine.client_token}" in e2e.engine.seen_auth  # hub probed with the client token
    part = b.get(f"/api/sessions/{script.session_id}").json()
    assert part["status"] == "partial" and len(part["review"]["transcript"]) == 4

    assert b.post("/api/engine/stop", json={}).status_code == 202
    wait_for(script.done.is_set, 20, "engine finished")
    assert script.errors == []
    wait_for(lambda: b.get("/api/engine/status").json()["state"] == "off", 10, "engine off")
    run = e2e.hub.engine.row(eid)
    assert run["hub_saved"] == 1 and run["end_reason"] == "hub"

    view = b.get(f"/api/sessions/{script.session_id}").json()
    assert view["status"] == "finalized" and view["review"]["summary_zh"] == "不错"
    native = view["audio"][script.clips["n0"]]
    assert native["kind"] == "native"
    a = b.get(native["url"], headers={"Range": "bytes=4-11"})
    assert a.status_code == 206 and a.content == (AUDIO + b"n0")[4:12]
    turns = e2e.hub.db.all("SELECT * FROM turns WHERE session_id=? ORDER BY turn_index", (script.session_id,))
    assert [t["silent_note_count"] for t in turns] == [1, 1]  # final values from ingest/session.turns
    due = b.get("/api/srs/due?type=error").json()
    assert {i["natural"] for i in due["items"]} == {"I had a meeting yesterday.", "He really likes the plan."}
    home = b.get("/api/me/home").json()
    assert home["today"]["sessions"] in (0, 1)  # review started_at is a fixed date; stats land on that day
    assert e2e.hub.db.scalar("SELECT SUM(session_count) FROM daily_stats") == 1

    sse.stop.set()
    types_seen = [(e["type"], e.get("state") or e.get("code")) for e in sse.events]
    assert ("status", "starting") in types_seen and ("status", "ready") in types_seen
    assert ("notice", "ready") in types_seen and ("notice", "stopped") in types_seen
    stages = [e.get("stage") for e in sse.events if e["type"] == "status"]
    for st in ("queue", "gpu", "deps", "weights", "warmup", "ready", "stopping"):
        assert st in stages, st
    assert [e for e in sse.events if e["type"] == "status"][-1]["state"] == "off"
    assert e2e.runner.stops == []  # graceful path, the runner's own monitor releases the VM

    assert b.post("/api/auth/logout", json={}).status_code == 200
    assert b.get("/api/me").status_code == 401
    env = dict(line.split("=", 1) for line in e2e.runner.submits[0]["env"].strip().splitlines())
    for secret in (env["ORAL_SESSION_TOKEN"], env["ORAL_CLIENT_TOKEN"], TEST_PASSWORD):
        assert secret not in caplog.text  # nothing sensitive in the hub's logs


def test_e2e_manual_notebook_hmac(e2e) -> None:  # type: ignore[no-untyped-def]
    b = e2e.browser
    b.post("/api/auth/login", json={"password": TEST_PASSWORD, "remember": False})
    eid = new_ulid()
    e2e.engine.engine_id = eid
    e2e.engine.client_token = e2e.auth.derive_key(TEST_SHARED_SECRET, "client", eid)
    client = e2e.hc.HubClient(e2e.base, eid, e2e.auth.HmacAuth(TEST_SHARED_SECRET, eid), timeout=10.0,
                              log=lambda m: None, sleep=lambda s: None)
    script = EngineScript(client, e2e.engine, e2e.hc)
    with e2e.hub.db.tx() as c:  # one target so the signed GET /context has something to return
        from oral_hub import srs
        srs.upsert_error_item(c, {"original": "I look forward to see you.", "natural": "I'm looking forward to seeing you.",
                                  "categories": ["collocation"]}, session_id="seed")
    t = threading.Thread(target=script.run, daemon=True)
    t.start()
    wait_for(script.talked.is_set, 20, "manual engine talked")
    assert script.context and script.context[0]["natural"] == "I'm looking forward to seeing you."
    snap = b.get("/api/engine/status").json()
    assert snap["mode"] == "manual" and snap["state"] == "ready"
    assert b.get("/api/engine/connection").json()["client_token"] == e2e.engine.client_token
    assert b.post("/api/engine/stop", json={}).status_code == 202
    wait_for(script.done.is_set, 20, "manual engine finished")
    assert script.errors == []
    assert b.get(f"/api/sessions/{script.session_id}").json()["status"] == "finalized"
    assert e2e.hub.db.scalar("SELECT COUNT(*) FROM hmac_nonces") > 5
