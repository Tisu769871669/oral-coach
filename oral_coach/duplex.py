"""Full-duplex speech engine (Kyutai Moshi + optional NVIDIA PersonaPlex-7B) with recording."""

from __future__ import annotations

import gc
import os
import threading
import time
from collections import deque
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, Callable, Protocol, TypeVar

import numpy as np

from oral_coach.gpu_config import DuplexSpec, RuntimeConfig
from oral_coach.paths import StoragePaths
from oral_coach.prompts import DEFAULT_SCENARIO_KEY, SCENARIOS, build_personaplex_text_prompt
from oral_coach.session import PracticeSession
from oral_coach.stt import STTBackend, normalize_audio_for_whisper

MOSHI_SAMPLE_RATE = 24000
MOSHI_FRAME_SIZE = 1920  # 80 ms at 24 kHz (12.5 Hz Mimi codec frame rate)
MAX_RECORDING_SECONDS = 30 * 60
FRAME_BUDGET_MS = 1000.0 * MOSHI_FRAME_SIZE / MOSHI_SAMPLE_RATE  # 80 ms per Mimi frame


_T = TypeVar("_T")


class DuplexEngineError(RuntimeError):
    """A Duplex load / step failed. Carries only the message: the original exception (and
    its traceback frames, which can pin 20+ GiB of CUDA tensors) is dropped on purpose."""

    def __init__(self, message: str, *, oom: bool = False) -> None:
        super().__init__(message)
        self.oom = oom


class CudaThreadExecutor:
    """One dedicated worker thread for every Moshi CUDA operation.

    moshi captures CUDA Graphs on the first ``mimi.encode`` / ``lm_gen.step`` and replays
    them afterwards; capture and replay must happen on the same thread (a graph captured
    in one ``asyncio.to_thread`` worker and replayed in another fails with
    ``cudaErrorStreamCaptureInvalidated`` and poisons the CUDA RNG state of the kernel).
    Running load / step / reset / unload all here also serialises them, so two callers can
    never load two copies of the model at once.
    """

    def __init__(self, name: str = "moshi-cuda") -> None:
        self.name = name
        self._pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix=name)
        self._ident: int = self._pool.submit(threading.get_ident).result()

    @property
    def executor(self) -> ThreadPoolExecutor:
        """For ``loop.run_in_executor(cuda.executor, fn, *args)`` in async handlers."""
        return self._pool

    @property
    def thread_ident(self) -> int:
        return self._ident

    def in_worker(self) -> bool:
        return threading.get_ident() == self._ident

    def submit(self, fn: Callable[..., _T], *args: Any, **kwargs: Any) -> "Future[_T]":
        return self._pool.submit(fn, *args, **kwargs)

    def call(self, fn: Callable[..., _T], *args: Any, **kwargs: Any) -> _T:
        """Run ``fn`` on the worker thread and wait (inline when already on it)."""
        if self.in_worker():
            return fn(*args, **kwargs)
        return self._pool.submit(fn, *args, **kwargs).result()


_SHARED_CUDA_EXECUTOR: CudaThreadExecutor | None = None
_SHARED_LOCK = threading.Lock()


def cuda_executor_for(backend: object) -> CudaThreadExecutor:
    """The engine's own CUDA thread, or one process-wide thread for engines without one
    (fakes in tests / the dev server) so handlers always serialise Duplex calls."""
    own = getattr(backend, "cuda", None)
    if isinstance(own, CudaThreadExecutor):
        return own
    global _SHARED_CUDA_EXECUTOR
    with _SHARED_LOCK:
        if _SHARED_CUDA_EXECUTOR is None:
            _SHARED_CUDA_EXECUTOR = CudaThreadExecutor("duplex-serial")
        return _SHARED_CUDA_EXECUTOR


def free_cuda_memory() -> None:
    gc.collect()
    try:
        import torch  # type: ignore[import-not-found]

        if torch.cuda.is_available():
            torch.cuda.empty_cache()
    except Exception:
        pass


class FrameTimingStats:
    """Sliding-window per-frame compute time for the Duplex engine (real-time check).

    Moshi must finish each 80 ms frame (Mimi encode + LMGen step + Mimi decode) in
    < 80 ms, otherwise its audio falls further and further behind the user.
    The first ``warmup_frames`` (CUDA graph capture / compilation) are ignored.
    """

    def __init__(self, window: int = 125, *, budget_ms: float = FRAME_BUDGET_MS, warmup_frames: int = 12) -> None:
        self.budget_ms = budget_ms
        self.warmup_frames = warmup_frames
        self._window: deque[float] = deque(maxlen=window)
        self.total_frames = 0

    def reset(self) -> None:
        self._window.clear()
        self.total_frames = 0

    def record(self, elapsed_ms: float) -> None:
        self.total_frames += 1
        if self.total_frames <= self.warmup_frames:
            return
        self._window.append(float(elapsed_ms))

    @property
    def mean_ms(self) -> float:
        return sum(self._window) / len(self._window) if self._window else 0.0

    @property
    def over_budget_ratio(self) -> float:
        if not self._window:
            return 0.0
        return sum(1 for v in self._window if v > self.budget_ms) / len(self._window)

    @property
    def status(self) -> str:
        """``warming`` | ``ok`` | ``lagging``."""
        if len(self._window) < 10:
            return "warming"
        if self.mean_ms > self.budget_ms or self.over_budget_ratio > 0.2:
            return "lagging"
        return "ok"

    def snapshot(self) -> dict[str, float | int | str]:
        mean = self.mean_ms
        labels = {"warming": "测量中…", "ok": "正常（跟得上实时）", "lagging": "跟不上（慢于实时）"}
        return {
            "status": self.status,
            "label": labels[self.status],
            "mean_ms": round(mean, 1),
            "budget_ms": round(self.budget_ms, 1),
            "over_budget_ratio": round(self.over_budget_ratio, 3),
            "rtf": round(mean / self.budget_ms, 2) if mean else 0.0,
            "frames": self.total_frames,
            "window": len(self._window),
        }

    def summary_zh(self) -> str:
        snap = self.snapshot()
        if snap["status"] == "warming":
            return f"实时性：测量中（已处理 {snap['frames']} 帧）"
        return (
            f"实时性：{snap['label']} ｜ 平均 {snap['mean_ms']} ms/帧（预算 {snap['budget_ms']} ms）"
            f" ｜ 超时帧 {float(snap['over_budget_ratio']) * 100:.0f}% ｜ RTF {snap['rtf']}x"
        )


def is_q8_checkpoint(repo_id: str | None) -> bool:
    return bool(repo_id) and "-q8" in str(repo_id).lower()


def fix_qlinear_scales(module: object) -> int:
    """Cast every bitsandbytes ``QLinear.weight_scb`` back to float32; return how many.

    moshi 0.2.13 can leave the int8 scale vectors in bfloat16 after loading the Q8
    checkpoint, and ``QLinear.forward`` then raises
    ``Expected weight_scb to have type float, but got bfloat16``.
    """
    fixed = 0
    modules = getattr(module, "modules", None)
    if not callable(modules):
        return 0
    for sub in modules():
        scb = getattr(sub, "weight_scb", None)
        data = getattr(scb, "data", None)
        dtype = getattr(data, "dtype", None)
        if data is None or dtype is None:
            continue
        if str(dtype) not in ("torch.float32", "float32"):
            scb.data = data.float()
            fixed += 1
    return fixed


@dataclass
class TimedTextToken:
    """Assistant text piece emitted by Moshi at a relative offset in seconds."""

    offset_seconds: float
    text: str


@dataclass
class DuplexAudioRecorder:
    """Buffers bidirectional 24kHz audio and assistant text tokens for post-session review."""

    sample_rate: int = MOSHI_SAMPLE_RATE
    max_seconds: int = MAX_RECORDING_SECONDS
    started_at: datetime = field(default_factory=datetime.now)
    _monotonic_start: float = field(default_factory=time.monotonic)
    _user_chunks: list[np.ndarray] = field(default_factory=list)
    _assistant_chunks: list[np.ndarray] = field(default_factory=list)
    _user_samples: int = 0
    _assistant_samples: int = 0
    text_tokens: list[TimedTextToken] = field(default_factory=list)

    def reset(self) -> None:
        self.started_at = datetime.now()
        self._monotonic_start = time.monotonic()
        self._user_chunks.clear()
        self._assistant_chunks.clear()
        self._user_samples = 0
        self._assistant_samples = 0
        self.text_tokens.clear()

    def append_user(self, pcm_24k: np.ndarray) -> None:
        max_samples = self.sample_rate * self.max_seconds
        if self._user_samples >= max_samples:
            return
        chunk = np.asarray(pcm_24k, dtype=np.float32).reshape(-1)
        remaining = max_samples - self._user_samples
        if chunk.size > remaining:
            chunk = chunk[:remaining]
        self._user_chunks.append(chunk)
        self._user_samples += chunk.size

    def append_assistant(self, pcm_24k: np.ndarray) -> None:
        max_samples = self.sample_rate * self.max_seconds
        if self._assistant_samples >= max_samples:
            return
        chunk = np.asarray(pcm_24k, dtype=np.float32).reshape(-1)
        remaining = max_samples - self._assistant_samples
        if chunk.size > remaining:
            chunk = chunk[:remaining]
        self._assistant_chunks.append(chunk)
        self._assistant_samples += chunk.size

    def append_assistant_text(self, piece: str) -> None:
        if not piece:
            return
        offset = max(0.0, time.monotonic() - self._monotonic_start)
        self.text_tokens.append(TimedTextToken(offset_seconds=offset, text=piece))

    def user_audio(self) -> tuple[int, np.ndarray]:
        if not self._user_chunks:
            return self.sample_rate, np.zeros(0, dtype=np.float32)
        return self.sample_rate, np.concatenate(self._user_chunks)

    def assistant_audio(self) -> tuple[int, np.ndarray]:
        if not self._assistant_chunks:
            return self.sample_rate, np.zeros(0, dtype=np.float32)
        return self.sample_rate, np.concatenate(self._assistant_chunks)

    def assistant_live_text(self) -> str:
        raw = "".join(tok.text for tok in self.text_tokens)
        return " ".join(raw.replace("▁", " ").split())

    def has_audio(self) -> bool:
        return self._user_samples > 0 or self._assistant_samples > 0


class DuplexBackend(Protocol):
    """Minimal protocol for real and mock full-duplex speech backends."""

    @property
    def is_loaded(self) -> bool: ...

    @property
    def recorder(self) -> DuplexAudioRecorder: ...

    def load(self) -> None: ...

    def unload(self) -> None: ...

    def reset_stream(self, scenario_key: str = DEFAULT_SCENARIO_KEY) -> None: ...

    def step_audio(
        self,
        audio_frame: tuple[int, np.ndarray],
    ) -> tuple[list[tuple[int, np.ndarray]], str]: ...


class MoshiDuplexEngine:
    """Lazy-loaded Kyutai Moshi (or optional NVIDIA PersonaPlex-7B) full-duplex engine.

    Accepts arbitrary browser audio chunks, resamples to 24 kHz mono, buffers into exact
    1920-sample (80 ms) Mimi frames, steps `LMGen` frame-by-frame, and records both audio
    tracks so the user can generate a Whisper+LLM review report after finishing.
    """

    def __init__(
        self,
        spec: DuplexSpec,
        paths: StoragePaths,
        *,
        hf_token: str | None = None,
    ) -> None:
        self.spec = spec
        self.paths = paths
        self._hf_token = hf_token

        self._mimi = None
        self._lm = None
        self._lm_gen = None
        self._text_tokenizer = None
        self._device = "cuda"
        self._streaming_active = False
        self._stream_contexts: list[object] = []
        self._set_no_cuda_graph = False
        self.timing = FrameTimingStats()
        self._in_buffer = np.zeros(0, dtype=np.float32)
        self._recorder = DuplexAudioRecorder()
        self._scenario_key = DEFAULT_SCENARIO_KEY
        # Every Moshi CUDA call (load, step, reset, unload) runs on this one thread.
        self.cuda = CudaThreadExecutor("moshi-cuda")
        self.last_error: str = ""

    @property
    def is_loaded(self) -> bool:
        return self._mimi is not None and self._lm is not None

    def _guarded(self, fn: Callable[..., _T], *args: Any) -> _T:
        """Run ``fn`` on the CUDA thread; on failure free VRAM and raise a light error.

        The original exception is converted to a message *inside* the except block and
        the raise happens outside it, so neither the new exception nor any asyncio Task
        keeps the failed frames (and the multi-GiB tensors they reference) alive.
        """

        def run() -> tuple[bool, Any]:
            try:
                return True, fn(*args)
            except Exception as exc:  # noqa: BLE001
                message = f"{type(exc).__name__}: {exc}"
            # ``exc`` and its traceback are gone here: drop the half-built model and the
            # CUDA graphs (a failed capture leaves them unusable), then release VRAM.
            self._drop_model()
            free_cuda_memory()
            return False, message

        ok, value = self.cuda.call(run)
        if ok:
            return value
        oom = "out of memory" in value.lower()
        self.last_error = value
        hint = "（显存不足：请先在 Coach 模式结束对话或重启运行时后再试）" if oom else ""
        raise DuplexEngineError(f"Duplex 引擎出错：{value}{hint}", oom=oom)

    @property
    def recorder(self) -> DuplexAudioRecorder:
        return self._recorder

    def ensure_downloaded(self) -> None:
        """Download Moshi or PersonaPlex checkpoint files into persistent HF cache."""
        if not self.spec.enabled or not self.spec.repo_id:
            raise RuntimeError(self.spec.disabled_reason or "Duplex 模式当前不可用。")

        from oral_coach.hf_download import safe_snapshot_download

        self.paths.ensure_dirs()
        # max_workers=1 + symlink pre-probe + retries: avoids the Drive FUSE EIO race.
        safe_snapshot_download(
            repo_id=self.spec.repo_id,
            cache_dir=str(self.paths.hf_cache_dir / "hub"),
            token=self._hf_token,
        )

    def load(self) -> None:
        if not self.spec.enabled or not self.spec.repo_id:
            raise RuntimeError(self.spec.disabled_reason or "Duplex 模式当前不可用。")
        self._guarded(self._load_impl)

    def _load_impl(self) -> None:
        if self.is_loaded:  # checked on the CUDA thread: concurrent callers load only once
            return

        import os

        import torch  # type: ignore[import-not-found]
        from moshi.models import LMGen, loaders  # type: ignore[import-not-found]

        self.paths.ensure_dirs()
        if self._hf_token and not os.environ.get("HF_TOKEN"):
            os.environ["HF_TOKEN"] = self._hf_token
        device = "cuda" if torch.cuda.is_available() else "cpu"
        self._device = device

        quantized = self._configure_cuda_graph_env()

        checkpoint = loaders.CheckpointInfo.from_hf_repo(self.spec.repo_id)
        mimi = checkpoint.get_mimi(device=device)
        mimi.set_num_codebooks(8)

        # Support PersonaPlex CPU offload on L4 when requested, else standard CUDA load.
        lm_kwargs: dict[str, object] = {"device": device}
        if self.spec.cpu_offload and self.spec.backend == "personaplex":
            lm_kwargs["cpu_offload"] = True

        try:
            lm = checkpoint.get_moshi(**lm_kwargs)
        except TypeError:
            lm_kwargs.pop("cpu_offload", None)
            lm = checkpoint.get_moshi(**lm_kwargs)
        if quantized:
            fix_qlinear_scales(lm)

        self._mimi = mimi
        self._lm = lm
        self._text_tokenizer = checkpoint.get_text_tokenizer()
        self._lm_gen = LMGen(lm, temp=0.8, temp_text=0.7)
        self._enter_streaming()

    def _configure_cuda_graph_env(self) -> bool:
        """Q8: force ``NO_CUDA_GRAPH=1``; bf16: keep moshi's CUDA Graphs. Returns is-Q8."""
        quantized = is_q8_checkpoint(self.spec.repo_id)
        if quantized and not os.environ.get("NO_CUDA_GRAPH"):
            # bitsandbytes int8 (cublasLt) kernels invalidate CUDA Graph capture
            # (cudaErrorStreamCaptureInvalidated), so the Q8 fallback runs without graphs.
            os.environ["NO_CUDA_GRAPH"] = "1"
            self._set_no_cuda_graph = True
        elif not quantized and self._set_no_cuda_graph:
            os.environ.pop("NO_CUDA_GRAPH", None)  # we set it earlier; bf16 wants graphs
            self._set_no_cuda_graph = False
        return quantized

    def _enter_streaming(self) -> None:
        """Enter streaming mode once; if already streaming, just reset the state.

        moshi's ``streaming_forever()`` can only be entered once per module (a second call
        asserts ``is already streaming!``), so we keep the ``streaming()`` ExitStacks to be
        able to leave cleanly, and use ``reset_streaming()`` for a fresh conversation.
        """
        if self._mimi is None or self._lm_gen is None:
            return
        if self._streaming_active:
            self._reset_streaming_state()
        else:
            self._stream_contexts = [
                self._mimi.streaming(1),  # type: ignore[attr-defined]
                self._lm_gen.streaming(1),  # type: ignore[attr-defined]
            ]
            self._streaming_active = True

        # Apply PersonaPlex text/voice prompt conditioning if supported by NVIDIA's moshi fork.
        if self.spec.backend == "personaplex":
            self._apply_personaplex_prompts()

    def _reset_streaming_state(self) -> None:
        for obj in (self._mimi, self._lm_gen):
            reset_fn = getattr(obj, "reset_streaming", None)
            if callable(reset_fn):
                reset_fn()

    def _apply_personaplex_prompts(self) -> None:
        if self._lm_gen is None or self._text_tokenizer is None:
            return
        text_prompt = build_personaplex_text_prompt(self._scenario_key)
        step_prompts = getattr(self._lm_gen, "step_system_prompts", None)
        if callable(step_prompts):
            try:
                if hasattr(self._lm_gen, "text_prompt_tokens"):
                    self._lm_gen.text_prompt_tokens = self._text_tokenizer.encode(text_prompt)
                step_prompts(self._mimi)
            except Exception:
                # Non-fatal if standard kyutai moshi package is installed.
                pass

    def _exit_streaming(self) -> None:
        """Really leave streaming mode (closes the ExitStacks from ``_enter_streaming``)."""
        if not self._streaming_active:
            return
        for ctx in reversed(self._stream_contexts):
            close_fn = getattr(ctx, "close", None)
            if callable(close_fn):
                try:
                    close_fn()
                except Exception:
                    pass
        self._stream_contexts = []
        self._streaming_active = False

    def reset_stream(self, scenario_key: str = DEFAULT_SCENARIO_KEY) -> None:
        """Reset streaming state and audio recording buffer for a new Duplex session."""
        self._guarded(self._reset_stream_impl, scenario_key)

    def _reset_stream_impl(self, scenario_key: str) -> None:
        self._scenario_key = scenario_key
        self._in_buffer = np.zeros(0, dtype=np.float32)
        self._recorder.reset()
        self.timing.reset()
        if self.is_loaded:
            self._enter_streaming()

    def unload(self) -> None:
        """Release Moshi/PersonaPlex & Mimi from GPU VRAM (on the CUDA thread)."""
        self.cuda.call(self._unload_impl)

    def _unload_impl(self) -> None:
        self._drop_model()
        free_cuda_memory()

    def _drop_model(self) -> None:
        try:
            self._exit_streaming()
        except Exception:
            self._stream_contexts = []
            self._streaming_active = False
        self._lm_gen = None
        self._lm = None
        self._mimi = None
        self._text_tokenizer = None
        self._in_buffer = np.zeros(0, dtype=np.float32)

    def step_audio(
        self,
        audio_frame: tuple[int, np.ndarray],
    ) -> tuple[list[tuple[int, np.ndarray]], str]:
        """Process one incoming browser audio chunk and emit 0..N 24kHz assistant frames."""
        if not self.spec.enabled or not self.spec.repo_id:
            raise RuntimeError(self.spec.disabled_reason or "Duplex 模式当前不可用。")
        return self._guarded(self._step_audio_impl, audio_frame)

    def _step_audio_impl(
        self,
        audio_frame: tuple[int, np.ndarray],
    ) -> tuple[list[tuple[int, np.ndarray]], str]:
        self._load_impl()
        assert self._mimi is not None and self._lm_gen is not None

        import torch  # type: ignore[import-not-found]

        pcm_24k = normalize_audio_for_whisper(audio_frame, target_sr=MOSHI_SAMPLE_RATE)
        if pcm_24k.size == 0:
            return [], ""

        self._recorder.append_user(pcm_24k)
        self._in_buffer = np.concatenate([self._in_buffer, pcm_24k])

        frame_size = int(getattr(self._mimi, "frame_size", MOSHI_FRAME_SIZE))
        out_frames: list[tuple[int, np.ndarray]] = []
        emitted_text_parts: list[str] = []

        with torch.no_grad():
            while self._in_buffer.size >= frame_size:
                chunk = self._in_buffer[:frame_size]
                self._in_buffer = self._in_buffer[frame_size:]
                frame_t0 = time.perf_counter()

                tensor = torch.from_numpy(chunk).to(device=self._device, dtype=torch.float32)
                tensor = tensor.view(1, 1, frame_size)
                codes = self._mimi.encode(tensor)

                # Step LMGen for each encoded time step (typically T=1 for 1920 samples).
                for step_idx in range(codes.shape[-1]):
                    tokens = self._lm_gen.step(codes[:, :, step_idx : step_idx + 1])
                    if tokens is None:
                        continue
                    text_token_id = int(tokens[0, 0, 0].item())
                    if self._text_tokenizer is not None and text_token_id not in (0, 3):
                        piece = self._text_tokenizer.id_to_piece(text_token_id)
                        piece = piece.replace("▁", " ")
                        emitted_text_parts.append(piece)
                        self._recorder.append_assistant_text(piece)

                    audio_tokens = tokens[:, 1:, :]
                    decoded = self._mimi.decode(audio_tokens)
                    out_pcm = decoded[0, 0].detach().cpu().float().numpy()
                    out_pcm = np.clip(out_pcm, -1.0, 1.0)
                    self._recorder.append_assistant(out_pcm)
                    out_frames.append((MOSHI_SAMPLE_RATE, out_pcm))
                # .cpu() above synchronises CUDA, so this is the real per-frame compute time.
                self.timing.record((time.perf_counter() - frame_t0) * 1000.0)

        return out_frames, "".join(emitted_text_parts)


def build_duplex_practice_session(
    recorder: DuplexAudioRecorder,
    stt: STTBackend,
    config: RuntimeConfig,
    *,
    scenario_key: str = DEFAULT_SCENARIO_KEY,
) -> PracticeSession:
    """Transcribe recorded Duplex audio tracks with Whisper into a PracticeSession for review."""
    scenario = SCENARIOS.get(scenario_key, SCENARIOS[DEFAULT_SCENARIO_KEY])
    session = PracticeSession(
        mode="duplex",
        scenario_key=scenario.key,
        scenario_label=scenario.label_zh,
        started_at=recorder.started_at,
        gpu_summary=f"{config.gpu.name} ({config.gpu.vram_gb:.1f} GB, {config.gpu.tier.value})",
        model_summary=(
            f"Duplex={config.duplex.repo_id or 'disabled'} ({config.duplex.quantization}); "
            f"Post-Review STT={config.stt.model_id}; Review LLM={config.llm.repo_id}/{config.llm.filename}"
        ),
    )

    events: list[tuple[float, str, str]] = []

    user_audio = recorder.user_audio()
    if user_audio[1].size > 0:
        for seg in stt.transcribe_segments(user_audio, language="en"):
            if seg.text.strip():
                events.append((seg.start, "user", seg.text.strip()))

    assistant_audio = recorder.assistant_audio()
    assistant_segments = (
        stt.transcribe_segments(assistant_audio, language="en")
        if assistant_audio[1].size > 0
        else []
    )
    if assistant_segments:
        for seg in assistant_segments:
            if seg.text.strip():
                events.append((seg.start, "assistant", seg.text.strip()))
    else:
        live_text = recorder.assistant_live_text()
        if live_text:
            first_offset = recorder.text_tokens[0].offset_seconds if recorder.text_tokens else 0.0
            events.append((first_offset, "assistant", live_text))

    events.sort(key=lambda item: item[0])
    for offset, role, text in events:
        turn_ts = recorder.started_at + timedelta(seconds=max(0.0, offset))
        session.add_turn(role, text, timestamp=turn_ts)  # type: ignore[arg-type]

    return session
