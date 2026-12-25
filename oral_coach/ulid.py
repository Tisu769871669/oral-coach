"""Minimal ULID (26 chars, Crockford base32, time-ordered) -- no dependency."""

from __future__ import annotations

import os
import re
import threading
import time

_ALPHABET = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"
ULID_RE = re.compile(r"^[0-9A-HJKMNP-TV-Z]{26}$")
_lock = threading.Lock()
_last = [0, 0]  # last ms, last random (monotonic within the same ms)


def new_ulid(now_ms: int | None = None) -> str:
    ms = int(time.time() * 1000) if now_ms is None else int(now_ms)
    with _lock:
        if ms == _last[0]:
            rnd = (_last[1] + 1) & ((1 << 80) - 1)
        else:
            rnd = int.from_bytes(os.urandom(10), "big")
        _last[0], _last[1] = ms, rnd
    value = (ms << 80) | rnd
    out = []
    for _ in range(26):
        out.append(_ALPHABET[value & 31])
        value >>= 5
    return "".join(reversed(out))


def is_ulid(value: str) -> bool:
    return bool(ULID_RE.match(value or ""))
