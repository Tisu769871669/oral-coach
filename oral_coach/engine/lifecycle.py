"""Engine lifecycle: idle timeout, 2 h hard limit, "end & shut down", heartbeats.

Rules (owner-confirmed):

* **Idle 15 min** (no audio activity *and* no API call) -> finalize: review, ingest, exit.
  At 13 min an ``idle_warning`` SSE event is published; any activity -- including
  ``POST /avatar/api/engine/keepalive``, which is what the page's "续时" button calls --
  resets the timer (``idle_cleared`` is published if a warning was pending).
* **Hard limit 2 h** per run, counted from ``ORAL_STARTED_AT`` (hub start time) -- *cannot
  be extended* (续时 only resets the idle timer). ``max_duration_warning`` at 1 h 58 min,
  finalize at 2 h.
* **POST /avatar/api/engine/shutdown** ("结束并关机"), a hub ``{"action": "stop"}``
  heartbeat reply and SIGTERM (ExperimentRunner's stop.signal) all go through the same
  finalize path; SIGTERM uses the *fast* budget because the runner SIGKILLs after 30 s.

After finalize the process exits with code 0. ExperimentRunner's launcher sees the exit
code, writes ``exit_code`` into ``status.json``, the controller marks the job
``succeeded`` (or ``stopped``) and releases the VM.
"""

from __future__ import annotations

import os
import threading
import time
from datetime import datetime, timezone
from dataclasses import dataclass
from typing import Any, Callable

from oral_coach.engine.config import EngineConfig

Publisher = Callable[..., Any]  # publish(event_type, **payload)

# ``shutdown`` event reasons (docs/protocol.md: idle | max_duration | user; plus hub / signal / error)
REASON_IDLE = "idle"
REASON_HARD = "max_duration"
REASON_USER = "user"
REASON_HUB = "hub"
REASON_SIGTERM = "signal"
REASON_ERROR = "error"
FAST_REASONS = frozenset({REASON_SIGTERM})


@dataclass(frozen=True)
class FinalizeBudget:
    total_s: float  # whole finalize, including review + ingest
    fast: bool


NORMAL_BUDGET = FinalizeBudget(total_s=240.0, fast=False)
# SIGTERM: ExperimentRunner SIGKILLs after 30 s -> outbox first, one 5 s ingest, out in 20 s.
FAST_BUDGET = FinalizeBudget(total_s=15.0, fast=True)
HARD_LIMIT_BUDGET = FinalizeBudget(total_s=50.0, fast=False)


class Lifecycle:
    def __init__(
        self,
        config: EngineConfig,
        *,
        publish: Publisher | None = None,
        clock: Callable[[], float] = time.monotonic,
        wall: Callable[[], float] = time.time,
    ) -> None:
        self.config = config
        self.publish = publish
        self._clock = clock
        self._wall = wall
        self._lock = threading.Lock()
        self._last_activity = clock()
        self._last_kind = "start"
        self._idle_warned = False
        self._hard_warned = False
        self._shutdown = threading.Event()
        self.reason: str | None = None
        self.stage = "gpu"

    # ---------------------------------------------------------------- activity
    def touch(self, kind: str = "api") -> None:
        cleared = False
        with self._lock:
            self._last_activity = self._clock()
            self._last_kind = kind
            if self._idle_warned:
                self._idle_warned = False
                cleared = True
        if cleared:
            self._emit("idle_cleared")

    def idle_seconds(self) -> float:
        with self._lock:
            return max(0.0, self._clock() - self._last_activity)

    def hard_remaining(self) -> float:
        return self.config.deadline - self._wall()

    # ---------------------------------------------------------------- shutdown
    def request_shutdown(self, reason: str) -> bool:
        """Idempotent. Returns True for the first request."""
        with self._lock:
            if self._shutdown.is_set():
                return False
            self.reason = reason
            self._shutdown.set()
        self._emit("shutdown", reason=reason, stage="stopping")
        return True

    @property
    def shutting_down(self) -> bool:
        return self._shutdown.is_set()

    def wait(self, timeout: float | None = None) -> str | None:
        self._shutdown.wait(timeout)
        return self.reason

    def budget(self) -> FinalizeBudget:
        if self.reason in FAST_REASONS:
            return FAST_BUDGET
        if self.reason == REASON_HARD:
            return HARD_LIMIT_BUDGET  # the watchdog kills at deadline + 60 s
        return NORMAL_BUDGET

    # -------------------------------------------------------------------- tick
    def tick(self) -> str | None:
        """Check the timers once; returns the shutdown reason if one fired."""
        if self._shutdown.is_set():
            return self.reason
        cfg = self.config
        remaining = self.hard_remaining()
        if remaining <= 0:
            self.request_shutdown(REASON_HARD)
            return REASON_HARD
        if remaining <= cfg.hard_limit_s - cfg.hard_warning_s and not self._hard_warned:
            self._hard_warned = True
            self._emit(
                "max_duration_warning",
                shutdown_in_s=round(remaining, 1),
                deadline=round(cfg.deadline, 1),
                extendable=False,
                message="本次练习还有 2 分钟到 2 小时上限，到点会自动复盘并关机（不能续时）。",
            )
        idle = self.idle_seconds()
        if idle >= cfg.idle_timeout_s:
            self.request_shutdown(REASON_IDLE)
            return REASON_IDLE
        if idle >= cfg.idle_warning_s:
            with self._lock:
                fire = not self._idle_warned
                self._idle_warned = True
            if fire:
                self._emit(
                    "idle_warning",
                    idle_s=round(idle, 1),
                    shutdown_in_s=round(cfg.idle_timeout_s - idle, 1),
                    message="已经 13 分钟没有说话或操作，2 分钟后会自动复盘并关机；说句话或点一下就能继续。",
                )
        return None

    def status(self) -> dict[str, Any]:
        cfg = self.config
        idle = self.idle_seconds()
        return {
            "engine_id": cfg.engine_id,
            "stage": self.stage,
            "idle_s": round(idle, 1),
            "idle_timeout_s": cfg.idle_timeout_s,
            "idle_shutdown_in_s": round(max(0.0, cfg.idle_timeout_s - idle), 1),
            "last_activity": self._last_kind,
            "hard_limit_s": cfg.hard_limit_s,
            "hard_remaining_s": round(max(0.0, self.hard_remaining()), 1),
            "deadline": datetime.fromtimestamp(cfg.deadline, tz=timezone.utc).isoformat(timespec="seconds"),
            "extendable": False,
            "shutting_down": self.shutting_down,
            "shutdown_reason": self.reason,
        }

    def run_timers(self, *, interval: float = 1.0, stop: threading.Event | None = None) -> threading.Thread:
        def _loop() -> None:
            while not self._shutdown.is_set() and not (stop is not None and stop.is_set()):
                try:
                    self.tick()
                except Exception:
                    pass
                self._shutdown.wait(interval)

        t = threading.Thread(target=_loop, name="oral-lifecycle", daemon=True)
        t.start()
        return t

    def run_heartbeat(
        self,
        send: Callable[[dict[str, Any]], dict[str, Any]],
        *,
        extra: Callable[[], dict[str, Any]] | None = None,
        interval: float | None = None,
        log: Callable[[str], None] | None = print,
    ) -> threading.Thread:
        """Periodic hub heartbeat; also prints a line so the runner's stall watchdog sees log growth."""
        period = interval or self.config.heartbeat_interval_s

        def _loop() -> None:
            while not self._shutdown.wait(period):
                status = self.status()
                if extra is not None:
                    try:
                        status.update(extra())
                    except Exception:
                        pass
                if log is not None:
                    log(
                        f"[engine] alive stage={status['stage']} idle={status['idle_s']:.0f}s "
                        f"remaining={status['hard_remaining_s']:.0f}s"
                    )
                try:
                    resp = send(status) or {}
                except Exception:
                    resp = {}
                if str(resp.get("action", "")).lower() == "stop":
                    self.request_shutdown(REASON_HUB)

        t = threading.Thread(target=_loop, name="oral-heartbeat", daemon=True)
        t.start()
        return t

    def _emit(self, event_type: str, **payload: Any) -> None:
        if self.publish is None:
            return
        try:
            self.publish(event_type, **payload)
        except Exception:
            pass


class Watchdog:
    """Hard stop independent of everything else.

    * the global deadline: ``ORAL_STARTED_AT + hard limit + grace`` (the graceful 2 h finalize
      gets ``grace`` seconds; after that the process exits with code 1);
    * per-stage timeouts for ``deps`` / ``weights`` (``ORAL_STAGE_TIMEOUT_S``, 25 min).

    Started at the very beginning of bootstrap and serve, before any pip install / download.
    """

    def __init__(
        self,
        deadline: float,
        *,
        grace_s: float = 60.0,
        on_fire: Callable[[str], None] | None = None,
        wall: Callable[[], float] = time.time,
        interval: float = 1.0,
    ) -> None:
        self.deadline = deadline
        self.grace_s = grace_s
        self.on_fire = on_fire or (lambda reason: os._exit(1))
        self._wall = wall
        self._interval = interval
        self._stage: tuple[str, float] | None = None  # (name, deadline)
        self._stop = threading.Event()
        self.fired: str | None = None
        self._thread: threading.Thread | None = None

    def stage(self, name: str | None, timeout_s: float | None = None) -> None:
        self._stage = (name, self._wall() + timeout_s) if name and timeout_s else None

    def check(self) -> str | None:
        now = self._wall()
        if now > self.deadline + self.grace_s:
            return "watchdog"
        if self._stage is not None and now > self._stage[1]:
            return f"stage_timeout:{self._stage[0]}"
        return None

    def start(self) -> "Watchdog":
        def _loop() -> None:
            while not self._stop.wait(self._interval):
                reason = self.check()
                if reason:
                    self.fired = reason
                    self.on_fire(reason)
                    return

        self._thread = threading.Thread(target=_loop, name="oral-watchdog", daemon=True)
        self._thread.start()
        return self

    def stop(self) -> None:
        self._stop.set()
