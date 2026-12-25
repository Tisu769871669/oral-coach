"""First Coach turn used to stall ~160 s on Colab (cold 9 GB GGUF read from Drive FUSE):
the LLM is now pre-read + loaded in the background with progress shown on the page."""

from __future__ import annotations

import sys
import threading
import time
import types
from pathlib import Path

import pytest

from oral_coach.coordinator import ModelCoordinator, preread_file
from oral_coach.gpu_config import GPUInfo, GPUTier, select_config
from oral_coach.llm import LlamaCppLLM
from oral_coach.paths import resolve_storage_paths
from tests.test_coordinator import MockSTT


class SlowLLM:
    def __init__(self, path: Path, *, delay: float = 0.15, fail: str = "") -> None:
        self.path = path
        self.delay = delay
        self.fail = fail
        self.is_loaded = False
        self.loads = 0

    def ensure_downloaded(self) -> Path:
        return self.path

    def load(self) -> None:
        time.sleep(self.delay)
        if self.fail:
            raise RuntimeError(self.fail)
        self.loads += 1
        self.is_loaded = True

    def unload(self) -> None:
        self.is_loaded = False


class StubTTS:
    is_loaded = False

    def load(self) -> None:
        self.is_loaded = True

    def unload(self) -> None:
        self.is_loaded = False


def _coord(tmp_path: Path, llm) -> ModelCoordinator:
    cfg = select_config(GPUInfo(name="NVIDIA L4", vram_gb=24.0, tier=GPUTier.L4))
    return ModelCoordinator(
        cfg, resolve_storage_paths(root_override=tmp_path / "root", create=True), llm=llm, stt=MockSTT(), tts=StubTTS()
    )


def _gguf(tmp_path: Path, mb: int = 3) -> Path:
    path = tmp_path / "model.gguf"
    path.write_bytes(b"\0" * (mb * 1024 * 1024))
    return path


def test_preread_file_reports_byte_progress(tmp_path: Path) -> None:
    path = _gguf(tmp_path, 3)
    seen: list[tuple[int, int]] = []
    assert preread_file(path, lambda d, t: seen.append((d, t)), chunk=1024 * 1024) == 3 * 1024 * 1024
    assert [d for d, _ in seen] == [1048576, 2097152, 3145728] and all(t == 3145728 for _, t in seen)


def test_background_warmup_reads_then_loads_once_with_progress(tmp_path: Path) -> None:
    llm = SlowLLM(_gguf(tmp_path))
    coord = _coord(tmp_path, llm)
    events: list[dict] = []
    coord.add_warmup_listener(events.append)
    thread = coord.start_coach_warmup()
    assert coord.start_coach_warmup() is thread  # idempotent while running (cell 3 + cell 4)
    thread.join(5)
    status = coord.warmup_status()
    assert status["state"] == "ready" and status["progress"] == 1.0 and llm.loads == 1
    phases = [e["phase"] for e in events if e["state"] == "loading"]
    assert "reading" in phases and "loading" in phases
    reading = [e for e in events if e["phase"] == "reading" and e["total_bytes"]]
    assert reading and reading[-1]["bytes_read"] == reading[-1]["total_bytes"] and reading[-1]["progress"] == 0.9
    assert coord.start_coach_warmup() is None  # already loaded -> nothing to do


def test_warmup_failure_and_duplex_skip(tmp_path: Path) -> None:
    llm = SlowLLM(_gguf(tmp_path), fail="CUDA out of memory")
    coord = _coord(tmp_path, llm)
    coord.start_coach_warmup().join(5)
    assert coord.warmup_status()["state"] == "error" and "CUDA out of memory" in coord.warmup_status()["message"]

    llm2 = SlowLLM(_gguf(tmp_path))
    coord2 = _coord(tmp_path, llm2)
    coord2.active_mode = "duplex"  # user already in Duplex: don't put the LLM back on the GPU
    coord2.start_coach_warmup().join(5)
    assert coord2.warmup_status()["state"] == "skipped" and not llm2.is_loaded


def test_llamacpp_load_is_thread_safe(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    built: list[int] = []

    class FakeLlama:
        def __init__(self, **kwargs) -> None:
            time.sleep(0.1)
            built.append(threading.get_ident())

    monkeypatch.setitem(sys.modules, "llama_cpp", types.SimpleNamespace(Llama=FakeLlama))
    cfg = select_config(GPUInfo(name="NVIDIA L4", vram_gb=24.0, tier=GPUTier.L4))
    llm = LlamaCppLLM(cfg.llm, resolve_storage_paths(root_override=tmp_path, create=True))
    llm._model_path = _gguf(tmp_path, 1)
    workers = [threading.Thread(target=llm.load) for _ in range(4)]
    for w in workers:
        w.start()
    for w in workers:
        w.join()
    assert len(built) == 1 and llm.is_loaded  # warm-up + first Coach turn: one 9 GB copy


def test_avatar_page_gets_warmup_status_and_events(tmp_path: Path) -> None:
    from oral_coach.avatar_app import AvatarController

    llm = SlowLLM(_gguf(tmp_path), delay=0.05)
    coord = _coord(tmp_path, llm)
    ctl = AvatarController(coord)
    assert ctl.public_config()["warmup"]["state"] == "idle"
    coord.start_coach_warmup().join(5)
    assert ctl.public_config()["warmup"]["state"] == "ready"
    warm = [e["warmup"]["state"] for e in ctl.bus.recent() if e["type"] == "warmup"]
    assert warm[0] == "idle" and "loading" in warm and warm[-1] == "ready"


def test_notebook_cell3_and_launch_start_the_warmup() -> None:
    import inspect

    import nbformat

    from oral_coach import avatar_app

    nb = nbformat.read(str(Path(__file__).resolve().parent.parent / "oral_coach.ipynb"), as_version=4)
    from tests.notebook_paths import notebook_code_path

    cell3 = notebook_code_path(2)
    assert "coordinator.start_coach_warmup()" in cell3
    assert "start_coach_warmup" in inspect.getsource(avatar_app.launch_app)
    main_js = (Path(avatar_app.WEB_DIR) / "js" / "main.js").read_text(encoding="utf-8")
    assert 'case "warmup"' in main_js and "模型加载中" in main_js
