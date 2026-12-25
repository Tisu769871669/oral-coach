"""Login gate: argon2id password, DB-backed sessions, CSRF checks, CF-Connecting-IP rate limits."""

from __future__ import annotations

import ipaddress
import secrets
import threading
import time
from collections import deque
from dataclasses import dataclass
from datetime import timedelta
from typing import Any, Callable, Mapping

from argon2 import PasswordHasher

from oral_hub.config import Settings
from oral_hub.db import Database
from oral_hub.util import iso, now_iso, sha256_hex, utcnow

REMEMBER_TTL = timedelta(days=30)
SHORT_TTL = timedelta(hours=12)
CSRF_HEADER = "x-requested-with"
CSRF_VALUE = "oral-hub"


# --------------------------------------------------------------------- password
def hash_password(password: str) -> str:
    return PasswordHasher().hash(password)


# ------------------------------------------------------------------- client ip
def client_ip(peer: str | None, headers: Mapping[str, str], trusted: tuple[str, ...]) -> str:
    """``CF-Connecting-IP`` only when the TCP peer is a trusted local proxy (cloudflared)."""
    peer = (peer or "").strip() or "unknown"
    if peer in trusted:
        cf = (headers.get("cf-connecting-ip") or "").strip()
        if cf:
            try:
                return str(ipaddress.ip_address(cf))
            except ValueError:
                return "invalid"
    return peer


# ------------------------------------------------------------------ rate limit
@dataclass
class LimitResult:
    allowed: bool
    retry_after: int = 0
    remaining: int = 0


class LoginRateLimiter:
    """Per-IP: ``per_ip`` failures in ``window`` → lock ``lock_s``. Global: ``global_max`` → lock."""

    def __init__(self, *, per_ip: int = 5, window_s: float = 300, lock_s: float = 300,
                 global_max: int = 50, global_window_s: float = 600, global_lock_s: float = 300,
                 clock: Callable[[], float] = time.monotonic) -> None:
        self.per_ip, self.window_s, self.lock_s = per_ip, window_s, lock_s
        self.global_max, self.global_window_s, self.global_lock_s = global_max, global_window_s, global_lock_s
        self._clock = clock
        self._lock = threading.Lock()
        self._fails: dict[str, deque[float]] = {}
        self._locked: dict[str, float] = {}
        self._gfails: deque[float] = deque()
        self._glocked = 0.0

    def check(self, ip: str) -> LimitResult:
        now = self._clock()
        with self._lock:
            if now < self._glocked:
                return LimitResult(False, max(1, int(self._glocked - now + 0.999)))
            until = self._locked.get(ip, 0.0)
            if now < until:
                return LimitResult(False, max(1, int(until - now + 0.999)))
            q = self._prune(ip, now)
            return LimitResult(True, 0, self.per_ip - len(q))

    def _prune(self, ip: str, now: float) -> deque[float]:
        q = self._fails.setdefault(ip, deque())
        while q and now - q[0] > self.window_s:
            q.popleft()
        return q

    def fail(self, ip: str) -> LimitResult:
        now = self._clock()
        with self._lock:
            q = self._prune(ip, now)
            q.append(now)
            while self._gfails and now - self._gfails[0] > self.global_window_s:
                self._gfails.popleft()
            self._gfails.append(now)
            if len(self._gfails) >= self.global_max:
                self._glocked = now + self.global_lock_s
                self._gfails.clear()
            if len(q) >= self.per_ip:
                self._locked[ip] = now + self.lock_s
                q.clear()
                return LimitResult(False, int(self.lock_s), 0)
            return LimitResult(True, 0, self.per_ip - len(q))

    def success(self, ip: str) -> None:
        with self._lock:
            self._fails.pop(ip, None)
            self._locked.pop(ip, None)


class SimpleRateLimiter:
    """``limit`` events per ``window_s`` per key (manual connect etc.)."""

    def __init__(self, limit: int, window_s: float, clock: Callable[[], float] = time.monotonic) -> None:
        self.limit, self.window_s, self._clock = limit, window_s, clock
        self._events: dict[str, deque[float]] = {}
        self._lock = threading.Lock()

    def hit(self, key: str) -> LimitResult:
        now = self._clock()
        with self._lock:
            q = self._events.setdefault(key, deque())
            while q and now - q[0] > self.window_s:
                q.popleft()
            if len(q) >= self.limit:
                return LimitResult(False, max(1, int(self.window_s - (now - q[0]) + 0.999)))
            q.append(now)
            return LimitResult(True, 0, self.limit - len(q))


# --------------------------------------------------------------------- sessions
class AuthSessions:
    def __init__(self, db: Database) -> None:
        self.db = db
        self._touch: dict[str, float] = {}

    def create(self, *, remember: bool, ip: str, user_agent: str) -> tuple[str, str, int | None]:
        """Returns ``(cookie_value, expires_at_iso, max_age_or_None)``."""
        value = secrets.token_urlsafe(32)
        now = utcnow()
        ttl = REMEMBER_TTL if remember else SHORT_TTL
        expires = iso(now + ttl)
        with self.db.tx() as c:
            c.execute(
                "INSERT INTO auth_sessions(id_hash, created_at, expires_at, last_seen_at, remember, ip, user_agent) "
                "VALUES (?,?,?,?,?,?,?)",
                (sha256_hex(value), iso(now), expires, iso(now), int(remember), ip[:64], (user_agent or "")[:200]),
            )
        return value, expires, int(ttl.total_seconds()) if remember else None

    def validate(self, value: str | None) -> dict[str, Any] | None:
        if not value or len(value) > 128:
            return None
        h = sha256_hex(value)
        row = self.db.one("SELECT * FROM auth_sessions WHERE id_hash=?", (h,))
        if row is None or row["expires_at"] <= now_iso():
            return None
        last = self._touch.get(h, 0.0)
        if time.monotonic() - last > 300:
            self._touch[h] = time.monotonic()
            try:
                with self.db.tx() as c:
                    c.execute("UPDATE auth_sessions SET last_seen_at=? WHERE id_hash=?", (now_iso(), h))
            except Exception:  # noqa: BLE001 - touching is best effort
                pass
        return dict(row)

    def revoke(self, value: str | None) -> None:
        if not value:
            return
        with self.db.tx() as c:
            c.execute("DELETE FROM auth_sessions WHERE id_hash=?", (sha256_hex(value),))

    def purge_expired(self) -> int:
        with self.db.tx() as c:
            return c.execute("DELETE FROM auth_sessions WHERE expires_at<=?", (now_iso(),)).rowcount


def cookie_header(settings: Settings, value: str, max_age: int | None) -> str:
    parts = [f"{settings.cookie_name}={value}", "Path=/", "HttpOnly", "SameSite=Lax"]
    if settings.cookie_secure:
        parts.append("Secure")
    if max_age is not None:
        parts.append(f"Max-Age={max_age}")
    return "; ".join(parts)


def clear_cookie_header(settings: Settings) -> str:
    parts = [f"{settings.cookie_name}=", "Path=/", "HttpOnly", "SameSite=Lax", "Max-Age=0"]
    if settings.cookie_secure:
        parts.append("Secure")
    return "; ".join(parts)


# ------------------------------------------------------------------------ csrf
def csrf_failure(settings: Settings, headers: Mapping[str, str]) -> str | None:
    """Reason string if a state-changing browser request fails the CSRF checks, else None."""
    origin = (headers.get("origin") or "").rstrip("/")
    if not origin or origin not in settings.allowed_origins:
        return "origin"
    site = headers.get("sec-fetch-site")
    if site is None:
        if settings.require_sec_fetch:
            return "sec-fetch-site"
    elif site != "same-origin":
        return "sec-fetch-site"
    if headers.get(CSRF_HEADER) != CSRF_VALUE:
        return "x-requested-with"
    return None
