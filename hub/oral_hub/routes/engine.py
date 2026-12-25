"""Browser → hub engine control (docs/hub-api.md §11)."""

from __future__ import annotations

import asyncio
from typing import Any, AsyncIterator

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse, StreamingResponse
from starlette.concurrency import run_in_threadpool

from oral_hub.engine.events import sse_frame
from oral_hub.routes.common import hub_of, ip_of, read_json, require_login
from oral_hub.util import ApiError

router = APIRouter(prefix="/api/engine", dependencies=[Depends(require_login)])
KEEPALIVE_S = 15.0


@router.get("/status")
def status(request: Request) -> Any:
    return hub_of(request).engine.snapshot()


@router.get("/events")
async def events(request: Request) -> StreamingResponse:
    h = hub_of(request)
    q = h.events.subscribe()

    async def gen() -> AsyncIterator[bytes]:
        try:
            snap = await run_in_threadpool(h.engine.snapshot)
            yield sse_frame(h.events.next_id(), {"type": "status", **snap})
            while True:
                if await request.is_disconnected():
                    break
                try:
                    eid, event = await asyncio.wait_for(q.get(), timeout=KEEPALIVE_S)
                except asyncio.TimeoutError:
                    yield b": keepalive\n\n"
                    continue
                yield sse_frame(eid, event)
        finally:
            h.events.unsubscribe(q)

    return StreamingResponse(gen(), media_type="text/event-stream", headers={
        "Cache-Control": "no-cache, no-transform", "X-Accel-Buffering": "no", "Connection": "keep-alive"})


@router.post("/start")
async def start(request: Request) -> Any:
    await read_json(request)
    code, body = await run_in_threadpool(hub_of(request).engine.start)
    return JSONResponse(body, status_code=code)


@router.post("/stop")
async def stop(request: Request) -> Any:
    data = await read_json(request)
    reason = data.get("reason") if isinstance(data.get("reason"), str) else "user"
    code, body = await run_in_threadpool(hub_of(request).engine.stop, reason)
    return JSONResponse(body, status_code=code)


@router.get("/connection")
def connection(request: Request) -> Any:
    return JSONResponse(hub_of(request).engine.connection(), headers={"Cache-Control": "no-store"})


@router.post("/manual")
async def manual(request: Request) -> Any:
    h = hub_of(request)
    lim = h.manual_limiter.hit(ip_of(request))
    if not lim.allowed:
        err = ApiError(429, "rate_limited", "尝试太频繁，请稍后再试", retry_after=lim.retry_after)
        err.headers = {"Retry-After": str(lim.retry_after)}
        raise err
    data = await read_json(request)
    return await run_in_threadpool(h.engine.manual_connect, data.get("engine_url"), data.get("engine_id"))
