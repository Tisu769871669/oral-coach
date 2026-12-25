"""Dual-mode VRAM coordinator managing Coach and Duplex lifecycles cleanly."""

from __future__ import annotations

import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Literal

from oral_coach.coach import CoachPipeline
from oral_coach.duplex import DuplexBackend, MoshiDuplexEngine, build_duplex_practice_session
from oral_coach.gpu_config import RuntimeConfig
from oral_coach.llm import LLMBackend, LlamaCppLLM
from oral_coach.paths import StoragePaths
from oral_coach.prompts import DEFAULT_SCENARIO_KEY
from oral_coach.review import ReviewGenerator
from oral_coach.session import ReviewReport
from oral_coach.stt import FasterWhisperSTT, STTBackend
from oral_coach.tts import KokoroOnnxTTS, TTSBackend

ActiveMode = Literal["idle", "coach", "duplex"]

_PREREAD_CHUNK = 16 * 1024 * 1024
_READ_SHARE = 0.9  # progress: 0–90 % = reading the GGUF from Drive, 90–100 % = loading it


def preread_file(path: str | Path, on_bytes: Callable[[int, int], None] | None = None, *, chunk: int = _PREREAD_CHUNK) -> int:
    """Read a file once, sequentially, so the OS page cache holds it.

    On Colab the GGUF lives on Google Drive (FUSE): llama.cpp's mmap would otherwise pull
    9 GB in random order with no feedback (~160 s of apparent "hang"). A sequential read
    is faster and gives real progress; the following ``Llama(...)`` then reads from RAM.
    """
    total = Path(path).stat().st_size
    done = 0
    buf = bytearray(chunk)
    view = memoryview(buf)
    with open(path, "rb", buffering=0) as handle:
        while True:
            n = handle.readinto(view)
            if not n:
                break
            done += n
            if on_bytes is not None:
                on_bytes(done, total)
    return done


class ModelCoordinator:
    """Coordinates Coach and Duplex backends with automatic VRAM unloading on <=48GB GPUs."""

    def __init__(
        self,
        config: RuntimeConfig,
        paths: StoragePaths,
        *,
        hf_token: str | None = None,
        llm: LLMBackend | None = None,
        stt: STTBackend | None = None,
        tts: TTSBackend | None = None,
        duplex: DuplexBackend | None = None,
        scenario_key: str = DEFAULT_SCENARIO_KEY,
        enable_live_silent_notes: bool = True,
    ) -> None:
        self.config = config
        self.paths = paths
        self._hf_token = hf_token
        self.active_mode: ActiveMode = "idle"

        self.llm: LLMBackend = llm or LlamaCppLLM(config.llm, paths, hf_token=hf_token)
        self.stt: STTBackend = stt or FasterWhisperSTT(config.stt, paths)
        self.tts: TTSBackend = tts or KokoroOnnxTTS(config.tts, paths)
        self.duplex: DuplexBackend = duplex or MoshiDuplexEngine(
            config.duplex, paths, hf_token=hf_token
        )

        self._warmup_lock = threading.Lock()
        self._warmup_thread: threading.Thread | None = None
        self._warmup_listeners: list[Callable[[dict[str, Any]], None]] = []
        self._warmup: dict[str, Any] = {
            "state": "idle",  # idle | loading | ready | error | skipped
            "phase": "",  # reading | loading
            "progress": 0.0,
            "bytes_read": 0,
            "total_bytes": 0,
            "message": "",
            "elapsed": 0.0,
        }

        # v4: background pronunciation/fluency assessment (set by engine.bootstrap.step3_cache).
        self.assessor: Any | None = None

        self.coach = CoachPipeline(
            config,
            llm=self.llm,
            stt=self.stt,
            tts=self.tts,
            scenario_key=scenario_key,
            enable_live_silent_notes=enable_live_silent_notes,
        )

    # ------------------------------------------------------------- LLM warm-up
    def warmup_status(self) -> dict[str, Any]:
        return dict(self._warmup)

    def add_warmup_listener(self, listener: Callable[[dict[str, Any]], None]) -> None:
        self._warmup_listeners.append(listener)
        listener(self.warmup_status())

    def _set_warmup(self, **changes: Any) -> None:
        self._warmup.update(changes)
        snapshot = self.warmup_status()
        for listener in list(self._warmup_listeners):
            try:
                listener(snapshot)
            except Exception:
                pass

    def start_coach_warmup(self, *, preread: bool = True) -> threading.Thread | None:
        """Load the Coach LLM in the background (idempotent), reporting progress.

        Called from notebook cell 3 and again by ``launch_app`` (no-op the second time),
        so the first Coach turn does not stall for minutes while the 9 GB GGUF is read
        from Drive. Progress goes to :meth:`warmup_status` and the registered listeners.
        """
        with self._warmup_lock:
            if self._warmup_thread is not None and self._warmup_thread.is_alive():
                return self._warmup_thread
            if self.llm.is_loaded:
                self._set_warmup(state="ready", phase="", progress=1.0, message="大模型已就绪")
                return None
            thread = threading.Thread(target=self._run_warmup, args=(preread,), name="coach-llm-warmup", daemon=True)
            self._warmup_thread = thread
            self._set_warmup(state="loading", phase="reading", progress=0.0, message="正在准备大模型…")
            thread.start()
            return thread

    def _run_warmup(self, preread: bool) -> None:
        t0 = time.monotonic()
        last = [0.0]
        try:
            path: Path | None = None
            if hasattr(self.llm, "ensure_downloaded"):
                path = Path(self.llm.ensure_downloaded())  # type: ignore[attr-defined]
            if preread and path is not None and path.is_file():

                def on_bytes(done: int, total: int) -> None:
                    now = time.monotonic()
                    if now - last[0] < 0.5 and done < total:
                        return
                    last[0] = now
                    self._set_warmup(
                        phase="reading",
                        progress=round(_READ_SHARE * done / max(total, 1), 4),
                        bytes_read=done,
                        total_bytes=total,
                        elapsed=round(now - t0, 1),
                        message=f"正在从 Drive 读取大模型 {done / 1e9:.1f} / {total / 1e9:.1f} GB",
                    )

                preread_file(path, on_bytes)
            if self.active_mode == "duplex":
                self._set_warmup(state="skipped", phase="", message="正在使用 Duplex，Coach 大模型稍后再加载")
                return
            self._set_warmup(phase="loading", progress=_READ_SHARE, message="正在把大模型加载到 GPU…")
            self.llm.load()
            self._set_warmup(
                state="ready", phase="", progress=1.0, elapsed=round(time.monotonic() - t0, 1), message="大模型已就绪"
            )
            try:  # Kokoro is small; warming it too is a bonus, never an error
                if hasattr(self.tts, "load") and not getattr(self.tts, "is_loaded", True):
                    self.tts.load()
            except Exception:
                pass
        except Exception as exc:  # noqa: BLE001 - the first Coach turn will retry and report
            self._set_warmup(state="error", phase="", elapsed=round(time.monotonic() - t0, 1), message=f"大模型预加载失败：{exc}")

    def ensure_coach_ready(self) -> None:
        """Prepare Coach mode, freeing Duplex VRAM first when needed."""
        if self.config.unload_on_mode_switch and self.duplex.is_loaded:
            self.duplex.unload()
        self.active_mode = "coach"

    def ensure_duplex_ready(self) -> None:
        """Prepare Duplex mode; rejects cleanly on T4/CPU and frees Coach VRAM on L4."""
        if not self.config.duplex.enabled:
            raise RuntimeError(
                self.config.duplex.disabled_reason
                or "当前硬件不支持 Duplex 全双工模式，请使用 Coach 模式。"
            )
        if self.config.unload_on_mode_switch:
            if self.llm.is_loaded:
                self.llm.unload()
            if self.stt.is_loaded:
                self.stt.unload()
            if self.assessor is not None and hasattr(self.assessor, "unload_model"):
                self.assessor.unload_model()  # ~1.3 GB; Duplex sessions are scored after the call
        self.active_mode = "duplex"

    def preload_weights(self, *, include_duplex: bool = True) -> dict[str, str]:
        """Download model weights into persistent Drive cache without loading all onto GPU at once."""
        status: dict[str, str] = {}
        self.paths.ensure_dirs()

        if hasattr(self.llm, "ensure_downloaded"):
            path = self.llm.ensure_downloaded()  # type: ignore[attr-defined]
            status["llm"] = str(path)
        if hasattr(self.tts, "ensure_downloaded"):
            onnx_path, _voices = self.tts.ensure_downloaded()  # type: ignore[attr-defined]
            status["tts"] = str(onnx_path)
        if hasattr(self.stt, "ensure_downloaded"):
            status["stt"] = str(self.stt.ensure_downloaded())  # type: ignore[attr-defined]
        else:
            status["stt"] = f"{self.config.stt.model_id} -> {self.paths.whisper_dir}"

        if include_duplex and self.config.duplex.enabled and hasattr(self.duplex, "ensure_downloaded"):
            self.duplex.ensure_downloaded()  # type: ignore[attr-defined]
            status["duplex"] = str(self.config.duplex.repo_id)
        elif not self.config.duplex.enabled:
            status["duplex"] = "disabled"

        return status

    def finish_coach_and_review(
        self,
        *,
        created_at: datetime | None = None,
        save: bool = True,
    ) -> ReviewReport:
        """Finalize current Coach session and generate+save the Markdown review report."""
        self.ensure_coach_ready()
        return self.coach.generate_review(self.paths, created_at=created_at, save=save)

    def finish_duplex_and_review(
        self,
        *,
        scenario_key: str = DEFAULT_SCENARIO_KEY,
        created_at: datetime | None = None,
        save: bool = True,
    ) -> ReviewReport:
        """Finalize Duplex session: unload Moshi -> Whisper transcribe -> LLM review -> save .md."""
        recorder = self.duplex.recorder

        # Free Duplex VRAM before loading Whisper + LLM for post-session review on L4/A100-40GB.
        if self.config.unload_on_mode_switch and self.duplex.is_loaded:
            self.duplex.unload()

        self.active_mode = "coach"
        duplex_session = build_duplex_practice_session(
            recorder=recorder,
            stt=self.stt,
            config=self.config,
            scenario_key=scenario_key,
        )

        def _review_text(prompt: str, max_tokens: int = 2048) -> str:
            return self.llm.complete(prompt, max_tokens=max_tokens, temperature=0.2)

        review_gen = ReviewGenerator(_review_text)
        return review_gen.generate(
            duplex_session,
            paths=self.paths,
            created_at=created_at,
            save=save,
        )

    def unload_all(self) -> None:
        """Unload every model from GPU/CPU memory."""
        self.coach.interrupt()
        self.duplex.unload()
        self.llm.unload()
        self.stt.unload()
        self.tts.unload()
        self.active_mode = "idle"
