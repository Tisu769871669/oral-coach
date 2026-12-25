"""Background assessment worker: scores one sentence at a time, never blocks the chat.

The Coach pipeline calls :meth:`AssessmentService.submit` right after STT (a queue put,
microseconds). A single daemon thread loads the phoneme model lazily, scores the
utterance (~tens of ms on an L4) and hands the JSON to ``on_result`` -- the avatar app
publishes it as an ``assessment`` SSE event and stores it in the practice session.

When the queue is full the *oldest* pending sentence is dropped (the conversation always
wins). :meth:`drain` waits for pending work before shutdown so the final ingest
includes every sentence that was scored.
"""

from __future__ import annotations

import queue
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Sequence

from oral_coach.assess.fluency import TimedWord
from oral_coach.assess.schema import MODE_FREE

ResultSink = Callable[[dict[str, Any], dict[str, Any]], None]


@dataclass
class AssessJob:
    audio: Any
    transcript: str = ""
    words: Sequence[TimedWord] | None = None
    reference_text: str = ""
    mode: str = MODE_FREE
    utterance_id: str = ""
    context: dict[str, Any] = field(default_factory=dict)
    submitted_at: float = field(default_factory=time.monotonic)


class AssessmentService:
    def __init__(
        self,
        scorer_factory: Callable[[], Any],
        *,
        on_result: ResultSink | None = None,
        on_error: Callable[[str], None] | None = None,
        max_queue: int = 8,
    ) -> None:
        self._factory = scorer_factory
        self._scorer: Any | None = None
        self.on_result = on_result
        self.on_error = on_error
        self._queue: "queue.Queue[AssessJob | None]" = queue.Queue(maxsize=max_queue)
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()
        # One lock for every model access: the worker thread, the read-aloud API (threadpool)
        # and unload_model() (Duplex switch) must never run concurrently on the GPU model.
        self._model_lock = threading.RLock()
        self._busy = threading.Event()
        self._stopped = threading.Event()
        self.dropped = 0
        self.completed = 0
        self.failed = 0
        self.last_error = ""
        self.load_state = "idle"  # idle | loading | ready | error

    # ----------------------------------------------------------------- control
    def start(self) -> "AssessmentService":
        with self._lock:
            if self._thread is None or not self._thread.is_alive():
                self._stopped.clear()
                self._thread = threading.Thread(target=self._run, name="oral-assess", daemon=True)
                self._thread.start()
        return self

    def warmup(self) -> None:
        """Load the model in the worker thread (no scoring)."""
        self.start()
        self._put(AssessJob(audio=None, context={"_warmup": True}))

    def load_now(self) -> str:
        """Load the model in the caller's thread. Returns ``""`` on success, else the error text."""
        try:
            self._ensure_scorer()
            return ""
        except Exception as exc:  # noqa: BLE001 - reported, the engine turns assessment off
            self.last_error = f"{type(exc).__name__}: {exc}"
            cause = exc.__cause__ or exc.__context__
            if cause is not None:
                self.last_error += f" <- {type(cause).__name__}: {cause}"
            self.last_error = self.last_error[:500]
            return self.last_error

    def stop(self, timeout: float = 5.0) -> None:
        self._stopped.set()
        try:
            self._queue.put_nowait(None)
        except queue.Full:
            pass
        if self._thread is not None:
            self._thread.join(timeout)

    def drain(self, timeout: float = 10.0) -> bool:
        """Wait until the queue is empty and the worker idle. True if drained in time."""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if self._idle():
                return True
            time.sleep(0.02)
        return self._idle()

    def _idle(self) -> bool:
        with self._queue.mutex:  # unfinished_tasks drops only after task_done()
            return self._queue.unfinished_tasks == 0

    def unload_model(self) -> None:
        """Free the phoneme model's VRAM (e.g. before Moshi loads); reloads lazily on the next job."""
        with self._model_lock:
            scorer = self._scorer
            model = getattr(scorer, "model", None)
            if model is not None and hasattr(model, "unload"):
                model.unload()
                self.load_state = "idle"
                self._scorer = None

    def status(self) -> dict[str, Any]:
        return {
            "model": self.load_state,
            "pending": self._queue.qsize(),
            "completed": self.completed,
            "failed": self.failed,
            "dropped": self.dropped,
            "last_error": self.last_error,
        }

    # ------------------------------------------------------------------ submit
    def submit(
        self,
        audio: Any,
        *,
        transcript: str = "",
        words: Sequence[TimedWord] | None = None,
        reference_text: str = "",
        mode: str = MODE_FREE,
        utterance_id: str = "",
        context: dict[str, Any] | None = None,
    ) -> bool:
        """Queue one utterance. Never blocks; returns False if it replaced an older job."""
        self.start()
        job = AssessJob(
            audio=audio,
            transcript=transcript,
            words=list(words) if words else None,
            reference_text=reference_text,
            mode=mode,
            utterance_id=utterance_id,
            context=dict(context or {}),
        )
        return self._put(job)

    def _put(self, job: AssessJob) -> bool:
        replaced = False
        while True:
            try:
                self._queue.put_nowait(job)
                return not replaced
            except queue.Full:
                try:
                    old = self._queue.get_nowait()
                    self._queue.task_done()  # the dropped job will never be processed
                    if old is not None:
                        self.dropped += 1
                        replaced = True
                except queue.Empty:
                    pass

    # ------------------------------------------------------------------ worker
    def _ensure_scorer(self) -> Any:
        with self._model_lock:
            return self._ensure_scorer_locked()

    def _ensure_scorer_locked(self) -> Any:
        if self._scorer is None:
            self.load_state = "loading"
            try:
                scorer = self._factory()
                model = getattr(scorer, "model", None)
                if model is not None and hasattr(model, "load"):
                    model.load()
                    if hasattr(model, "warmup"):
                        model.warmup()
                self._scorer = scorer
                self.load_state = "ready"
            except Exception:
                self.load_state = "error"
                raise
        return self._scorer

    def score_now(self, job: AssessJob) -> dict[str, Any]:
        """Synchronous scoring in the caller's thread (read-aloud API, benchmarks)."""
        with self._model_lock:
            scorer = self._ensure_scorer_locked()
            return scorer.assess(
                job.audio,
                reference_text=job.reference_text,
                asr_words=job.words,
                mode=job.mode,
                utterance_id=job.utterance_id,
                transcript=job.transcript,
            )

    def _run(self) -> None:
        while not self._stopped.is_set():
            try:
                job = self._queue.get(timeout=0.5)
            except queue.Empty:
                continue
            if job is None:
                break
            self._busy.set()
            try:
                if job.context.get("_warmup"):
                    self._ensure_scorer()
                    continue
                result = self.score_now(job)
                result["queue_ms"] = round(1000 * (time.monotonic() - job.submitted_at), 1)
                self.completed += 1
                if self.on_result is not None:
                    try:
                        self.on_result(result, job.context)
                    except Exception:
                        pass
            except Exception as exc:  # noqa: BLE001 - assessment must never take the engine down
                self.failed += 1
                self.last_error = f"{type(exc).__name__}: {exc}"
                if self.on_error is not None:
                    try:
                        self.on_error(self.last_error)
                    except Exception:
                        pass
            finally:
                self._busy.clear()
                self._queue.task_done()
