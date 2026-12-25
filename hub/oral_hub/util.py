"""Small shared helpers: ULIDs, time formatting, JSON, errors."""

from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import time
from datetime import date, datetime, timedelta, timezone
from typing import Any
from zoneinfo import ZoneInfo

_CROCKFORD = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"
ULID_RE = re.compile(r"^[0-9A-HJKMNP-TV-Z]{26}$")


def new_ulid(now: float | None = None) -> str:
    """26-char Crockford base32 ULID (48-bit ms timestamp + 80 random bits)."""
    ms = int((time.time() if now is None else now) * 1000) & ((1 << 48) - 1)
    value = (ms << 80) | int.from_bytes(os.urandom(10), "big")
    out = []
    for _ in range(26):
        out.append(_CROCKFORD[value & 31])
        value >>= 5
    return "".join(reversed(out))


def is_ulid(value: Any) -> bool:
    return isinstance(value, str) and bool(ULID_RE.match(value))


def new_token() -> str:
    """256-bit random token, base64url without padding (43 chars)."""
    return secrets.token_urlsafe(32)


def sha256_hex(data: bytes | str) -> str:
    if isinstance(data, str):
        data = data.encode("utf-8")
    return hashlib.sha256(data).hexdigest()


# ------------------------------------------------------------------------- time
def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def iso(dt: datetime | float | None) -> str | None:
    """UTC ``YYYY-MM-DDTHH:MM:SSZ`` (the DB format; sortable as text)."""
    if dt is None:
        return None
    if isinstance(dt, (int, float)):
        dt = datetime.fromtimestamp(float(dt), timezone.utc)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def now_iso() -> str:
    return iso(utcnow())  # type: ignore[return-value]


def parse_iso(value: Any) -> datetime | None:
    """Parse ISO 8601 (``Z`` or offset; naive = UTC). ``None`` if missing / invalid."""
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return datetime.fromtimestamp(float(value), timezone.utc)
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    if text.endswith("Z") or text.endswith("z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def local_date(dt: datetime, tz: ZoneInfo) -> str:
    return dt.astimezone(tz).date().isoformat()


def local_today(tz: ZoneInfo, now: datetime | None = None) -> date:
    return (now or utcnow()).astimezone(tz).date()


def local_day_end_utc(day: date, tz: ZoneInfo) -> datetime:
    """UTC instant when local ``day`` ends (next local midnight)."""
    nxt = datetime.combine(day + timedelta(days=1), datetime.min.time(), tzinfo=tz)
    return nxt.astimezone(timezone.utc)


def local_day_start_utc(day: date, tz: ZoneInfo) -> datetime:
    return datetime.combine(day, datetime.min.time(), tzinfo=tz).astimezone(timezone.utc)


# ------------------------------------------------------------------------- json
def dumps(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def loads(value: str | None, default: Any = None) -> Any:
    if value is None or value == "":
        return default
    try:
        return json.loads(value)
    except (TypeError, ValueError):
        return default


# ------------------------------------------------------------------------ errors
class ApiError(Exception):
    """Raised by handlers; rendered as ``{"error": {"code", "message", **extra}}``."""

    def __init__(self, status: int, code: str, message: str, **extra: Any) -> None:
        super().__init__(f"{status} {code}: {message}")
        self.status = status
        self.code = code
        self.message = message
        self.extra = extra
        self.headers: dict[str, str] = {}

    def body(self) -> dict[str, Any]:
        err = {"code": self.code, "message": self.message, **self.extra}
        return {"error": err}


def clamp(value: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, value))


def word_count(text: str | None) -> int:
    if not text:
        return 0
    return len(re.findall(r"[A-Za-z][A-Za-z'\-]*|\d+", text))
