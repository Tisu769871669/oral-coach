"""Avatar frontend backend: event bus, controller, HTTP routes, JS syntax, notebook launcher."""

from __future__ import annotations

import asyncio
import base64
import json
import shutil
import subprocess
import threading
from pathlib import Path

import nbformat
import numpy as np
import pytest

from oral_coach.avatar_app import AvatarController, encode_wav_data_url
from oral_coach.coordinator import ModelCoordinator
from oral_coach.events import EventBus, format_sse
from oral_coach.gpu_config import GPUInfo, GPUTier, select_config
from oral_coach.paths import resolve_storage_paths
from tests.test_coach_pipeline import FakeLLM, FakeSTT, FakeTTS

REPO_ROOT = Path(__file__).resolve().parent.parent
WEB_DIR = REPO_ROOT / "oral_coach" / "web"


def _controller(tmp_path: Path, deltas: list[str] | None = None) -> AvatarController:
    cfg = select_config(GPUInfo(name="NVIDIA L4", vram_gb=24.0, tier=GPUTier.L4))
    paths = resolve_storage_paths(root_override=tmp_path / "root", create=True)
    coordinator = ModelCoordinator(
        cfg,
        paths,
        llm=FakeLLM(deltas or ["[happy] Oh, that sounds really fun! ", "What did you eat?"]),
        stt=FakeSTT(),
        tts=FakeTTS(),
        enable_live_silent_notes=False,
    )
    return AvatarController(coordinator)


# ------------------------------------------------------------------- events


def test_event_bus_thread_publish_reaches_async_subscriber_and_replays() -> None:
    bus = EventBus(history=10)
    bus.publish("early", n=0)

    async def scenario() -> list[str]:
        frames: list[str] = []
        agen = bus.sse_stream(last_event_id=0, keepalive_seconds=0.05)
        frames.append(await agen.__anext__())  # retry hint
        frames.append(await agen.__anext__())  # replayed "early"
        threading.Thread(target=lambda: bus.publish("from_thread", n=1)).start()
        while True:
            frame = await agen.__anext__()
            if frame.startswith("id:"):
                frames.append(frame)
                break
        await agen.aclose()
        return frames

    frames = asyncio.run(scenario())
    assert frames[0].startswith("retry:")
    assert '"type":"early"' in frames[1]
    assert '"type":"from_thread"' in frames[2]
    assert bus.subscriber_count == 0


def test_format_sse_is_single_data_line_utf8() -> None:
    frame = format_sse({"id": 3, "type": "assistant_sentence", "text": "小汐\nhi"})
    assert frame.startswith("id: 3\n") and frame.endswith("\n\n")
    data_lines = [line for line in frame.splitlines() if line.startswith("data: ")]
    assert len(data_lines) == 1
    assert json.loads(data_lines[0][6:])["text"] == "小汐\nhi"


# --------------------------------------------------------------- controller


def test_controller_applies_character_voice_persona_and_announces(tmp_path: Path) -> None:
    ctl = _controller(tmp_path)
    coach = ctl.coordinator.coach
    assert ctl.character.id == "maple"
    assert coach.voice == "af_heart" and coach.emotion_tags
    ctl.select_character("tide")
    assert coach.voice == "af_bella"
    assert "Tide" in (coach.persona_prompt or "")
    last = ctl.bus.recent()[-1]
    assert last["type"] == "character" and last["character"]["id"] == "tide"
    assert last["character"]["vrm"]["is_placeholder"] is True
    assert "persona" not in last["character"]


def test_controller_text_turn_events_and_wav(tmp_path: Path) -> None:
    ctl = _controller(tmp_path)
    res = ctl.text_turn("I eat noodles yesterday.")
    assert res["reply"] == "Oh, that sounds really fun! What did you eat?"
    assert res["audio"].startswith("data:audio/wav;base64,")
    types = [e["type"] for e in ctl.bus.recent()]
    for needed in ("user_text", "reply_start", "emotion", "assistant_sentence", "reply_end"):
        assert needed in types
    assert all(e.get("mode") == "coach" for e in ctl.bus.recent() if e["type"] == "assistant_sentence")


def test_controller_scenario_only_resets_empty_session(tmp_path: Path) -> None:
    ctl = _controller(tmp_path)
    assert ctl.select_scenario("tech_interview")["applied_now"] is True
    assert ctl.coordinator.coach.session.scenario_key == "tech_interview"
    ctl.text_turn("hello there my friend")
    assert ctl.select_scenario("travel_daily")["applied_now"] is False
    assert ctl.coordinator.coach.session.scenario_key == "tech_interview"
    ctl.reset_coach()
    assert ctl.coordinator.coach.session.scenario_key == "travel_daily"


def test_controller_session_reading_blocks_traversal(tmp_path: Path) -> None:
    ctl = _controller(tmp_path)
    sessions = ctl.paths.sessions_dir
    (sessions / "2026-01-01_10-00-00_coach.md").write_text("# ok", encoding="utf-8")
    (tmp_path / "root" / "secret.md").write_text("nope", encoding="utf-8")
    assert ctl.read_session("2026-01-01_10-00-00_coach.md") == "# ok"
    for bad in ("../secret.md", "..%2Fsecret.md", "/etc/passwd", ".hidden.md", "x.txt", ""):
        assert ctl.read_session(bad) is None
    assert ctl.list_sessions()[0]["mode"] == "coach"


def test_controller_duplex_text_and_disabled_mode(tmp_path: Path) -> None:
    ctl = _controller(tmp_path)
    ctl.on_duplex_text(" hello")
    assert ctl.bus.recent()[-1] == {**ctl.bus.recent()[-1], "type": "duplex_text", "text": " hello"}
    ctl.coordinator.config = select_config(GPUInfo(name="Tesla T4", vram_gb=15.0, tier=GPUTier.T4))
    res = ctl.select_mode("duplex")
    assert res["ok"] is False and ctl.mode == "coach"


def test_encode_wav_data_url_roundtrip() -> None:
    url = encode_wav_data_url((24000, np.array([0.0, 0.5, -0.5, 2.0], dtype=np.float32)))
    raw = base64.b64decode(url.split(",", 1)[1])
    assert raw[:4] == b"RIFF" and raw[8:12] == b"WAVE"
    samples = np.frombuffer(raw[44:], dtype="<i2")
    assert samples.tolist() == [0, 16383, -16383, 32767]
    assert encode_wav_data_url(None) is None
    assert encode_wav_data_url((24000, np.zeros(0))) is None


# ------------------------------------------------------------------ routes


def test_http_routes_with_fastapi_testclient(tmp_path: Path) -> None:
    fastapi = pytest.importorskip("fastapi")
    pytest.importorskip("httpx")
    from fastapi.testclient import TestClient

    from oral_coach.avatar_app import attach_avatar_frontend

    ctl = _controller(tmp_path)
    app = fastapi.FastAPI()
    attach_avatar_frontend(app, ctl, with_streams=False, rtc_config_fn=lambda: {"iceServers": []})
    client = TestClient(app)

    assert client.get("/avatar", follow_redirects=False).status_code == 307
    page = client.get("/avatar/")
    assert page.status_code == 200 and "@pixiv/three-vrm" in page.text
    assert client.get("/avatar/static/js/main.js").status_code == 200

    cfg = client.get("/avatar/api/config").json()
    assert [c["id"] for c in cfg["characters"]] == ["maple", "sage", "iris", "tide"]
    assert cfg["duplex"]["enabled"] is True
    assert client.get("/avatar/api/rtc-config").json() == {"iceServers": []}

    vrm = client.get("/avatar/api/vrm/iris")
    assert vrm.status_code == 200 and vrm.content[:4] == b"glTF"
    assert client.get("/avatar/api/vrm/nobody").status_code == 404

    assert client.post("/avatar/api/character", json={"id": "sage"}).json()["id"] == "sage"
    turn = client.post("/avatar/api/coach/text", json={"text": "I go to school by foot."}).json()
    assert "[" not in turn["reply"] and turn["audio"].startswith("data:audio/wav")

    review = client.post("/avatar/api/coach/finish").json()
    assert review["ok"] and review["name"].endswith("_coach.md")
    listed = client.get("/avatar/api/sessions").json()["sessions"]
    assert listed[0]["name"] == review["name"]
    md = client.get(f"/avatar/api/sessions/{review['name']}")
    assert md.status_code == 200 and md.text == review["markdown"]
    assert client.get("/avatar/api/sessions/..%2F..%2Fpyproject.toml").status_code == 404

    dup = client.post("/avatar/api/duplex/finish").json()
    assert dup["ok"] is False  # nothing recorded yet


# ----------------------------------------------------------------- frontend


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
def test_frontend_js_passes_node_syntax_check() -> None:
    js_files = sorted((WEB_DIR / "js").glob("*.js"))
    assert {p.name for p in js_files} >= {"main.js", "avatar.js", "lipsync.js", "rtc.js"}
    for js in js_files:
        proc = subprocess.run(["node", "--check", str(js)], capture_output=True, text=True)
        assert proc.returncode == 0, f"{js.name}: {proc.stderr}"


def test_index_html_importmap_and_relative_urls() -> None:
    html = (WEB_DIR / "index.html").read_text(encoding="utf-8")
    start = html.index('<script type="importmap">') + len('<script type="importmap">')
    importmap = json.loads(html[start : html.index("</script>", start)])
    assert set(importmap["imports"]) >= {"three", "three/addons/", "@pixiv/three-vrm"}
    # Relative asset URLs so the page works under /avatar/ on share links and Colab proxies.
    assert 'src="static/js/main.js"' in html and 'href="static/css/style.css"' in html
    assert 'src="/' not in html and 'href="/' not in html


def test_notebook_cell4_launches_avatar_frontend_with_gradio_switch() -> None:
    nb = nbformat.read(str(REPO_ROOT / "oral_coach.ipynb"), as_version=4)
    code_cells = [c for c in nb.cells if c.cell_type == "code"]
    last = code_cells[-1].source
    from tests.notebook_paths import notebook_code_path

    assert "launch_app" in notebook_code_path(3)
    assert "FRONTEND" in last and '"gradio"' in last
    assert "share=True" in last
