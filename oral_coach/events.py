"""Thread-safe event bus feeding the avatar frontend over Server-Sent Events (SSE).

Why SSE instead of FastRTC ``AdditionalOutputs``: the metadata (subtitles, emotions,
state, review progress) is produced from several places -- the FastRTC Coach
generator thread, the Duplex asyncio handler and plain REST calls (opener, text
turn, finish & review). A small bus that any thread can ``publish()`` to, plus one
long-lived ``GET /avatar/api/events`` stream, is independent of the WebRTC
connection lifecycle, survives reconnects (``Last-Event-ID`` replay) and goes
through Gradio's share proxy the same way Gradio's own queue SSE does.

Stdlib only; importable without fastapi.
"""

from __future__ import annotations

import asyncio
import json
import threading
import time
from collections import deque
from typing import Any, AsyncIterator


class EventBus:
    """Fan-out of JSON events to asyncio subscribers, with a bounded replay buffer."""

    def __init__(self, *, history: int = 300, queue_size: int = 1000) -> None:
        self._lock = threading.Lock()
        self._seq = 0
        self._history: deque[dict[str, Any]] = deque(maxlen=history)
        self._subscribers: dict[int, tuple[asyncio.AbstractEventLoop, asyncio.Queue]] = {}
        self._next_sub_id = 0
        self._queue_size = queue_size

    def publish(self, event_type: str, **payload: Any) -> dict[str, Any]:
        """Publish an event from any thread; never blocks, never raises on slow clients."""
        with self._lock:
            self._seq += 1
            event = {"id": self._seq, "type": event_type, "ts": round(time.time(), 3), **payload}
            self._history.append(event)
            subscribers = list(self._subscribers.values())
        for loop, queue in subscribers:
            try:
                loop.call_soon_threadsafe(_put_nowait_drop_oldest, queue, event)
            except RuntimeError:
                # Event loop already closed; the subscriber will be dropped on disconnect.
                pass
        return event

    def recent(self, after_id: int = 0) -> list[dict[str, Any]]:
        with self._lock:
            return [ev for ev in self._history if ev["id"] > after_id]

    @property
    def last_id(self) -> int:
        with self._lock:
            return self._seq

    def subscribe(self) -> tuple[int, asyncio.Queue]:
        """Register the *current* event loop as a subscriber (call from async code)."""
        loop = asyncio.get_running_loop()
        queue: asyncio.Queue = asyncio.Queue(maxsize=self._queue_size)
        with self._lock:
            sub_id = self._next_sub_id
            self._next_sub_id += 1
            self._subscribers[sub_id] = (loop, queue)
        return sub_id, queue

    def unsubscribe(self, sub_id: int) -> None:
        with self._lock:
            self._subscribers.pop(sub_id, None)

    @property
    def subscriber_count(self) -> int:
        with self._lock:
            return len(self._subscribers)

    async def sse_stream(
        self,
        *,
        last_event_id: int | None = None,
        keepalive_seconds: float = 15.0,
        stop: asyncio.Event | None = None,
    ) -> AsyncIterator[str]:
        """Yield SSE-formatted frames; replays missed events when ``last_event_id`` is given."""
        sub_id, queue = self.subscribe()
        try:
            yield "retry: 2000\n\n"
            if last_event_id is not None:
                for event in self.recent(last_event_id):
                    yield format_sse(event)
            while stop is None or not stop.is_set():
                try:
                    event = await asyncio.wait_for(queue.get(), timeout=keepalive_seconds)
                except asyncio.TimeoutError:
                    yield ": keepalive\n\n"
                    continue
                yield format_sse(event)
        finally:
            self.unsubscribe(sub_id)


def _put_nowait_drop_oldest(queue: asyncio.Queue, event: dict[str, Any]) -> None:
    if queue.full():
        try:
            queue.get_nowait()
        except asyncio.QueueEmpty:
            pass
    queue.put_nowait(event)


def format_sse(event: dict[str, Any]) -> str:
    data = json.dumps(event, ensure_ascii=False, separators=(",", ":"))
    return f"id: {event['id']}\nevent: message\ndata: {data}\n\n"
