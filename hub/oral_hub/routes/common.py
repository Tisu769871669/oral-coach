"""Shared route helpers: hub access, login dependency, body limits, cursors."""

from __future__ import annotations

import base64
import json
from typing import Any

from fastapi import Request

from oral_hub.security import client_ip
from oral_hub.util import ApiError


def hub_of(request: Request) -> Any:
    return request.app.state.hub


def ip_of(request: Request) -> str:
    h = hub_of(request)
    peer = request.client.host if request.client else None
    return client_ip(peer, request.headers, h.settings.trusted_proxies)


def require_login(request: Request) -> dict[str, Any]:
    h = hub_of(request)
    sess = h.auth.validate(request.cookies.get(h.settings.cookie_name))
    if sess is None:
        raise ApiError(401, "unauthorized", "请先登录")
    return sess


async def read_body(request: Request, limit: int) -> bytes:
    cl = request.headers.get("content-length")
    if cl is not None:
        try:
            if int(cl) > limit:
                raise ApiError(413, "too_large", "请求体太大")
        except ValueError:
            raise ApiError(400, "invalid_request", "Content-Length 不对") from None
    chunks, size = [], 0
    async for chunk in request.stream():
        size += len(chunk)
        if size > limit:
            raise ApiError(413, "too_large", "请求体太大")
        chunks.append(chunk)
    return b"".join(chunks)


async def read_json(request: Request, limit: int = 256 * 1024) -> dict[str, Any]:
    ctype = (request.headers.get("content-type") or "").split(";")[0].strip().lower()
    if ctype != "application/json":
        raise ApiError(415, "unsupported_media_type", "请求体必须是 application/json")
    raw = await read_body(request, limit)
    if not raw:
        return {}
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        raise ApiError(400, "invalid_request", "JSON 格式不对") from None
    if not isinstance(data, dict):
        raise ApiError(400, "invalid_request", "请求体必须是 JSON 对象")
    return data


def encode_cursor(*parts: Any) -> str:
    return base64.urlsafe_b64encode("|".join(str(p) for p in parts).encode("utf-8")).decode("ascii").rstrip("=")


def decode_cursor(cursor: str | None, n: int) -> list[str] | None:
    if not cursor:
        return None
    try:
        pad = "=" * (-len(cursor) % 4)
        parts = base64.urlsafe_b64decode(cursor + pad).decode("utf-8").split("|")
    except (ValueError, UnicodeDecodeError):
        raise ApiError(400, "invalid_request", "cursor 不对") from None
    if len(parts) != n:
        raise ApiError(400, "invalid_request", "cursor 不对")
    return parts


def clamp_limit(limit: int | None, default: int, maximum: int) -> int:
    if limit is None:
        return default
    return max(1, min(maximum, int(limit)))
