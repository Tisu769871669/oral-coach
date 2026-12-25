"""Engine control: idempotent start, autolab call shape, busy/approval, stop, reconcile, watchdog."""

from __future__ import annotations

import os
import subprocess
import sys
import types
from typing import Any

import pytest
from fastapi.testclient import TestClient

from oral_hub.engine.runner import MAX_WALL_HOURS, AutolabRunner
from tests.conftest import Clock, EngineStub, FakeRunner, rclone_calls


def _env(text: str) -> dict[str, str]:
    return dict(line.split("=", 1) for line in text.strip().splitlines())


def test_start_is_idempotent_and_snapshot_is_minimal(authed: TestClient, runner: FakeRunner, hub) -> None:  # type: ignore[no-untyped-def]
    r = authed.post("/api/engine/start", json={})
    assert r.status_code == 202
    eid = r.json()["engine_id"]
    assert r.json()["existing"] is False
    r2 = authed.post("/api/engine/start", json={})
    assert r2.status_code == 200 and r2.json() == {"ok": True, "engine_id": eid, "state": "starting", "stage": "queue",
                                                  "existing": True}
    assert len(runner.submits) == 1
    sub = runner.submits[0]
    tops = {f.split("/")[0] for f in sub["files"]}
    assert tops == {"oral_coach", "pyproject.toml", "oral_engine.env"}
    assert not any(f.startswith("oral_coach/web/models/") or "__pycache__" in f for f in sub["files"])
    assert sub["env_mode"] == 0o600
    env = _env(sub["env"])
    assert set(env) == {"ORAL_ENGINE_ID", "ORAL_SESSION_TOKEN", "ORAL_CLIENT_TOKEN", "ORAL_STARTED_AT",
                        "ORAL_EXPIRES_AT", "ORAL_HUB_URL"}
    assert env["ORAL_ENGINE_ID"] == eid and env["ORAL_SESSION_TOKEN"] != env["ORAL_CLIENT_TOKEN"]
    assert len(env["ORAL_SESSION_TOKEN"]) >= 43
    assert int(env["ORAL_EXPIRES_AT"]) - int(env["ORAL_STARTED_AT"]) == 3 * 3600
    # the temp snapshot is gone afterwards; session token only stored hashed
    import os
    assert not os.path.exists(sub["dir"])
    row = hub.engine.row(eid)
    assert row["job_id"] == "job_test_1" and row["session_token_hash"] != env["ORAL_SESSION_TOKEN"]
    snap = authed.get("/api/engine/status").json()
    assert snap["state"] == "starting" and snap["stage"] == "queue" and snap["can_start"] is False
    assert [s["stage"] for s in snap["stages"]] == ["queue", "gpu", "deps", "weights", "warmup"]


@pytest.fixture
def autolab_src(tmp_path, monkeypatch):
    package = tmp_path / "src" / "colab_autolab"
    package.mkdir(parents=True)
    (package / "__init__.py").touch()
    (package / "supervisor.py").write_text("if __name__ == '__main__': print('fake supervisor')")
    monkeypatch.setattr(sys, "path", sys.path.copy())
    monkeypatch.setenv("PYTHONPATH", str(tmp_path / "existing"))
    return package.parent


def test_autolab_supervisor_subprocess(autolab_src):
    for _ in range(2):
        AutolabRunner(str(autolab_src), runner=object())
    assert os.environ["PYTHONPATH"].split(os.pathsep) == [str(autolab_src), str(autolab_src.parent / "existing")]
    child = subprocess.run([sys.executable, "-m", "colab_autolab.supervisor"], cwd=autolab_src.parent,
                           capture_output=True, text=True, check=True, timeout=10)
    assert child.stdout.strip() == "fake supervisor"


def test_preflight_blocks_submission_without_exposing_exception(autolab_src, hub):
    from unittest.mock import Mock

    (autolab_src / "colab_autolab/supervisor.py").write_text("raise ImportError('private diagnostic')")
    runner = Mock()
    hub.engine.runner = AutolabRunner(str(autolab_src), runner=runner)
    eid = hub.engine.start()[1]["engine_id"]
    runner.run_experiment.assert_not_called()
    assert hub.engine.row(eid)["end_reason"] == "keepalive_preflight_failed"
    status = hub.engine.snapshot()
    assert status["state"] == "error" and "PYTHONPATH" in status["error"]["message"]
    assert "private diagnostic" not in str(status)


def test_autolab_adapter_call_shape(monkeypatch: pytest.MonkeyPatch, autolab_src) -> None:
    calls: dict[str, Any] = {}

    class Cfg:
        max_wall_hours = 20.0

    disk_cfg = Cfg()

    class FakeER:
        def __init__(self, cfg: Any) -> None:
            calls["cfg"] = cfg

        def run_experiment(self, **kw: Any) -> dict[str, Any]:
            calls["kw"] = kw
            return {"accepted": True}

        def stop_job(self, *, job_id: str | None = None, stop_all: bool = False) -> dict[str, Any]:
            calls["stop"] = (job_id, stop_all)
            return {}

    pkg = types.ModuleType("colab_autolab")
    cfgmod = types.ModuleType("colab_autolab.config")
    cfgmod.load_config = lambda: disk_cfg  # type: ignore[attr-defined]
    runmod = types.ModuleType("colab_autolab.runner")
    runmod.ExperimentRunner = FakeER  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "colab_autolab", pkg)
    monkeypatch.setitem(sys.modules, "colab_autolab.config", cfgmod)
    monkeypatch.setitem(sys.modules, "colab_autolab.runner", runmod)
    ar = AutolabRunner(str(autolab_src))
    assert calls["cfg"].max_wall_hours == MAX_WALL_HOURS == 2.3
    assert disk_cfg.max_wall_hours == 20.0  # on-disk config object untouched (deep copy)
    ar.submit("/tmp/snap")
    kw = calls["kw"]
    assert kw["approved"] is False and kw["notify"] is False and kw["wait"] is False
    assert kw["requester"] == "oral-hub" and kw["project"] == "oral-coach" and kw["preferred_gpu"] == "L4"
    assert kw["max_cu_budget"] == 15 and kw["local_code_dir"] == "/tmp/snap"
    assert "TOKEN" not in kw["command"]
    ar.stop("job_1")
    assert calls["stop"] == ("job_1", False)
    with pytest.raises(ValueError):
        ar.stop("")


def test_busy_shows_holder(authed: TestClient, runner: FakeRunner) -> None:
    runner.jobs["job_r"] = {"job_id": "job_r", "session_name": "al-render", "project": "other-job",
                            "requester": "self", "status": "running", "started_at": "2026-12-11T08:00:00Z",
                            "estimated_hours": 1.5}
    runner.result = {"accepted": False, "reason": "concurrency_limit", "active_sessions": [{"name": "al-render"}]}
    authed.post("/api/engine/start", json={})
    snap = authed.get("/api/engine/status").json()
    assert snap["state"] == "busy" and snap["busy"] == {"holder": "other-job", "eta": "2026-12-11T09:30:00Z"}
    assert snap["can_start"] is True
    assert runner.stops == []  # never touches the other job


def test_approval_required_is_shown_not_bypassed(authed: TestClient, runner: FakeRunner) -> None:
    runner.result = {"accepted": False, "reason": "approval_required", "message": "x",
                     "plan": {"approval_reasons": ["余额 150 CU 低于 200 CU 保护线"]}}
    authed.post("/api/engine/start", json={})
    snap = authed.get("/api/engine/status").json()
    assert snap["state"] == "error" and snap["error"]["code"] == "approval_required"
    assert snap["error"]["reasons"] == ["余额 150 CU 低于 200 CU 保护线"]
    # a new start is allowed (a fresh submission, still approved=False)
    assert authed.post("/api/engine/start", json={}).status_code == 202


def test_submit_exception_is_error(authed: TestClient, runner: FakeRunner) -> None:
    runner.raise_on_submit = RuntimeError("boom with secret-ish detail")
    authed.post("/api/engine/start", json={})
    snap = authed.get("/api/engine/status").json()
    assert snap["state"] == "error" and snap["error"]["code"] == "start_failed"
    assert "secret-ish" not in snap["error"]["message"]


def test_auto_unavailable(authed: TestClient, hub) -> None:  # type: ignore[no-untyped-def]
    hub.engine.runner = None
    r = authed.post("/api/engine/start", json={})
    assert r.status_code == 503 and r.json()["error"]["code"] == "engine_auto_unavailable"


def _ready_engine(authed: TestClient, hub, engine_stub: EngineStub, runner: FakeRunner) -> tuple[str, str, str]:  # type: ignore[no-untyped-def]
    eid = authed.post("/api/engine/start", json={}).json()["engine_id"]
    env = _env(runner.submits[-1]["env"])
    engine_stub.engine_id, engine_stub.token = eid, env["ORAL_CLIENT_TOKEN"]
    h = {"Authorization": f"Bearer {env['ORAL_SESSION_TOKEN']}", "X-Engine-Id": eid}
    base = {"protocol": 1, "engine_id": eid}
    assert authed.post("/api/engine/stage", json={**base, "stage": "gpu"}, headers=h).status_code == 200
    r = authed.post("/api/engine/register", json={**base, "engine_url": "https://abc123.gradio.live", "gpu": "NVIDIA L4",
                                                  "capabilities": {"coach": True}}, headers=h)
    assert r.status_code == 200, r.text
    assert authed.post("/api/engine/stage", json={**base, "stage": "ready", "detail": {"llm": "ready"}},
                       headers=h).status_code == 200
    return eid, env["ORAL_SESSION_TOKEN"], env["ORAL_CLIENT_TOKEN"]


def test_ready_connection_and_env_file_deleted(authed: TestClient, hub, engine_stub, runner, rclone_root) -> None:  # type: ignore[no-untyped-def]
    env_on_drive = rclone_root / "gdrive" / "Colab_AutoLab/runs/oral-coach_job_test_1/code/oral_engine.env"
    env_on_drive.parent.mkdir(parents=True)
    env_on_drive.write_text("placeholder")
    eid, _, ct = _ready_engine(authed, hub, engine_stub, runner)
    assert not env_on_drive.exists()
    dels = [c for c in rclone_calls(rclone_root) if c[0] == "deletefile"]
    assert dels and "--drive-use-trash=false" in dels[0]
    assert hub.engine.row(eid)["env_file_deleted"] == 1
    conn = authed.get("/api/engine/connection")
    assert conn.status_code == 200 and conn.headers["cache-control"] == "no-store"
    assert conn.json()["client_token"] == ct and conn.json()["engine_url"] == "https://abc123.gradio.live"
    snap = authed.get("/api/engine/status").json()
    assert snap["state"] == "ready" and snap["gpu"] == "NVIDIA L4" and snap["hard_remaining_s"] == 7200


def test_connection_not_ready(authed: TestClient) -> None:
    r = authed.get("/api/engine/connection")
    assert r.status_code == 409 and r.json()["error"]["code"] == "engine_not_ready"


def test_stop_graceful_then_force(authed: TestClient, hub, engine_stub, runner, clock: Clock) -> None:  # type: ignore[no-untyped-def]
    eid, st, _ = _ready_engine(authed, hub, engine_stub, runner)
    r = authed.post("/api/engine/stop", json={})
    assert r.status_code == 202 and r.json()["state"] == "stopping"
    assert ("POST", "https://abc123.gradio.live/avatar/api/engine/shutdown") in engine_stub.calls
    assert authed.post("/api/engine/stop", json={}).status_code == 202  # idempotent
    hb = authed.post("/api/engine/heartbeat", json={"engine_id": eid, "stage": "ready"},
                     headers={"Authorization": f"Bearer {st}", "X-Engine-Id": eid})
    assert hb.json() == {"ok": True, "action": "stop"}
    assert authed.post("/api/engine/start", json={}).status_code == 409
    clock.advance(241)
    runner.monitored.clear()
    runner.jobs["job_test_1"]["status"] = "running"
    hub.engine._last_poll.clear()
    runner.jobs["job_test_1"]["status"] = "running"
    hub.engine.tick()
    assert runner.stops == ["job_test_1"]
    assert hub.engine.row(eid)["ended_ts"] is not None
    hub.engine.tick()
    assert runner.stops == ["job_test_1"]  # only once


def test_stop_unreachable_engine_forces_stop_job(authed: TestClient, hub, engine_stub, runner) -> None:  # type: ignore[no-untyped-def]
    _ready_engine(authed, hub, engine_stub, runner)
    engine_stub.mode = "down"
    authed.post("/api/engine/stop", json={})
    assert runner.stops == ["job_test_1"]
    assert authed.get("/api/engine/status").json()["state"] == "off"


def test_stopped_stage_ends_run_and_hub_saved(authed: TestClient, hub, engine_stub, runner) -> None:  # type: ignore[no-untyped-def]
    eid, st, _ = _ready_engine(authed, hub, engine_stub, runner)
    h = {"Authorization": f"Bearer {st}", "X-Engine-Id": eid}
    r = authed.post("/api/engine/stage", headers=h, json={"engine_id": eid, "stage": "stopped",
                    "detail": {"reason": "idle", "sessions": [{"session_id": "01JF9A0B1C2D3E4F5G6H7J8K9M", "hub_saved": True}]}})
    assert r.status_code == 200
    row = hub.engine.row(eid)
    assert row["ended_ts"] is not None and row["hub_saved"] == 1 and row["end_reason"] == "idle"
    assert runner.stops == []  # runner's own monitor thread releases the VM
    # further callbacks are refused
    r = authed.post("/api/engine/heartbeat", headers=h, json={"engine_id": eid})
    assert r.status_code == 409 and r.json()["error"]["code"] == "engine_not_active"


def test_watchdog_heartbeat_and_deadline(authed: TestClient, hub, engine_stub, runner, clock: Clock) -> None:  # type: ignore[no-untyped-def]
    eid, st, _ = _ready_engine(authed, hub, engine_stub, runner)
    clock.advance(61)
    hub.engine.tick()
    assert hub.engine.row(eid)["state"] == "reconnecting"
    authed.post("/api/engine/heartbeat", headers={"Authorization": f"Bearer {st}", "X-Engine-Id": eid},
                json={"engine_id": eid, "stage": "ready", "idle_shutdown_in_s": 800, "hard_remaining_s": 7000})
    assert hub.engine.row(eid)["state"] == "ready"
    clock.advance(181)
    hub.engine.tick()
    assert runner.stops == ["job_test_1"]


def test_watchdog_hub_restart_grace(authed: TestClient, hub, engine_stub, runner, clock: Clock) -> None:  # type: ignore[no-untyped-def]
    eid, _, _ = _ready_engine(authed, hub, engine_stub, runner)
    clock.advance(1000)                  # hub was down for a while...
    hub.engine.hub_started_ts = clock()  # ...and just restarted
    hub.engine.tick()
    assert hub.engine.row(eid)["state"] == "ready" and runner.stops == []


def test_watchdog_deadline(authed: TestClient, hub, engine_stub, runner, clock: Clock) -> None:  # type: ignore[no-untyped-def]
    eid, st, _ = _ready_engine(authed, hub, engine_stub, runner)
    for _ in range(int((7200 + 600) / 50) + 1):
        clock.advance(50)
        authed.post("/api/engine/heartbeat", headers={"Authorization": f"Bearer {st}", "X-Engine-Id": eid},
                    json={"engine_id": eid, "stage": "ready"})
        hub.engine.tick()
    assert runner.stops == ["job_test_1"]


def test_startup_timeout(authed: TestClient, hub, runner, clock: Clock) -> None:  # type: ignore[no-untyped-def]
    authed.post("/api/engine/start", json={})
    clock.advance(3601)
    hub.engine.tick()
    assert runner.stops == ["job_test_1"]


def test_job_finished_while_monitored(authed: TestClient, hub, engine_stub, runner, clock: Clock) -> None:  # type: ignore[no-untyped-def]
    eid, _, _ = _ready_engine(authed, hub, engine_stub, runner)
    runner.jobs["job_test_1"]["status"] = "failed"
    runner.jobs["job_test_1"]["summary"] = "exit 1"
    clock.advance(31)
    hub.engine.tick()
    snap = authed.get("/api/engine/status").json()
    assert snap["state"] == "error" and snap["error"]["code"] == "job_failed"
    assert runner.stops == []


def test_reconcile_on_startup(hub, runner: FakeRunner, clock: Clock) -> None:  # type: ignore[no-untyped-def]
    eng = hub.engine
    now = clock()

    def add_run(eid: str, job: str | None, started: float) -> None:
        with hub.db.tx() as c:
            c.execute("INSERT INTO engine_runs(engine_id, mode, state, stage, job_id, created_at, started_ts, deadline_ts, "
                      "expires_ts, registered_ts, last_heartbeat_ts) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                      (eid, "auto", "ready", "ready", job, "2026-12-11T00:00:00Z", started, started + 7200,
                       started + 10800, started, started))

    def job(jid: str, **kw: Any) -> None:
        runner.jobs[jid] = {"job_id": jid, "project": "oral-coach", "requester": "oral-hub", "status": "running",
                            "session_name": "al-" + jid, "exit_code": None, **kw}

    job("orphan")                                   # no DB row → stop
    job("other", requester="self")                  # somebody else's benchmark job → never touch
    job("render", project="other-job", requester="self")
    job("alive")
    add_run("E_ALIVE", "alive", now - 600)          # healthy → adopt
    job("exited", exit_code=0)
    add_run("E_EXITED", "exited", now - 600)        # finished but VM still up → stop
    job("late")
    add_run("E_LATE", "late", now - 9000)           # past deadline + 10 min → stop
    add_run("E_NOJOB", None, now - 30)              # hub died mid-submit → end
    runner.jobs["gone"] = {"job_id": "gone", "project": "oral-coach", "requester": "oral-hub", "status": "succeeded"}
    add_run("E_GONE", "gone", now - 600)            # job already finished → end
    report = eng.reconcile_on_startup()
    assert sorted(runner.stops) == ["exited", "late", "orphan"]
    assert report["adopted"] == ["alive"]
    assert sorted(report["ended"]) == ["E_GONE", "E_NOJOB"]
    assert eng.row("E_ALIVE")["ended_ts"] is None
    for e in ("E_EXITED", "E_LATE", "E_NOJOB", "E_GONE"):
        assert eng.row(e)["ended_ts"] is not None
    # adopted job (no in-process monitor): when it exits, the watchdog releases the VM
    runner.jobs["alive"]["exit_code"] = 0
    runner.jobs["alive"]["status"] = "succeeded"
    eng.tick()
    assert runner.stops.count("alive") == 1 and eng.row("E_ALIVE")["ended_ts"] is not None


def test_manual_connect(authed: TestClient, hub, engine_stub: EngineStub) -> None:  # type: ignore[no-untyped-def]
    from oral_hub.engine.manager import derive_client_token
    from tests.conftest import TEST_SHARED_SECRET

    eid = "manual-20261211-080000-abc123"
    engine_stub.engine_id = eid
    engine_stub.token = derive_client_token(TEST_SHARED_SECRET, eid)
    for bad in ("http://abc.gradio.live", "https://abc.gradio.live:8443", "https://user@abc.gradio.live",
                "https://abc.gradio.live/x", "https://abc.gradio.live?x=1", "https://ABC-1.gradio.live",
                "https://abc.gradio.live.evil.com", "https://169.254.169.254"):
        r = authed.post("/api/engine/manual", json={"engine_url": bad, "engine_id": eid})
        assert r.status_code == 400, bad
    r = authed.post("/api/engine/manual", json={"engine_url": "https://abc123.gradio.live/", "engine_id": "wrong-id"})
    assert r.status_code == 502 and r.json()["error"]["code"] == "probe_failed"
    r = authed.post("/api/engine/manual", json={"engine_url": "https://abc123.gradio.live/", "engine_id": eid})
    assert r.status_code == 200, r.text
    assert r.json()["mode"] == "manual" and r.json()["state"] == "ready"
    conn = authed.get("/api/engine/connection").json()
    assert conn["client_token"] == engine_stub.token
    # rate limit: 10 per minute per IP
    codes = [authed.post("/api/engine/manual", json={"engine_url": "x", "engine_id": eid}).status_code for _ in range(10)]
    assert 429 in codes


def test_manual_disabled_without_secret(authed: TestClient, hub) -> None:  # type: ignore[no-untyped-def]
    hub.engine.s = hub.engine.s.with_(shared_secret="")
    r = authed.post("/api/engine/manual", json={"engine_url": "https://abc.gradio.live", "engine_id": "x"})
    assert r.status_code == 503


def test_engine_routes_require_login(client: TestClient) -> None:
    from tests.conftest import csrf_headers

    assert client.get("/api/engine/status").status_code == 401
    assert client.post("/api/engine/start", json={}, headers=csrf_headers()).status_code == 401
    assert client.get("/api/engine/connection").status_code == 401


def test_reconcile_then_stale_heartbeat_is_stopped(hub, runner: FakeRunner, clock: Clock) -> None:  # type: ignore[no-untyped-def]
    """Hub restarts (KillMode=process): an adopted job whose engine never heartbeats again is
    stopped 3 min after the restart, while one that resumes heartbeating keeps running."""
    now = clock()
    for eid, job in (("E_DEAD", "dead"), ("E_LIVE", "live")):
        runner.jobs[job] = {"job_id": job, "project": "oral-coach", "requester": "oral-hub", "status": "running",
                            "session_name": "al-" + job, "exit_code": None}
        with hub.db.tx() as c:  # last heartbeat 20 min ago (the hub was down for a while)
            c.execute("INSERT INTO engine_runs(engine_id, mode, state, stage, job_id, created_at, started_ts, deadline_ts, "
                      "expires_ts, registered_ts, ready_ts, last_heartbeat_ts, session_token_hash) "
                      "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                      (eid, "auto", "ready", "ready", job, "2026-12-11T00:00:00Z", now - 1800, now + 5400, now + 9000,
                       now - 1700, now - 1700, now - 1200, "h"))
    eng = hub.engine
    eng.hub_started_ts = now  # the process just started
    report = eng.reconcile_on_startup()
    assert sorted(report["adopted"]) == ["dead", "live"] and runner.stops == []
    eng.tick()
    assert runner.stops == []  # grace: engines get 3 min to reach the restarted hub
    for _ in range(4):
        clock.advance(50)
        with hub.db.tx() as c:  # E_LIVE heartbeats again
            c.execute("UPDATE engine_runs SET last_heartbeat_ts=? WHERE engine_id='E_LIVE'", (clock(),))
        eng.tick()
    assert runner.stops == ["dead"]  # adopted job, no in-process monitor → stop_job releases the VM
    assert eng.row("E_DEAD")["ended_ts"] is not None and eng.row("E_DEAD")["end_reason"] == "no_heartbeat"
    assert eng.row("E_LIVE")["ended_ts"] is None
    assert "dead" in runner.reconciled  # adopted jobs are polled with reconcile_job_status


def test_stop_retry_after_poll_and_release_failures(hub, runner, clock, monkeypatch):
    eng = hub.engine
    eid = eng.start()[1]["engine_id"]
    monkeypatch.setattr(runner, "load_state", lambda _: 1 / 0)
    stop = runner.stop
    monkeypatch.setattr(runner, "stop", lambda _: {"mode": "stop_error"})
    clock.advance(9000)
    eng.tick()
    assert eng.row(eid)["state"] == "stopping"
    assert eng.row(eid)["runner_stop_ts"] is None
    monkeypatch.setattr(runner, "stop", stop)
    clock.advance(61)
    eng.tick()
    assert runner.stops == ["job_test_1"]
    assert eng.row(eid)["ended_ts"]


def test_retry_orphan_stop(hub, runner, clock, monkeypatch):
    runner.jobs["lost"] = dict(project="oral-coach", requester="oral-hub", status="running", job_id="lost")
    with monkeypatch.context() as patch:
        patch.setattr(runner, "stop", lambda _: 1 / 0)
        assert not hub.engine.reconcile_on_startup()["stopped"]
    clock.advance(61)
    hub.engine.tick()
    assert runner.stops == ["lost"]


def test_reconcile_retries_and_skips_queued_submission(hub, runner, clock, monkeypatch):
    eng = hub.engine
    runner.jobs["lost"] = dict(project="oral-coach", requester="oral-hub", status="running", job_id="lost")
    with monkeypatch.context() as patch:
        patch.setattr(runner, "list_jobs", lambda _: 1 / 0)
        eng.reconcile_on_startup()
    queued = []
    with monkeypatch.context() as patch:
        patch.setattr(eng, "_bg", lambda fn, *args: queued.append((fn, args)))
        eid = eng.start()[1]["engine_id"]
    clock.advance(61)
    eng.tick()
    assert runner.stops == ["lost"]
    assert eng.row(eid)["ended_ts"] is None
    submit, args = queued[0]
    submit(*args)
    assert eng.row(eid)["job_id"] == "job_test_1"


def test_late_submission_is_stopped(hub, runner, clock):
    def timeout(*_):
        clock.advance(4000)
        hub.engine.tick()

    runner.on_submit = timeout
    eid = hub.engine.start()[1]["engine_id"]
    assert hub.engine.row(eid)["ended_ts"]
    assert runner.stops == ["job_test_1"]


def test_watchdog_ticks_while_maintenance_is_blocked(hub, monkeypatch):
    import threading
    from oral_hub.app import Background

    background = Background(hub)
    busy = threading.Event()
    tick = threading.Event()

    def maintenance():
        busy.set()
        background._stop.wait(3)

    monkeypatch.setattr(background, "_maintenance", maintenance)
    monkeypatch.setattr(hub.engine, "reconcile_on_startup", lambda: busy.wait(2))
    monkeypatch.setattr(hub.engine, "tick", tick.set)
    background.start()
    try:
        assert busy.wait(1) and tick.wait(1)
    finally:
        background.stop()


def test_short_lived_engine_workers_release_connections(hub):
    hub.engine.inline = False
    original = hub.db.conn()
    before = len(hub.db._all)
    for _ in range(5):
        hub.engine._bg(hub.db.scalar, "SELECT 1")
    hub.engine.join_background()
    assert len(hub.db._all) == before
    assert hub.db.conn() is original


def test_cancel_queued_start_without_submitting(hub, runner, monkeypatch):
    queued = []
    with monkeypatch.context() as patch:
        patch.setattr(hub.engine, "_bg", lambda fn, *args: queued.append((fn, args)))
        eid = hub.engine.start()[1]["engine_id"]
        hub.engine.stop()
    for fn, args in queued:
        fn(*args)
    assert not runner.submits
    assert hub.engine.row(eid)["ended_ts"]


def test_stale_timeout_snapshot_cannot_miss_accepted_job(hub, runner):
    eid = hub.engine.start()[1]["engine_id"]
    stale = dict(hub.engine.row(eid), job_id=None)
    hub.engine._stop_or_end(stale, "startup_timeout")
    assert runner.stops == ["job_test_1"]


def test_orphan_beyond_recent_jobs(hub, runner):
    for i in range(201):
        runner.jobs[str(i)] = dict(job_id=str(i), project="other", status="running")
    runner.jobs["ours"] = dict(job_id="ours", project="oral-coach", requester="oral-hub", status="running")
    assert hub.engine.reconcile_on_startup()["stopped"] == ["ours"]
    assert runner.stops == ["ours"]


@pytest.mark.parametrize("evidence", ["missing", "broken", "wrong_session", "no_heartbeat", "stale"])
def test_keepalive_monitor_only_times_running_phase(hub, runner, clock, tmp_path, evidence):
    import json

    runner.cfg = types.SimpleNamespace(jobs_dir=tmp_path, keepalive_enabled=True, keepalive_mode="watchdog",
                                       keepalive_heartbeat_sec=30)
    runner.keepalive_failure = AutolabRunner(runner=runner).keepalive_failure
    eng = hub.engine
    eid = eng.start()[1]["engine_id"]
    job = runner.jobs["job_test_1"]
    job["status"] = "preparing"
    eng.tick()
    clock.advance(600)
    eng.tick()
    assert not runner.stops
    job["status"] = "running"
    clock.advance(30)
    eng.tick()
    path = tmp_path / job["job_id"] / "keepalive_status.json"
    path.parent.mkdir()
    if evidence != "missing":
        data = {"session_name": "other" if evidence == "wrong_session" else job["session_name"],
                "last_heartbeat_at": None if evidence == "no_heartbeat" else clock()}
        path.write_text("{" if evidence == "broken" else json.dumps(data))
    clock.advance(90)
    eng.tick()
    assert not runner.stops
    if evidence == "missing":
        stop_job = runner.stop

        def stop_with_callback(jid):
            eng.on_stage(eng.row(eid), {"stage": "stopped", "detail": {"reason": "signal"}})
            return stop_job(jid)

        runner.stop = stop_with_callback
    clock.advance(31)
    eng.tick()
    assert runner.stops == [job["job_id"]]
    assert eng.row(eid)["end_reason"] == "keepalive_failed"
    assert eng.snapshot()["error"]["code"] == "keepalive_failed"


def test_keepalive_fresh_and_pulse_mode(tmp_path):
    import json

    cfg = types.SimpleNamespace(jobs_dir=tmp_path, keepalive_enabled=True, keepalive_mode="watchdog",
                                keepalive_heartbeat_sec=30, keepalive_pulse_interval_sec=480)
    adapter = AutolabRunner(runner=types.SimpleNamespace(cfg=cfg))
    job = dict(job_id="job", session_name="session", status="running")
    assert not adapter.keepalive_failure(job, 1000)
    (tmp_path / "job").mkdir()
    (tmp_path / "job/keepalive_status.json").write_text(json.dumps(dict(session_name="session", last_heartbeat_at=1110)))
    assert not adapter.keepalive_failure(job, 1121)
    assert adapter.keepalive_failure(job, 1300)
    cfg.keepalive_mode = "pulse"
    assert not adapter.keepalive_failure(job, 1300)
    assert adapter.keepalive_failure(job, 1711)


@pytest.mark.parametrize("stop_result", [
    {"mode": "stop_error"},
    {"mode": "graceful_cancel", "job": {"status": "stopped", "detached_monitor": True}},
])
def test_deps_vm_loss_precedes_slow_release_and_survives_retry(hub, runner, clock, tmp_path, monkeypatch, stop_result):
    """Replay a watchdog heartbeat, then HTTP 404s interspersed with network errors."""
    import json

    runner.cfg = types.SimpleNamespace(jobs_dir=tmp_path, keepalive_enabled=True, keepalive_mode="watchdog",
                                       keepalive_heartbeat_sec=30)
    runner.keepalive_failure = AutolabRunner(runner=runner).keepalive_failure
    eng = hub.engine
    eid = eng.start()[1]["engine_id"]
    jid = "job_test_1"
    eng.on_stage(eng.row(eid), {"stage": "deps"})
    eng.tick()
    directory = tmp_path / jid
    directory.mkdir()
    t = clock()
    (directory / "keepalive_status.json").write_text(json.dumps({
        "state": "reconnecting", "session_name": runner.jobs[jid]["session_name"], "last_heartbeat_at": t + 18,
    }))
    (directory / "keepalive.log").write_text("".join(
        f"{t + delta:.3f} reconnecting ProxyRequestError http={code}\n"
        for delta, code in [(98, 404), (105, 404), (110, None), (118, 404)]
    ))
    clock.advance(120)
    eng.tick()
    assert not runner.stops and eng.open_run()

    published, during_stop = [], []
    monkeypatch.setattr(eng.events, "publish", published.append)

    def slow_stop(job_id):
        during_stop.append((job_id, eng.snapshot()["state"], bool(hub.db.kv_get("pending_stop:" + jid))))
        return stop_result

    with monkeypatch.context() as patch:
        patch.setattr(runner, "stop", slow_stop)
        clock.advance(30)
        eng.tick()
    assert during_stop == [(jid, "off", True)]
    snap = eng.snapshot()
    assert snap["state"] == "off" and snap["can_start"] and not snap["can_stop"]
    assert snap["error"]["code"] == "vm_lost" and "云端会话" in snap["message"]
    assert [p["message"] for p in published if p["type"] == "notice"] == [snap["message"]]
    assert eng.row(eid)["end_reason"] == "vm_lost"
    assert hub.db.kv_get("pending_stop:" + jid)
    clock.advance(61)
    eng.tick()
    assert runner.stops == [jid] and not hub.db.kv_get("pending_stop:" + jid)
    assert eng.snapshot()["error"] == snap["error"]
    clock.advance(1800)
    assert eng.snapshot()["error"] is None


@pytest.mark.parametrize("status,monitored,restart", [
    ("failed", True, False), ("lost", False, False), ("failed", False, True),
])
def test_runner_confirmed_loss_is_readable(hub, runner, status, monitored, restart):
    eng = hub.engine
    eid = eng.start()[1]["engine_id"]
    if not monitored:
        runner.monitored.clear()
    runner.jobs["job_test_1"].update(status=status, summary="远端状态持续 HTTP 404 且服务端已无该会话；内部诊断")
    if restart:
        eng.reconcile_on_startup()
    else:
        eng.tick()
    snap = eng.snapshot()
    assert eng.row(eid)["end_reason"] == "vm_lost"
    assert snap["state"] == "off" and "Colab" in snap["message"] and "内部诊断" not in snap["message"]
    assert runner.stops == ([] if restart or monitored else ["job_test_1"])


@pytest.mark.parametrize("events", [
    [140], [125, 130, 135], [3, 10, 25], [2, 7, 145],
])
def test_stale_or_isolated_reconnects_do_not_establish_loss(tmp_path, events):
    import json

    cfg = types.SimpleNamespace(jobs_dir=tmp_path, keepalive_enabled=True, keepalive_mode="watchdog",
                                keepalive_heartbeat_sec=30)
    adapter = AutolabRunner(runner=types.SimpleNamespace(cfg=cfg))
    job = dict(job_id="job", session_name="session", status="running")
    assert not adapter.keepalive_failure(job, 1000)
    directory = tmp_path / "job"
    directory.mkdir()
    (directory / "keepalive_status.json").write_text(json.dumps({
        "state": "reconnecting", "session_name": "session", "last_heartbeat_at": 1010,
    }))
    (directory / "keepalive.log").write_text("".join(
        f"{1000 + t:.3f} reconnecting ProxyRequestError http=404\n" for t in events
    ) + "1149.000 reconnecting ProxyRequestError http=404")  # partial line
    assert adapter.keepalive_failure(job, 1150) == "keepalive_failed"
