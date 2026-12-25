"""Shared fixtures. Every credential here is a throwaway test value, never a real one."""

from __future__ import annotations

import json
import stat
import sys
import threading
from pathlib import Path
from typing import Any

import httpx
import pytest
from argon2 import PasswordHasher
from fastapi.testclient import TestClient

from oral_hub.app import build_hub, create_app
from oral_hub.config import Settings
from oral_hub.engine.probe import EngineHttp
from oral_hub.rclone import Rclone

HUB_DIR = Path(__file__).resolve().parents[1]
REPO = HUB_DIR.parent
TEST_PASSWORD = "test-only-passphrase-123"                    # throwaway
TEST_SHARED_SECRET = "test-shared-secret-0123456789abcdef"    # throwaway
ORIGIN = "https://oral.example.com"
TEST_HASH = PasswordHasher(time_cost=1, memory_cost=8192, parallelism=1).hash(TEST_PASSWORD)


def make_fake_rclone(root: Path) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    script = root / "rclone"
    script.write_text(
        f"#!{sys.executable}\nimport sys\nsys.path.insert(0, {str(HUB_DIR)!r})\n"
        f"from tests.fake_rclone import main\nsys.exit(main({str(root)!r}, sys.argv[1:]))\n",
        encoding="utf-8",
    )
    script.chmod(script.stat().st_mode | stat.S_IEXEC)
    return script


def rclone_calls(root: Path) -> list[list[str]]:
    f = root / "calls.log"
    return [json.loads(x) for x in f.read_text().splitlines()] if f.exists() else []


class FakeRunner:
    """Stands in for colab-autolab (through the RunnerLike adapter API)."""

    def __init__(self) -> None:
        self.submits: list[dict[str, Any]] = []
        self.stops: list[str] = []
        self.jobs: dict[str, dict[str, Any]] = {}
        self.result: dict[str, Any] | None = None
        self.monitored: set[str] = set()
        self.on_submit: Any = None
        self.reconciled: list[str] = []
        self.raise_on_submit: Exception | None = None
        self.lock = threading.Lock()

    def submit(self, snapshot_dir: str) -> dict[str, Any]:
        snap = Path(snapshot_dir)
        files = sorted(str(p.relative_to(snap)) for p in snap.rglob("*") if p.is_file())
        env = (snap / "oral_engine.env").read_text()
        mode = stat.S_IMODE((snap / "oral_engine.env").stat().st_mode)
        with self.lock:
            self.submits.append({"files": files, "env": env, "env_mode": mode, "dir": snapshot_dir})
        if self.raise_on_submit:
            raise self.raise_on_submit
        if self.result is not None:
            return self.result
        n = len(self.submits)
        job = {"job_id": f"job_test_{n}", "session_name": f"al-test{n}", "project": "oral-coach",
               "requester": "oral-hub", "status": "running",
               "drive_run_path": f"gdrive:Colab_AutoLab/runs/oral-coach_job_test_{n}",
               "created_at": "2026-12-11T08:00:00Z", "exit_code": None}
        self.jobs[job["job_id"]] = job
        self.monitored.add(job["job_id"])
        if self.on_submit:
            self.on_submit(env, job)
        return {"accepted": True, "mode": "async", "job": dict(job)}

    def list_jobs(self, limit: int = 50) -> list[dict[str, Any]]:
        return [dict(j) for j in self.jobs.values()][:limit]

    def load_state(self, job_id: str) -> dict[str, Any] | None:
        j = self.jobs.get(job_id)
        return dict(j) if j else None

    def reconcile(self, job_id: str) -> dict[str, Any] | None:
        self.reconciled.append(job_id)
        return self.load_state(job_id)

    def stop(self, job_id: str) -> dict[str, Any]:
        assert job_id, "stop_all must never be used"
        self.stops.append(job_id)
        if job_id in self.jobs:
            self.jobs[job_id]["status"] = "stopped"
        return {"mode": "fallback_stop"}

    def has_monitor(self, job_id: str) -> bool:
        return job_id in self.monitored


class EngineStub:
    """httpx MockTransport handler playing the Colab engine for probe / shutdown."""

    def __init__(self) -> None:
        self.engine_id: str | None = None
        self.token: str | None = None
        self.mode = "ok"
        self.calls: list[tuple[str, str]] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.calls.append((request.method, str(request.url)))
        if self.mode == "redirect":
            return httpx.Response(302, headers={"Location": "http://169.254.169.254/latest/meta-data/"})
        auth = request.headers.get("authorization", "")
        if self.token and auth != f"Bearer {self.token}":
            return httpx.Response(401, json={"error": {"code": "unauthorized"}})
        if request.url.path == "/avatar/api/health":
            if self.mode == "huge":
                return httpx.Response(200, content=b"{" + b" " * 40000 + b"}")
            return httpx.Response(200, json={"ok": True, "engine_id": self.engine_id, "ready": self.mode != "warming",
                                             "warmup": {"state": "ready"}})
        if request.url.path == "/avatar/api/engine/shutdown":
            if self.mode == "down":
                return httpx.Response(503)
            return httpx.Response(202, json={"ok": True, "accepted": True, "stage": "stopping"})
        return httpx.Response(404)


class Clock:
    def __init__(self, t: float = 1_800_000_000.0) -> None:
        self.t = t

    def __call__(self) -> float:
        return self.t

    def advance(self, s: float) -> None:
        self.t += s


@pytest.fixture
def rclone_root(tmp_path: Path) -> Path:
    return tmp_path / "drive"


@pytest.fixture
def settings(tmp_path: Path, rclone_root: Path) -> Settings:
    webapp = tmp_path / "webapp"
    webapp.mkdir()
    (webapp / "index.html").write_text("<!doctype html><title>t</title>shell", encoding="utf-8")
    (webapp / "app.3f9a1c2b.js").write_text("console.log(1)", encoding="utf-8")
    (webapp / "sw.js").write_text("self.x=1", encoding="utf-8")
    return Settings(data_dir=tmp_path / "data", backup_dir=tmp_path / "backups", webapp_dir=webapp, repo_dir=REPO,
                    password_hash=TEST_HASH, shared_secret=TEST_SHARED_SECRET, engine_auto=False, background=False,
                    rclone_bin=str(make_fake_rclone(rclone_root)))


@pytest.fixture
def runner() -> FakeRunner:
    return FakeRunner()


@pytest.fixture
def engine_stub() -> EngineStub:
    return EngineStub()


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def hub(settings: Settings, runner: FakeRunner, engine_stub: EngineStub, clock: Clock):  # type: ignore[no-untyped-def]
    h = build_hub(settings, runner=runner, rclone=Rclone(settings.rclone_bin),
                  http=EngineHttp(httpx.MockTransport(engine_stub)), clock=clock, inline=True)
    yield h
    h.db.close()


@pytest.fixture
def app(settings: Settings, hub):  # type: ignore[no-untyped-def]
    return create_app(settings, hub=hub)


def csrf_headers() -> dict[str, str]:
    return {"Origin": ORIGIN, "Sec-Fetch-Site": "same-origin", "X-Requested-With": "oral-hub"}


@pytest.fixture
def client(app):  # type: ignore[no-untyped-def]
    with TestClient(app, base_url=ORIGIN) as c:
        yield c


def login(client: TestClient, password: str = TEST_PASSWORD, headers: dict[str, str] | None = None,
          **extra: Any) -> httpx.Response:
    return client.post("/api/auth/login", json={"password": password, "remember": True, **extra},
                       headers={**csrf_headers(), **(headers or {})})


@pytest.fixture
def authed(client: TestClient) -> TestClient:
    r = login(client)
    assert r.status_code == 200, r.text
    client.headers.update(csrf_headers())
    return client


@pytest.fixture
def eng(authed: TestClient, hub, engine_stub, runner) -> dict[str, Any]:  # type: ignore[no-untyped-def]
    """A ready auto engine; ``h`` are its Bearer callback headers."""
    from tests.test_engine import _ready_engine

    eid, st, _ = _ready_engine(authed, hub, engine_stub, runner)
    return {"eid": eid, "h": {"Authorization": f"Bearer {st}", "X-Engine-Id": eid}}
