"""In-process fan-out for the hub SSE stream (``event: message`` + JSON ``type``)."""

from __future__ import annotations

import asyncio
import itertools
import threading
from typing import Any

from oral_hub.util import dumps


class Broadcaster:
    def __init__(self) -> None:
        self._subs: set[asyncio.Queue[tuple[int, dict[str, Any]]]] = set()
        self._lock = threading.Lock()
        self._ids = itertools.count(1)
        self._loop: asyncio.AbstractEventLoop | None = None

    def bind(self, loop: asyncio.AbstractEventLoop) -> None:
        self._loop = loop

    def subscribe(self) -> asyncio.Queue[tuple[int, dict[str, Any]]]:
        q: asyncio.Queue[tuple[int, dict[str, Any]]] = asyncio.Queue(maxsize=200)
        with self._lock:
            self._subs.add(q)
        return q

    def unsubscribe(self, q: asyncio.Queue[tuple[int, dict[str, Any]]]) -> None:
        with self._lock:
            self._subs.discard(q)

    def next_id(self) -> int:
        return next(self._ids)

    def publish(self, event: dict[str, Any]) -> None:
        """Thread-safe; drops events for subscribers that fell 200 events behind."""
        item = (self.next_id(), event)
        with self._lock:
            subs = list(self._subs)
        loop = self._loop
        for q in subs:
            def put(q: asyncio.Queue = q) -> None:
                if q.full():
                    return
                q.put_nowait(item)
            if loop is not None and loop.is_running():
                try:
                    loop.call_soon_threadsafe(put)
                except RuntimeError:
                    pass
            else:
                put()

    @property
    def subscribers(self) -> int:
        with self._lock:
            return len(self._subs)


def sse_frame(event_id: int, data: dict[str, Any]) -> bytes:
    return f"id: {event_id}\nevent: message\ndata: {dumps(data)}\n\n".encode("utf-8")
