"""Duplex on Colab L4: one CUDA thread for Moshi, no concurrent double-load, no VRAM-pinning
tracebacks (Colab report: start_up() and receive() loaded two 14.3 GB copies -> OOM; CUDA
Graph captured in one to_thread worker and replayed in another -> crash)."""

from __future__ import annotations

import asyncio
import gc
import threading
import time
import weakref
from pathlib import Path

import numpy as np
import pytest

from oral_coach.coordinator import ModelCoordinator
from oral_coach.duplex import (
    MOSHI_SAMPLE_RATE,
    CudaThreadExecutor,
    DuplexAudioRecorder,
    DuplexEngineError,
    MoshiDuplexEngine,
    cuda_executor_for,
)
from oral_coach.gpu_config import GPUInfo, GPUTier, select_config
from oral_coach.paths import resolve_storage_paths
from tests.test_coordinator import MockLLM, MockSTT


def _config():
    return select_config(GPUInfo(name="NVIDIA L4", vram_gb=24.0, tier=GPUTier.L4))


class ThreadRecordingDuplex:
    """Fake engine: slow load, records the thread of every call."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, int]] = []
        self.loads = 0
        self._loaded = False
        self._recorder = DuplexAudioRecorder()
        self._inside = 0
        self.max_parallel = 0
        self._lock = threading.Lock()

    def _enter(self, name: str) -> None:
        with self._lock:
            self._inside += 1
            self.max_parallel = max(self.max_parallel, self._inside)
        self.calls.append((name, threading.get_ident()))

    def _leave(self) -> None:
        with self._lock:
            self._inside -= 1

    @property
    def is_loaded(self) -> bool:
        return self._loaded

    @property
    def recorder(self) -> DuplexAudioRecorder:
        return self._recorder

    def load(self) -> None:
        self._enter("load")
        try:
            if not self._loaded:
                time.sleep(0.2)  # "14 GB" load
                self.loads += 1
                self._loaded = True
        finally:
            self._leave()

    def unload(self) -> None:
        self._enter("unload")
        self._loaded = False
        self._leave()

    def reset_stream(self, scenario_key: str = "free_talk") -> None:
        self._enter("reset")
        self._leave()

    def step_audio(self, frame):
        self._enter("step")
        try:
            assert self._loaded, "step before load"
            return [(MOSHI_SAMPLE_RATE, np.zeros(1920, dtype=np.float32))], " hi"
        finally:
            self._leave()


def _frame() -> tuple[int, np.ndarray]:
    return (MOSHI_SAMPLE_RATE, np.zeros((1, 1920), dtype=np.int16))


def test_handler_start_up_and_receive_concurrently_load_once_on_one_thread(tmp_path: Path) -> None:
    pytest.importorskip("fastrtc")
    from oral_coach.ui import _make_duplex_stream_handler

    engine = ThreadRecordingDuplex()
    llm, stt = MockLLM(), MockSTT()
    llm.load()
    stt.load()
    coord = ModelCoordinator(
        _config(), resolve_storage_paths(root_override=tmp_path, create=True), llm=llm, stt=stt, duplex=engine
    )
    texts: list[str] = []
    started: list[bool] = []
    handler = _make_duplex_stream_handler(coord, on_text=texts.append, on_start=lambda: started.append(True))

    async def scenario() -> None:
        # FastRTC fires start_up() and receive() at the same time when WebRTC connects.
        early = [asyncio.create_task(handler.receive(_frame())) for _ in range(5)]
        boot = asyncio.create_task(handler.start_up())
        await asyncio.gather(boot, *early)
        await asyncio.gather(*(handler.receive(_frame()) for _ in range(3)))

    asyncio.run(scenario())
    assert engine.loads == 1
    assert handler.dropped_frames == 5  # frames before start_up finished are dropped, not loading
    assert [n for n, _ in engine.calls].count("step") == 3
    assert {tid for _, tid in engine.calls} == {cuda_executor_for(engine).thread_ident}
    assert engine.max_parallel == 1
    assert started == [True] and texts == [" hi"] * 3
    # ensure_duplex_ready() ran first: Coach models were unloaded before Moshi loaded
    assert llm.unload_count == 1 and stt.unload_count == 1 and coord.active_mode == "duplex"


def test_handler_reports_startup_failure_and_drops_frames(tmp_path: Path) -> None:
    pytest.importorskip("fastrtc")
    from oral_coach.ui import _make_duplex_stream_handler

    class Broken(ThreadRecordingDuplex):
        def load(self) -> None:
            raise DuplexEngineError("Duplex 引擎出错：OutOfMemoryError: CUDA out of memory", oom=True)

    engine = Broken()
    coord = ModelCoordinator(
        _config(), resolve_storage_paths(root_override=tmp_path, create=True), llm=MockLLM(), stt=MockSTT(), duplex=engine
    )
    errors: list[str] = []
    handler = _make_duplex_stream_handler(coord, on_error=errors.append)

    async def scenario() -> None:
        await handler.start_up()
        await handler.receive(_frame())

    asyncio.run(scenario())
    assert len(errors) == 1 and "CUDA out of memory" in errors[0]
    assert handler.dropped_frames == 1 and not engine.calls


class FakeMoshi(MoshiDuplexEngine):
    """Real engine plumbing (threading, guards) with the torch parts replaced."""

    def __init__(self, tmp_path: Path, *, fail_load: str = "", fail_step: str = "") -> None:
        super().__init__(_config().duplex, resolve_storage_paths(root_override=tmp_path, create=True))
        self.fail_load = fail_load
        self.fail_step = fail_step
        self.threads: list[tuple[str, int]] = []
        self.loads = 0
        self.big_ref: weakref.ref | None = None

    def _load_impl(self) -> None:
        self.threads.append(("load", threading.get_ident()))
        if self.is_loaded:
            return
        big = bytearray(8 * 1024 * 1024)  # stands in for a 14 GB checkpoint on the GPU
        holder = _Holder(big)
        self.big_ref = weakref.ref(holder)
        time.sleep(0.1)
        if self.fail_load:
            raise RuntimeError(self.fail_load)
        self.loads += 1
        self._mimi = object()
        self._lm = holder

    def _step_audio_impl(self, audio_frame):
        self._load_impl()
        self.threads.append(("step", threading.get_ident()))
        if self.fail_step:
            raise RuntimeError(self.fail_step)
        return [], ""

    def _reset_stream_impl(self, scenario_key: str) -> None:
        self.threads.append(("reset", threading.get_ident()))

    def _unload_impl(self) -> None:
        self.threads.append(("unload", threading.get_ident()))
        super()._unload_impl()


class _Holder:
    def __init__(self, payload: bytearray) -> None:
        self.payload = payload


def test_engine_runs_every_cuda_call_on_its_own_single_thread(tmp_path: Path) -> None:
    engine = FakeMoshi(tmp_path)
    assert isinstance(engine.cuda, CudaThreadExecutor) and cuda_executor_for(engine) is engine.cuda
    workers = [threading.Thread(target=engine.load) for _ in range(4)]
    for w in workers:
        w.start()
    for w in workers:
        w.join()
    engine.step_audio(_frame())
    engine.reset_stream("free_talk")
    engine.unload()
    assert engine.loads == 1  # four concurrent loads, one real load
    assert {tid for _, tid in engine.threads} == {engine.cuda.thread_ident}
    assert threading.get_ident() != engine.cuda.thread_ident
    assert not engine.is_loaded


def test_oom_during_load_releases_memory_and_keeps_no_traceback(tmp_path: Path) -> None:
    engine = FakeMoshi(tmp_path, fail_load="CUDA out of memory. Tried to allocate 2.00 GiB")
    with pytest.raises(DuplexEngineError) as info:
        engine.load()
    err = info.value
    assert err.oom and "out of memory" in str(err) and "显存不足" in str(err)
    assert err.__cause__ is None and err.__context__ is None
    gc.collect()
    assert engine.big_ref is not None and engine.big_ref() is None  # the "model" was freed
    assert not engine.is_loaded and "out of memory" in engine.last_error
    # recovers: the next attempt loads normally
    engine.fail_load = ""
    engine.load()
    assert engine.is_loaded and engine.loads == 1


def test_step_failure_drops_the_model_so_the_next_call_reloads(tmp_path: Path) -> None:
    engine = FakeMoshi(tmp_path, fail_step="cudaErrorStreamCaptureInvalidated")
    engine.load()
    with pytest.raises(DuplexEngineError, match="cudaErrorStreamCaptureInvalidated"):
        engine.step_audio(_frame())
    assert not engine.is_loaded
    engine.fail_step = ""
    engine.step_audio(_frame())
    assert engine.is_loaded and engine.loads == 2


def test_coordinator_unload_from_another_thread_runs_on_cuda_thread(tmp_path: Path) -> None:
    engine = FakeMoshi(tmp_path)
    coord = ModelCoordinator(
        _config(), resolve_storage_paths(root_override=tmp_path, create=True), llm=MockLLM(), stt=MockSTT(), duplex=engine
    )
    engine.load()
    coord.ensure_coach_ready()  # called from a request thread
    assert ("unload", engine.cuda.thread_ident) in engine.threads and not engine.is_loaded
