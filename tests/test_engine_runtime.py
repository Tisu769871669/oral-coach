"""EngineRuntime v4.0 API end-to-end with fakes (no GPU, no Gradio share, fake hub)."""

from __future__ import annotations

import base64
import io
import json
import os
import subprocess
import sys
import threading
import time
import wave
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest

pytest.importorskip("fastapi")
from fastapi import FastAPI  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from oral_coach.avatar_app import AvatarController, build_avatar_router  # noqa: E402
from oral_coach.coordinator import ModelCoordinator  # noqa: E402
from oral_coach.engine.auth import EngineGuard, install_outermost_middleware  # noqa: E402
from oral_coach.engine.config import EngineConfig  # noqa: E402
from oral_coach.engine.hub_client import HubClient  # noqa: E402
from oral_coach.engine.lifecycle import Lifecycle  # noqa: E402
from oral_coach.engine.serve import EngineRuntime, compact_assessment, default_outbox_dir  # noqa: E402
from oral_coach.gpu_config import GPUInfo, GPUTier, select_config  # noqa: E402
from oral_coach.media import ffmpeg_available  # noqa: E402
from oral_coach.paths import resolve_storage_paths  # noqa: E402
from oral_coach.ulid import is_ulid  # noqa: E402
from tests.test_coach_pipeline import FakeLLM, FakeSTT, FakeTTS  # noqa: E402
from tests.test_engine_hub_lifecycle import FakeHub  # noqa: E402

FAKE_TOKEN = "test-session-token-" + "r" * 24
FAKE_CLIENT = "test-client-token-" + "t" * 24
REPO = Path(__file__).resolve().parent.parent
needs_ffmpeg = pytest.mark.skipif(not ffmpeg_available(), reason="ffmpeg not installed")

REVIEW_JSON = json.dumps({
    "overall_summary_zh": "整体不错。",
    "corrections": [{"original": "Yesterday I go to the gym", "natural": "Yesterday I went to the gym.",
                     "category": "tense", "explanation_zh": "过去的事用过去式。"}],
    "next_practice_tips": ["多练过去式", "多描述细节", "每天说两分钟"],
})


class ScriptLLM(FakeLLM):
    """Answers the different v4 prompts with canned JSON / text."""

    def complete(self, prompt: str, *, system_prompt=None, max_tokens: int = 1024, temperature: float = 0.2) -> str:
        if prompt.startswith("Translate the following"):
            return "最棒的部分是什么？"
        if "wants to say" in prompt:
            return json.dumps({"options": [{"level": "simple", "en": "I went hiking last week."},
                                           {"level": "natural", "en": "I went on a hike last weekend."}],
                               "keywords": [{"w": "go on a hike", "zh": "去徒步"}]})
        if "English speaking examiner" in prompt:
            return json.dumps({"prompt_zh": ["我昨天去了健身房。"], "grammar": 70, "vocab": 65, "cefr": "B1"})
        if "silent" in prompt.lower():
            return ""
        return REVIEW_JSON


class WordSTT(FakeSTT):
    def transcribe_words(self, audio, *, language="en"):
        from oral_coach.assess.fluency import TimedWord

        words = [TimedWord(w, 0.3 * i, 0.3 * i + 0.25, 0.9) for i, w in enumerate(self.transcript.split())]
        return self.transcript, words


def cfg(**extra: str) -> EngineConfig:
    env = {"ORAL_SESSION_TOKEN": FAKE_TOKEN, "ORAL_CLIENT_TOKEN": FAKE_CLIENT, "ORAL_ENGINE_ID": "eng-9",
           "ORAL_HUB_URL": "https://hub.test"}
    env.update(extra)
    return EngineConfig.from_env(env, secret_reader=None)


def make_controller(tmp_path: Path) -> AvatarController:
    config = select_config(GPUInfo(name="NVIDIA L4", vram_gb=24.0, tier=GPUTier.L4))
    paths = resolve_storage_paths(root_override=tmp_path / "root", create=True)
    coordinator = ModelCoordinator(config, paths, llm=ScriptLLM(["Nice! What did you do there?"]),
                                   stt=WordSTT("Yesterday I go to the gym with my friend."), tts=FakeTTS(),
                                   enable_live_silent_notes=False)
    return AvatarController(coordinator)


def wav_bytes(seconds: float = 0.5) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(16000)
        t = np.arange(int(16000 * seconds)) / 16000
        w.writeframes((np.sin(2 * np.pi * 220 * t) * 8000).astype("<i2").tobytes())
    return buf.getvalue()


def speak(ctrl: AvatarController) -> None:
    """One voice turn through the real Coach pipeline (fake STT/LLM/TTS)."""
    audio = (16000, (np.sin(np.arange(16000) / 5) * 0.2).astype(np.float32))
    list(ctrl.coordinator.coach.stream_reply_for_audio(audio))


@pytest.fixture()
def setup(tmp_path: Path):
    c = cfg()
    hub = FakeHub(FAKE_TOKEN)
    hc = HubClient(hub.url, c.engine_id, c.hub_auth(), sleep=lambda s: None, log=lambda m: None)
    exits: list[int] = []
    rt = EngineRuntime(c, hub=hc, lifecycle=Lifecycle(c), log=lambda m: None, exit_fn=exits.append,
                       outbox_dir=tmp_path / "outbox")
    controller = make_controller(tmp_path)
    rt.coordinator = controller.coordinator
    app = FastAPI()
    app.include_router(build_avatar_router(controller))  # like attach_avatar_frontend()
    rt.on_app_ready(app, controller)
    if not ffmpeg_available():
        rt.sessions.encode = lambda audio: b"fake-m4a"
    install_outermost_middleware(app, EngineGuard, **rt.guard())
    client = TestClient(app, base_url="https://abc.gradio.live")
    yield SimpleNamespace(cfg=c, hub=hub, rt=rt, controller=controller, client=client, exits=exits, tmp=tmp_path, app=app)
    hub.close()


AUTH = {"Authorization": f"Bearer {FAKE_CLIENT}"}


def wait_for(pred, timeout: float = 10.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if pred():
            return True
        time.sleep(0.02)
    return False


def events(s, kind: str) -> list[dict]:
    return [e for e in s.controller.bus.recent() if e["type"] == kind]


# ----------------------------------------------------------------------------- basics


def test_health_status_config_keepalive_shutdown_login_ticket(setup) -> None:
    s = setup
    assert s.client.get("/avatar/api/health").status_code == 401
    h = s.client.get("/avatar/api/health", headers=AUTH).json()
    assert h["ok"] and h["engine_id"] == "eng-9" and h["ready"] is False and "warmup" in h
    assert s.client.get("/engine/health").json() == {"ok": True}
    st = s.client.get("/avatar/api/engine/status", headers=AUTH).json()
    assert st["engine_id"] == "eng-9" and st["stage"] == "gpu" and st["extendable"] is False
    conf = s.client.get("/avatar/api/config", headers=AUTH).json()
    assert conf["engine_id"] == "eng-9" and conf["capabilities"]["help"] and conf["limits"]["extendable"] is False
    s.rt.lifecycle._last_activity -= 700
    k = s.client.post("/avatar/api/engine/keepalive", headers=AUTH).json()
    assert k["ok"] and k["idle_shutdown_in_s"] > 890 and k["extendable"] is False
    t = s.client.post("/avatar/api/engine/login-ticket", headers=AUTH).json()
    assert t["ticket"].startswith("login.") and t["login_url"].startswith("/engine/login?ticket=")
    assert s.client.post("/avatar/api/events/token", headers=AUTH).status_code == 404  # removed
    r = s.client.post("/avatar/api/engine/shutdown", headers=AUTH)
    assert r.status_code == 202 and r.json()["accepted"] is True and s.rt.lifecycle.reason == "user"
    assert events(s, "shutdown")[-1]["reason"] == "user"
    # the session token (engine -> hub) does not open the engine
    assert s.client.get("/avatar/api/engine/status", headers={"Authorization": f"Bearer {FAKE_TOKEN}"}).status_code == 401


# ----------------------------------------------------------------------------- sessions


def test_session_start_turns_wal_ingest_and_finish_review(setup) -> None:
    s = setup
    s.hub.targets = [{"item_id": "it1", "expression": "go to the gym", "prompt_zh": "去健身房"}]
    r = s.client.post("/avatar/api/session/start", json={"mode": "coach", "scenario": "free_talk", "level": "B1",
                                                          "auto_translate": True}, headers=AUTH)
    body = r.json()
    sid = body["session_id"]
    assert r.status_code == 200 and is_ulid(sid) and body["targets"][0]["expression"] == "go to the gym"
    coach = s.controller.coordinator.coach
    assert "go to the gym" in (coach.extra_system or "") and "B1" in coach.extra_system
    assert events(s, "session_started")[-1]["session_id"] == sid
    s.controller.opener()
    speak(s.controller)
    assert wait_for(lambda: ("/api/engine/ingest/turn" in s.hub.paths()))
    pkg = s.rt.sessions.outbox_root / sid
    wal = [json.loads(line) for line in (pkg / "turns.jsonl").read_text(encoding="utf-8").splitlines()]
    kinds = [w["type"] for w in wal]
    assert kinds[:2] == ["ai", "turn"] and "assessment" in kinds
    turn = s.hub.turns[(sid, 0)]
    assert turn["user"]["text"].startswith("Yesterday I go") and turn["ai"]["text"]
    clip_id = turn["user"]["clip_id"]
    assert is_ulid(clip_id) and clip_id in s.hub.blobs and (pkg / "clips" / f"{clip_id}.m4a").is_file()
    assert turn["user"]["assessment"]["fluency"]["word_count"] > 3  # ORAL_ASSESS=0: objective fluency only
    assert wait_for(lambda: events(s, "translation"))
    assert events(s, "translation")[0]["zh"] == "最棒的部分是什么？"
    # clip download through the engine (Bearer fetch)
    got = s.client.get(f"/avatar/api/session/{sid}/clips/{clip_id}", headers=AUTH)
    assert got.status_code == 200 and got.headers["content-type"] == "audio/mp4"

    r = s.client.post("/avatar/api/session/finish", json={"session_id": sid, "shutdown": False}, headers=AUTH)
    assert r.status_code == 202 and r.json()["review_status"] == "generating"
    assert wait_for(lambda: events(s, "review_ready"))
    ready = events(s, "review_ready")[-1]
    assert ready["session_id"] == sid and ready["session_ids"] == [sid] and ready["hub_saved"] is True
    saved = s.hub.sessions[sid]
    assert saved["status"] == "finalized" and set(saved["clips"]) <= set(s.hub.blobs)
    review = saved["review"]
    assert review["schema"] == "oral-coach.review.v1" and review["session_id"] == sid
    assert review["pron_validated"] is False and review["fluency_validated"] is False
    assert review["scores"]["pron"] is None and review["scores"]["grammar"] == 70 and review["scores"]["cefr"] == "B1"
    sent = review["sentences"][0]
    assert sent["natural"] == "Yesterday I went to the gym." and sent["prompt_zh"] == "我昨天去了健身房。"
    assert sent["categories"] == ["tense"] and sent["turn_index"] == 0 and sent["user_audio"] == clip_id
    assert sent["native_audio"] in s.hub.blobs and s.hub.blobs[sent["native_audio"]]["kind"] == "native"
    assert review["targets"] == [{"item_id": "it1", "expression": "go to the gym", "used": True, "turn_index": 0}]
    roles = [t["role"] for t in review["transcript"]]
    assert roles[0] == "ai" and "user" in roles and review["legacy_markdown"]
    assert (pkg / "DONE").exists() and (pkg / "HUB_SAVED").exists()
    assert json.loads((pkg / "session.json").read_text(encoding="utf-8"))["session_id"] == sid
    got = s.client.get(f"/avatar/api/session/{sid}/review", headers=AUTH).json()
    assert got["status"] == "ready" and got["hub_saved"] is True and got["review"]["session_id"] == sid
    # finished session is never reviewed again by an idle shutdown
    n_ingest = s.hub.paths().count("/api/engine/ingest/session")
    s.rt.lifecycle.request_shutdown("idle")
    s.rt.finalize("idle")
    assert s.hub.paths().count("/api/engine/ingest/session") == n_ingest
    assert s.client.post("/avatar/api/session/finish", json={"session_id": sid}, headers=AUTH).status_code == 409


def test_finish_with_shutdown_and_empty_session(setup) -> None:
    s = setup
    sid = s.client.post("/avatar/api/session/start", json={}, headers=AUTH).json()["session_id"]
    r = s.client.post("/avatar/api/session/finish", json={"session_id": sid, "shutdown": True}, headers=AUTH)
    assert r.json()["review_status"] == "empty" and s.rt.lifecycle.reason == "user"


def test_talking_without_session_start_creates_a_ulid_session(setup) -> None:
    s = setup
    speak(s.controller)
    sid = s.rt.sessions.active_session_id()
    assert sid and is_ulid(sid)
    assert wait_for(lambda: (sid, 0) in s.hub.turns)


def test_sigterm_writes_outbox_first_and_exits_fast(setup) -> None:
    s = setup
    s.hub.fail_paths.add("/api/engine/ingest/session")
    sid = s.client.post("/avatar/api/session/start", json={}, headers=AUTH).json()["session_id"]
    speak(s.controller)
    assert wait_for(lambda: (sid, 0) in s.hub.turns)
    s.rt.lifecycle.request_shutdown("signal")
    t0 = time.monotonic()
    res = s.rt.finalize("signal")
    assert time.monotonic() - t0 < 20
    pkg = s.rt.sessions.outbox_root / sid
    data = json.loads((pkg / "session.json").read_text(encoding="utf-8"))
    assert data["status"] == "partial" and data["reason"] == "signal" and (pkg / "DONE").exists()
    assert not (pkg / "HUB_SAVED").exists() and data["turns"][0]["user"]["text"]
    assert res["sessions"] == [{"session_id": sid, "hub_saved": False}]
    stopped = [b for p, b, _h in s.hub.calls if p == "/api/engine/stage" and b["stage"] == "stopped"][-1]
    assert stopped["detail"]["reason"] == "signal"


def test_serve_forever_exits_zero_after_shutdown(setup) -> None:
    s = setup
    th = threading.Thread(target=s.rt.serve_forever, kwargs={"poll": 0.05}, daemon=True)
    th.start()
    time.sleep(0.2)
    s.client.post("/avatar/api/engine/shutdown", headers=AUTH)
    th.join(15)
    assert s.exits == [0]
    assert [b["stage"] for p, b, _h in s.hub.calls if p == "/api/engine/stage"][-1] == "stopped"


# ----------------------------------------------------------------------------- helpers


@needs_ffmpeg
def test_translate_tts_help(setup) -> None:
    s = setup
    r = s.client.post("/avatar/api/translate", json={"text": "What was the best part?"}, headers=AUTH).json()
    assert r == {"ok": True, "zh": "最棒的部分是什么？"}
    assert s.client.post("/avatar/api/translate", json={"text": ""}, headers=AUTH).json()["error"]["code"] == "empty_text"
    t = s.client.post("/avatar/api/tts", json={"text": "What was the best part?", "speed": 0.7}, headers=AUTH).json()
    assert t["audio"].startswith("data:audio/mp4;base64,") and t["duration_s"] > 0
    raw = base64.b64decode(t["audio"].split(",", 1)[1])
    assert raw[4:8] == b"ftyp"
    h = s.client.post("/avatar/api/help", json={"text_zh": "我上周去爬山了"}, headers=AUTH).json()
    assert [o["level"] for o in h["options"]] == ["simple", "natural"] and h["keywords"][0]["w"] == "go on a hike"
    assert all(o["audio"].startswith("data:audio/mp4;base64,") for o in h["options"])
    s.controller.mode = "duplex"
    assert s.client.post("/avatar/api/help", json={"text_zh": "x"}, headers=AUTH).status_code == 409


def test_assess_without_pronunciation_model_returns_fluency_only(setup) -> None:
    s = setup
    r = s.client.post("/avatar/api/assess", files={"audio": ("a.wav", wav_bytes(), "audio/wav")},
                      data={"reference_text": "Yesterday I go to the gym with my friend."}, headers=AUTH)
    body = r.json()
    assert r.status_code == 200 and body["overall"] is None and body["words"] == [] and body["validated"] is False
    assert body["srs"]["passed"] is None and body["wpm"] and body["fluency_metrics"]["word_count"] > 0
    assert not events(s, "assess_result")  # no SSE echo any more
    bad = s.client.post("/avatar/api/assess", json={"audio": "not-base64!"}, headers=AUTH)
    assert bad.status_code == 400 and bad.json()["error"]["code"] == "bad_audio"


def test_assess_with_scorer_and_srs_gate(setup) -> None:
    from oral_coach.assess.service import AssessmentService
    from tests.test_assess_scorer import scorer

    s = setup
    s.controller.coordinator.assessor = AssessmentService(lambda: scorer("h ə l oʊ".split()))
    audio = "data:audio/wav;base64," + base64.b64encode(wav_bytes()).decode()
    body = s.client.post("/avatar/api/assess", json={"audio": audio, "reference_text": "hello"}, headers=AUTH).json()
    assert body["words"][0]["w"] == "hello" and set(body["words"][0]["phonemes"][0]) == {"ipa", "heard", "score"}
    assert body["overall"] is not None and body["validated"] is False and body["srs"]["passed"] is None
    validated = compact_assessment(dict(body["assessment"], validated=True, scores={"total": 85}, mode="read_aloud"))
    assert validated["srs"]["passed"] is True
    assert compact_assessment(dict(body["assessment"], validated=True, scores={"total": 79}, mode="read_aloud"))["srs"]["passed"] is False


def test_default_outbox_dir(tmp_path: Path, monkeypatch) -> None:
    c = cfg()
    monkeypatch.delenv("AUTOLAB_OUT_DIR", raising=False)
    assert default_outbox_dir(c, tmp_path) == tmp_path / "outbox"
    monkeypatch.setenv("AUTOLAB_OUT_DIR", "/content/work/outputs")
    assert default_outbox_dir(c, tmp_path) == Path("/content/work/outputs/oral-coach/outbox")
    assert default_outbox_dir(cfg(ORAL_OUTBOX_DIR="/x/outbox"), tmp_path) == Path("/x/outbox")


# ----------------------------------------------------------------------------- headless entry


def _clean_env(**extra: str) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith(("ORAL_", "AUTOLAB_"))}
    env["PYTHONPATH"] = str(REPO)
    env.update(extra)
    return env


def test_cli_help_and_config_error_exit_code() -> None:
    r = subprocess.run([sys.executable, "-m", "oral_coach.engine", "--help"], capture_output=True, text=True,
                       env=_clean_env(), cwd=REPO, timeout=60)
    assert r.returncode == 0 and "--env-file" in r.stdout
    r = subprocess.run([sys.executable, "-m", "oral_coach.engine", "--no-install"], capture_output=True, text=True,
                       env=_clean_env(), cwd=REPO, timeout=60)
    assert r.returncode == 2 and "ORAL_SHARED_SECRET" in r.stdout


def test_stage_serve_end_to_end_with_fakes(tmp_path: Path, monkeypatch) -> None:
    """stage_serve: weights -> launch (guard) -> register -> ready -> idle shutdown -> stopped -> exit 0."""
    import oral_coach.engine.__main__ as entry
    import oral_coach.engine.bootstrap as bootstrap

    hub = FakeHub(FAKE_TOKEN)
    env_file = tmp_path / "oral_engine.env"
    env_file.write_text(
        f"ORAL_SESSION_TOKEN={FAKE_TOKEN}\nORAL_CLIENT_TOKEN={FAKE_CLIENT}\nORAL_ENGINE_ID=eng-9\n"
        "ORAL_IDLE_TIMEOUT_S=2\nORAL_HEARTBEAT_S=0.2\n",
        encoding="utf-8",
    )
    for k in list(os.environ):
        if k.startswith(("ORAL_", "AUTOLAB_")):
            monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("ORAL_HUB_URL", "https://hub.test")
    monkeypatch.setenv("ORAL_OUTBOX_DIR", str(tmp_path / "outbox"))
    monkeypatch.setenv("ORAL_RCLONE_CONF", str(tmp_path / "no-rclone.conf"))  # never a real Drive
    monkeypatch.setenv("ORAL_ASSESS_HEAD_DIR", str(tmp_path / "heads"))
    controller = make_controller(tmp_path)

    def fake_step1(**kw):
        return controller.coordinator.paths, controller.coordinator.config, None

    def fake_step3(paths, config, hf_token, **kw):
        kw["progress"]("weights", 0.5, "half")
        controller.coordinator.assessor = None
        controller.coordinator.start_coach_warmup()  # FakeLLM loads instantly -> "ready"
        return controller.coordinator

    def fake_step4(coordinator, *, guard, on_app_ready, **kw):
        app = FastAPI()
        on_app_ready(app, controller)
        install_outermost_middleware(app, EngineGuard, **guard)
        return SimpleNamespace(share_url="https://abcdef123.gradio.live", local_url="http://127.0.0.1:7860/", demo=None)

    monkeypatch.setattr(bootstrap, "step1_detect", fake_step1)
    monkeypatch.setattr(bootstrap, "step3_cache", fake_step3)
    monkeypatch.setattr(bootstrap, "step4_launch", fake_step4)
    monkeypatch.setattr(entry, "_hub_for", lambda c: HubClient(hub.url, c.engine_id, c.hub_auth(), log=lambda m: None))
    duplex_dl: list[object] = []
    monkeypatch.setattr(entry, "_download_duplex", duplex_dl.append)  # never download real weights in tests
    exits: list[int] = []
    monkeypatch.setattr(os, "_exit", exits.append)
    try:
        rc = entry.main(["--stage", "serve", "--env-file", str(env_file)])
    finally:
        hub.close()
    assert rc == 0 and exits == [0]
    assert duplex_dl == [controller.coordinator]
    assert not env_file.exists()
    reg = next(b for p, b, _h in hub.calls if p == "/api/engine/register")
    assert reg["engine_url"] == "https://abcdef123.gradio.live" and reg["limits"]["extendable"] is False
    assert reg["engine_id"] == "eng-9" and reg["capabilities"]["coach"] and "versions" in reg
    stages = [b["stage"] for p, b, _h in hub.calls if p == "/api/engine/stage"]
    assert stages[0] == "weights" and "ready" in stages and stages[-2:] == ["stopping", "stopped"]
    assert "warmup" in stages and stages.index("warmup") < stages.index("ready")  # PROTOCOL §4.2 order
    first = next(b for p, b, _h in hub.calls if p == "/api/engine/stage")
    assert "发音评测" in first["message"] and first["detail"]["assess"]["mode"] == "auto"  # why on / off
    assert reg["assessment"]["enabled"] is False and reg["assessment"]["reason"]
    beats = [b for p, b, _h in hub.calls if p == "/api/engine/heartbeat"]
    assert beats and "stage" in beats[0] and "state" not in beats[0]


def test_engine_smoke_script_against_a_real_local_server(setup, monkeypatch, capsys) -> None:
    """tools/engine_smoke.py over real HTTP (uvicorn); only the gradio.live URL check must fail locally."""
    import importlib.util
    import socket

    uvicorn = pytest.importorskip("uvicorn")
    s = setup
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    server = uvicorn.Server(uvicorn.Config(s.app, host="127.0.0.1", port=port, log_level="error"))
    th = threading.Thread(target=server.run, daemon=True)
    th.start()
    assert wait_for(lambda: server.started, 10)
    try:
        spec = importlib.util.spec_from_file_location("engine_smoke", REPO / "tools" / "engine_smoke.py")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        monkeypatch.setenv("ORAL_CLIENT_TOKEN", FAKE_CLIENT)
        rc = mod.main([f"http://127.0.0.1:{port}", "--talk"])
    finally:
        server.should_exit = True
        th.join(10)
    out = capsys.readouterr().out
    report = json.loads(out)
    failed = [r["check"] for r in report["results"] if not r["ok"]]
    assert rc == 1 and failed == ["register regex"], report
    assert FAKE_CLIENT not in out
    status = next(r for r in report["results"] if r["check"] == "status")
    assert f"127.0.0.1:{port}" in status["seen_hosts"]


def test_engine_smoke_assess_checks(setup, monkeypatch, capsys) -> None:
    """engine_smoke --assess (docs/scoring.md): /tts -> /assess idle and during an LLM turn."""
    import importlib.util
    import socket

    from oral_coach.assess.service import AssessmentService
    from tests.test_assess_scorer import scorer

    uvicorn = pytest.importorskip("uvicorn")
    s = setup
    s.controller.coordinator.assessor = AssessmentService(lambda: scorer("h ə l oʊ".split()))
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    server = uvicorn.Server(uvicorn.Config(s.app, host="127.0.0.1", port=port, log_level="error"))
    th = threading.Thread(target=server.run, daemon=True)
    th.start()
    assert wait_for(lambda: server.started, 10)
    try:
        spec = importlib.util.spec_from_file_location("engine_smoke_assess", REPO / "tools" / "engine_smoke.py")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        monkeypatch.setattr(mod, "ASSESS_TEXT", "hello")
        monkeypatch.setenv("ORAL_CLIENT_TOKEN", FAKE_CLIENT)
        mod.main([f"http://127.0.0.1:{port}", "--assess"])
    finally:
        server.should_exit = True
        th.join(10)
    report = json.loads(capsys.readouterr().out)
    by = {r["check"]: r for r in report["results"]}
    assert by["tts for assess"]["ok"] and by["assess (idle)"]["ok"], report
    busy = by["assess (during an LLM turn)"]
    assert busy["ok"] and busy["validated"] is False and busy["llm_turn"]["status"] == 200, busy
    assert "timing_ms" in busy and "slowdown_ms" in busy


def test_config_and_status_show_assessment_decision(setup) -> None:
    from oral_coach.assess.gate import AssessDecision

    s = setup
    conf = s.client.get("/avatar/api/config", headers=AUTH).json()
    assert conf["assessment"]["reason"] == "undecided" and conf["assessment"]["mode"] == "auto"
    s.rt.assess_decision = AssessDecision(False, "auto", "not_full_test", phoneme_model="m", head_version="v1")
    conf = s.client.get("/avatar/api/config", headers=AUTH).json()
    a = conf["assessment"]
    assert a["enabled"] is False and a["reason"] == "not_full_test" and "部分 test" in a["message"]
    assert a["validated"] is False and a["loaded"] is False
    st = s.client.get("/avatar/api/engine/status", headers=AUTH).json()
    assert st["assess_decision"]["reason"] == "not_full_test"
    # decided "on" but the model did not load (e.g. download failed): reported as off
    s.rt.assess_decision = AssessDecision(True, "auto", "validated_head", phoneme_model="m", head_version="v1")
    a = s.client.get("/avatar/api/config", headers=AUTH).json()["assessment"]
    assert a["enabled"] is False and a["validated"] is False and a["loaded"] is False


@pytest.mark.parametrize("mode, gpu_gb, head, expect", [
    ("0", 22.5, True, (False, "forced_off")),
    ("", 22.5, True, (True, "validated_head")),  # default = auto
    ("auto", 22.5, False, (False, "no_heads")),
    ("auto", 15.0, True, (False, "vram")),
    ("1", 0.0, False, (True, "forced_on")),
])
def test_stage_bootstrap_decides_assess_before_installing(tmp_path: Path, monkeypatch, mode, gpu_gb, head, expect) -> None:
    import oral_coach.engine.__main__ as entry
    import oral_coach.engine.bootstrap as bootstrap
    from oral_coach.assess.gate import DECISION_ENV
    from tests.test_assess_gate import make_head

    hub = FakeHub(FAKE_TOKEN)
    env_file = tmp_path / "oral_engine.env"
    env_file.write_text(f"ORAL_SESSION_TOKEN={FAKE_TOKEN}\nORAL_CLIENT_TOKEN={FAKE_CLIENT}\nORAL_ENGINE_ID=eng-b\n"
                        + (f"ORAL_ASSESS={mode}\n" if mode else ""), encoding="utf-8")
    for k in list(os.environ):
        if k.startswith(("ORAL_", "AUTOLAB_")):
            monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("ORAL_HUB_URL", "https://hub.test")
    monkeypatch.setenv("ORAL_RCLONE_CONF", str(tmp_path / "no-rclone.conf"))
    monkeypatch.setenv("ORAL_ASSESS_HEAD_DIR", str(tmp_path / "heads"))
    if head:
        make_head(tmp_path / "heads", "20261201-000000-mlp-lv60")
    tier = SimpleNamespace(value="CPU" if not gpu_gb else "L4")
    config = SimpleNamespace(gpu=SimpleNamespace(vram_gb=gpu_gb, tier=tier), duplex=SimpleNamespace(enabled=False))
    installs: list[bool] = []
    monkeypatch.setattr(bootstrap, "step1_detect", lambda **kw: (SimpleNamespace(models_dir=tmp_path / "m"), config, None))
    monkeypatch.setattr(bootstrap, "step2_install", lambda cfg, *, assess, log: installs.append(assess))
    monkeypatch.setattr(entry, "_hub_for", lambda c: HubClient(hub.url, c.engine_id, c.hub_auth(), log=lambda m: None))
    import oral_coach.engine.depcheck as depcheck

    monkeypatch.setattr(depcheck, "self_check", lambda config, *, assess: {"coach": {}})
    try:
        rc = entry.main(["--stage", "bootstrap", "--env-file", str(env_file)])
    finally:
        hub.close()
    assert rc == 0 and installs == [expect[0]]
    deps = next(b for p, b, _h in hub.calls if p == "/api/engine/stage" and b["stage"] == "deps")
    assert deps["detail"]["assess"]["enabled"] is expect[0] and deps["detail"]["assess"]["reason"] == expect[1]
    assert "发音评测" in deps["message"]
    assert json.loads(os.environ[DECISION_ENV])["reason"] == expect[1]  # handed to the serve stage


def _bootstrap_with_selfcheck(tmp_path: Path, monkeypatch, failures: dict) -> tuple[int, Any, list]:
    import oral_coach.engine.__main__ as entry
    import oral_coach.engine.bootstrap as bootstrap
    import oral_coach.engine.depcheck as depcheck
    from tests.test_assess_gate import make_head

    hub = FakeHub(FAKE_TOKEN)
    env_file = tmp_path / "oral_engine.env"
    env_file.write_text(f"ORAL_SESSION_TOKEN={FAKE_TOKEN}\nORAL_CLIENT_TOKEN={FAKE_CLIENT}\nORAL_ENGINE_ID=eng-c\n",
                        encoding="utf-8")
    for k in list(os.environ):
        if k.startswith(("ORAL_", "AUTOLAB_")):
            monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("ORAL_HUB_URL", "https://hub.test")
    monkeypatch.setenv("ORAL_RCLONE_CONF", str(tmp_path / "no-rclone.conf"))
    monkeypatch.setenv("ORAL_ASSESS_HEAD_DIR", str(tmp_path / "heads"))
    make_head(tmp_path / "heads", "20261201-000000-mlp-lv60")
    config = SimpleNamespace(gpu=SimpleNamespace(vram_gb=22.5, tier=SimpleNamespace(value="L4")),
                             duplex=SimpleNamespace(enabled=True, backend="moshi"))
    monkeypatch.setattr(bootstrap, "step1_detect", lambda **kw: (SimpleNamespace(models_dir=tmp_path / "m"), config, None))
    monkeypatch.setattr(bootstrap, "step2_install", lambda cfg, *, assess, log: None)
    monkeypatch.setattr(depcheck, "self_check", lambda cfg, *, assess: failures)
    monkeypatch.setattr(entry, "_hub_for", lambda c: HubClient(hub.url, c.engine_id, c.hub_auth(), log=lambda m: None))
    try:
        rc = entry.main(["--stage", "bootstrap", "--env-file", str(env_file)])
    finally:
        hub.close()
    return rc, hub, [b for p, b, _h in hub.calls if p == "/api/engine/stage"]


def test_self_check_assess_failure_turns_assessment_off(tmp_path: Path, monkeypatch) -> None:
    from oral_coach.assess.gate import DECISION_ENV

    bad = {"transformers:Wav2Vec2ForCTC": "ModuleNotFoundError: Could not import module 'Wav2Vec2ForCTC' <- "
                                          "RuntimeError: operator torchvision::nms does not exist"}
    rc, _hub, stages = _bootstrap_with_selfcheck(tmp_path, monkeypatch, {"coach": {}, "duplex": {}, "assess": bad})
    assert rc == 0
    done = [b for b in stages if b["stage"] == "deps" and b.get("progress") == 1.0][-1]
    assert "自检失败（发音评测：Wav2Vec2ForCTC）" in done["message"] and "评测模型加载失败" in done["message"]
    assert done["detail"]["assess"]["enabled"] is False and done["detail"]["assess"]["reason"] == "load_failed"
    assert done["detail"]["selfcheck"]["assess"] == bad
    assert json.loads(os.environ[DECISION_ENV])["reason"] == "load_failed"  # serve stage will not load it


def test_self_check_duplex_failure_is_reported_coach_failure_stops(tmp_path: Path, monkeypatch) -> None:
    rc, _hub, stages = _bootstrap_with_selfcheck(tmp_path, monkeypatch, {"coach": {}, "duplex": {"moshi.models": "ImportError: x"}})
    done = [b for b in stages if b["stage"] == "deps" and b.get("progress") == 1.0][-1]
    assert rc == 0 and "全双工：moshi.models" in done["message"] and done["detail"]["assess"]["enabled"] is True


def test_self_check_coach_failure_is_a_stage_error(tmp_path: Path, monkeypatch) -> None:
    rc, _hub, stages = _bootstrap_with_selfcheck(tmp_path, monkeypatch, {"coach": {"llama_cpp": "missing"}})
    err = stages[-1]
    assert rc == 1 and err["stage"] == "error" and "llama_cpp" in err["message"]
    assert err["detail"]["code"] == "deps_selfcheck"


def test_assessment_info_reports_real_load_result(setup) -> None:
    from oral_coach.assess.gate import AssessDecision
    from oral_coach.assess.service import AssessmentService

    s = setup
    s.rt.assess_decision = AssessDecision(True, "auto", "validated_head", phoneme_model="m", head_version="v1")

    def broken():
        raise ModuleNotFoundError("Could not import module 'Wav2Vec2ForCTC'")

    svc = AssessmentService(broken)
    s.controller.coordinator.assessor = svc
    assert svc.load_now().startswith("ModuleNotFoundError")
    a = s.client.get("/avatar/api/config", headers=AUTH).json()["assessment"]
    assert a == {**a, "enabled": False, "validated": False, "loaded": False, "reason": "load_failed", "model_state": "error"}
    assert "Wav2Vec2ForCTC" in a["error"]
    from tests.test_assess_scorer import scorer

    ok = AssessmentService(lambda: scorer("h ə l oʊ".split()))
    s.controller.coordinator.assessor = ok
    assert ok.load_now() == ""
    a = s.client.get("/avatar/api/config", headers=AUTH).json()["assessment"]
    assert a["enabled"] is True and a["loaded"] is True and a["validated"] is True and a["model_state"] == "ready"


@pytest.mark.parametrize("initial, expect_first", [("ready", 1.0), ("loading", 0.3)])
def test_watch_warmup_always_reports_warmup_before_ready(initial: str, expect_first: float) -> None:
    from oral_coach.engine.serve import watch_warmup

    stages: list[tuple[str, float | None]] = []
    rt = SimpleNamespace(stage=lambda st, progress=None, message="", detail=None: stages.append((st, progress)))

    class Coord:
        def __init__(self) -> None:
            self.status = {"state": initial, "progress": 0.3, "message": "x"}
            self.listeners: list = []

        def warmup_status(self):
            return dict(self.status)

        def add_warmup_listener(self, fn):
            self.listeners.append(fn)
            fn(self.warmup_status())

        def set(self, **kw):
            self.status.update(kw)
            for fn in self.listeners:
                fn(self.warmup_status())

    c = Coord()
    watch_warmup(rt, c)
    assert stages[0] == ("warmup", expect_first)
    if initial == "loading":
        c.set(progress=0.6)
        c.set(state="ready", progress=1.0)
        assert ("warmup", 0.6) in stages
    assert stages[-1] == ("ready", 1.0) and [s for s, _ in stages].count("ready") == 1


def test_weights_progress_includes_assessment_without_regression(monkeypatch, tmp_path):
    from types import SimpleNamespace
    from unittest.mock import MagicMock
    from oral_coach.engine import bootstrap
    from oral_coach.assess.gate import AssessDecision

    monkeypatch.setattr("oral_coach.coordinator.ModelCoordinator", MagicMock())
    monkeypatch.setattr("oral_coach.assess.pronunciation.PhonemeCTCModel.ensure_downloaded", lambda _: tmp_path)
    assessor = MagicMock()
    assessor.load_now.return_value = ""
    monkeypatch.setattr(bootstrap, "build_assessor", lambda *a, **kw: assessor)
    progress = []
    bootstrap.step3_cache(SimpleNamespace(models_dir=tmp_path, hf_cache_dir=tmp_path), None, None,
                          download_live2d=False, check_sprite2d=False,
                          assess_decision=AssessDecision(True, "auto", "validated_head", phoneme_model="fake"),
                          progress=lambda stage, frac, msg: progress.append(frac))
    assessor.load_now.assert_called_once()
    assert progress == sorted(set(progress)) and progress[-1] == 1


def test_signal_checkpoints_finisher_before_first_stage_and_requests_outbox_scan(setup, monkeypatch):
    s = setup
    sid = s.client.post("/avatar/api/session/start", json={}, headers=AUTH).json()["session_id"]
    speak(s.controller)
    assert wait_for(lambda: (sid, 0) in s.hub.turns)
    sessions = s.rt.sessions
    rec = sessions.current
    rec.status = "finalizing"
    sessions.current = None
    stage = s.rt.stage

    def check(name, **kwargs):
        assert (rec.directory / "DONE").exists()
        assert json.loads((rec.directory / "session.json").read_text())["status"] == "partial"
        stage(name, **kwargs)

    monkeypatch.setattr(s.rt, "stage", check)
    s.rt.lifecycle.request_shutdown("signal")
    result = s.rt.finalize("signal")
    assert result["sessions"] == [{"session_id": sid, "hub_saved": False}]
