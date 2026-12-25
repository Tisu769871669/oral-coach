"""Engine → hub callbacks (docs/protocol.md §4). Bearer session_token (auto) or HMAC (manual)."""

from __future__ import annotations

import json
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from starlette.concurrency import run_in_threadpool

from oral_hub import ingest, srs
from oral_hub.routes.common import hub_of, read_body
from oral_hub.util import ApiError

router = APIRouter(prefix="/api/engine")
JSON_LIMIT = 4 * 1024 * 1024


def _path_with_query(request: Request) -> str:
    raw = request.scope.get("raw_path") or request.scope["path"].encode("utf-8")
    path = raw.decode("latin-1")
    qs = (request.scope.get("query_string") or b"").decode("latin-1")
    return path + ("?" + qs if qs else "")


async def _auth(request: Request, body: bytes) -> tuple[str, dict[str, Any] | None, str]:
    h = hub_of(request)
    headers = {k.lower(): v for k, v in request.headers.items()}
    return await run_in_threadpool(h.engine.authenticate, method=request.method,
                                   path_with_query=_path_with_query(request), headers=headers, body=body)


def _json(body: bytes, eid: str) -> dict[str, Any]:
    try:
        data = json.loads(body.decode("utf-8")) if body else {}
    except (UnicodeDecodeError, ValueError):
        raise ApiError(400, "invalid_request", "JSON 格式不对") from None
    if not isinstance(data, dict):
        raise ApiError(400, "invalid_request", "请求体必须是 JSON 对象")
    if data.get("engine_id") not in (None, eid):
        raise ApiError(400, "invalid_request", "engine_id 和 X-Engine-Id 不一致")
    return data


async def _prepare(request: Request, *, limit: int = JSON_LIMIT, ingest_ok: bool = False,
                   may_create: bool = False) -> tuple[dict[str, Any], dict[str, Any], bytes]:
    h = hub_of(request)
    body = await read_body(request, limit)
    eid, run, mode = await _auth(request, body)
    data = _json(body, eid) if request.headers.get("content-type", "").startswith("application/json") else {}
    if may_create:
        run = await run_in_threadpool(h.engine.ensure_manual_run, eid, run, mode, data)
    run = h.engine.require_active(run, ingest=ingest_ok)
    return run, data, body


@router.post("/stage")
async def stage(request: Request) -> Any:
    h = hub_of(request)
    run, data, _ = await _prepare(request, may_create=True)
    return await run_in_threadpool(h.engine.on_stage, run, data)


@router.post("/register")
async def register(request: Request) -> Any:
    h = hub_of(request)
    run, data, _ = await _prepare(request, may_create=True)
    return await run_in_threadpool(h.engine.on_register, run, data)


@router.post("/heartbeat")
async def heartbeat(request: Request) -> Any:
    h = hub_of(request)
    run, data, _ = await _prepare(request, may_create=True)
    return await run_in_threadpool(h.engine.on_heartbeat, run, data)


@router.post("/ingest/turn")
async def ingest_turn(request: Request) -> Any:
    h = hub_of(request)
    run, data, _ = await _prepare(request, ingest_ok=True)
    return await run_in_threadpool(ingest.ingest_turn, h.db, h.settings.tz, run["engine_id"], data)


@router.post("/ingest/blob")
async def ingest_blob(request: Request) -> Any:
    h = hub_of(request)
    run, _, body = await _prepare(request, limit=ingest.MAX_BLOB_BYTES, ingest_ok=True)
    q = request.query_params
    mime = (request.headers.get("content-type") or "audio/mp4").split(";")[0].strip().lower()
    if mime not in ingest.MIME_EXT:
        raise ApiError(415, "unsupported_media_type", "音频必须是 audio/mp4")
    kind = q.get("kind") or "user"
    if kind not in ingest.CLIP_KINDS:
        raise ApiError(400, "invalid_request", "kind 只能是 user 或 native")
    try:
        turn = int(q["turn_index"]) if q.get("turn_index") not in (None, "") else None
        dur = float(q["duration_s"]) if q.get("duration_s") not in (None, "") else None
    except ValueError:
        raise ApiError(400, "invalid_request", "turn_index / duration_s 不对") from None
    return await run_in_threadpool(
        ingest.store_blob, h.db, h.settings.audio_dir, h.settings.tz, engine_id=run["engine_id"],
        session_id=q.get("session_id") or "", clip_id=q.get("clip_id") or "", kind=kind, data=body,
        sha256=request.headers.get("x-content-sha256"), turn_index=turn, duration_s=dur, mime=mime)


@router.post("/ingest/session")
async def ingest_session(request: Request) -> Any:
    h = hub_of(request)
    run, data, _ = await _prepare(request, ingest_ok=True)
    try:
        return await run_in_threadpool(ingest.ingest_session, h.db, h.settings.tz, run["engine_id"], data)
    except ApiError as exc:
        if exc.code == "missing_clips":  # docs/protocol.md §4.6: "missing" sits next to "error"
            body = {"error": {"code": exc.code, "message": exc.message}, "missing": exc.extra.get("missing", [])}
            return JSONResponse(body, status_code=409)
        raise


@router.get("/context")
async def context(request: Request) -> Any:
    h = hub_of(request)
    run, _, _ = await _prepare(request)
    try:
        limit = max(1, min(10, int(request.query_params.get("limit") or 3)))
    except ValueError:
        limit = 3

    def pick() -> list[dict[str, Any]]:
        with h.db.tx() as c:
            return srs.pick_targets(c, limit, mark=True)

    return {"ok": True, "targets": await run_in_threadpool(pick)}
