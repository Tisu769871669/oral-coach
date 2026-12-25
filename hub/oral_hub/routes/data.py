"""Browser → hub learning data (docs/hub-api.md §1–§10)."""

from __future__ import annotations

import asyncio
import json
import math
import re
from datetime import date, timedelta
from typing import Any

from fastapi import APIRouter, Depends, Request
from fastapi.responses import FileResponse, JSONResponse, Response
from starlette.concurrency import run_in_threadpool

from oral_hub import ingest, srs, stats
from oral_hub.catalog import LEVEL_KEYS, LEVELS, MODES, SCENARIO_KEYS, SCENARIOS, public_character
from oral_hub.routes.common import (clamp_limit, decode_cursor, encode_cursor, hub_of, ip_of, read_json,
                                    require_login)
from oral_hub.passwords import MIN_PASSWORD_LEN, PasswordError, check_new_password
from oral_hub.security import clear_cookie_header, cookie_header
from oral_hub.util import (ApiError, dumps, iso, loads, local_day_end_utc, local_today, new_ulid, now_iso,
                           parse_iso, utcnow)

public = APIRouter()
router = APIRouter(dependencies=[Depends(require_login)])

# ============================================================================ auth
LOGIN_DELAY_S = 0.4


async def _credential_request(request: Request, operation: Any) -> Any:
    # Read outside the critical section. Only one Argon2 operation may run at a
    # time, and no queued request can skip a failure or a password rotation.
    data = await read_json(request, 4096)
    async with hub_of(request).credential_lock:
        try:
            response = await operation(request, data)
        except ApiError as exc:
            if exc.status != 401:
                raise
            response = exc
    if isinstance(response, ApiError):
        await asyncio.sleep(LOGIN_DELAY_S)
        raise response
    if isinstance(response, JSONResponse) and response.status_code == 401:
        await asyncio.sleep(LOGIN_DELAY_S)
    return response


@public.post("/api/auth/login")
async def login(request: Request) -> Any:
    return await _credential_request(request, _login)


async def _login(request: Request, data: dict[str, Any]) -> Any:
    h = hub_of(request)
    ip = ip_of(request)
    lim = h.login_limiter.check(ip)
    if not lim.allowed:
        return _rate_limited(lim.retry_after)
    password = data.get("password")
    remember = bool(data.get("remember", True))
    ok = await run_in_threadpool(h.password.verify, password if isinstance(password, str) else "")
    if not ok:
        res = h.login_limiter.fail(ip)
        if not res.allowed:
            return _rate_limited(res.retry_after)
        return JSONResponse({"error": {"code": "bad_password", "message": "口令不对", "remaining": res.remaining}},
                            status_code=401)
    h.login_limiter.success(ip)
    value, expires, max_age = await run_in_threadpool(h.auth.create, remember=remember, ip=ip,
                                                      user_agent=request.headers.get("user-agent", ""))
    resp = JSONResponse({"ok": True, "expires_at": expires})
    resp.headers["set-cookie"] = cookie_header(h.settings, value, max_age)
    return resp


def _rate_limited(retry_after: int) -> JSONResponse:
    minutes = max(1, math.ceil(retry_after / 60))
    return JSONResponse({"error": {"code": "rate_limited", "message": f"尝试太频繁，请 {minutes} 分钟后再试",
                                   "retry_after": retry_after}}, status_code=429,
                        headers={"Retry-After": str(retry_after)})


# ========================================================= first-run setup / change
@public.get("/api/setup/status")
def setup_status(request: Request) -> Any:
    h = hub_of(request)
    exp = h.password.code_expires_ts() if h.password.setup_required else None
    return {"setup_required": h.password.setup_required, "code_expires_at": iso(exp) if exp else None,
            "min_length": MIN_PASSWORD_LEN}


@public.post("/api/setup")
async def setup(request: Request) -> Any:
    return await _credential_request(request, _setup)


async def _setup(request: Request, data: dict[str, Any]) -> Any:
    h = hub_of(request)
    if not h.password.setup_required:
        raise ApiError(409, "already_set", "口令已经设置过了，请直接登录")
    ip = ip_of(request)
    lim = h.setup_limiter.check(ip)
    if not lim.allowed:
        return _rate_limited(lim.retry_after)
    result = await run_in_threadpool(h.password.check_setup_code, data.get("code"))
    if result != "ok":
        res = h.setup_limiter.fail(ip)
        if not res.allowed:
            return _rate_limited(res.retry_after)
        if result == "expired":
            raise ApiError(401, "code_expired", "设置码已过期，请让部署的人重新取一份（hub 会自动换新码）")
        raise ApiError(401, "bad_code", "设置码不对", remaining=res.remaining)
    try:
        pw = check_new_password(data.get("password"), data.get("password2"))
    except PasswordError as exc:
        raise ApiError(400, "invalid_password", str(exc)) from None

    def apply() -> tuple[str, str, int | None]:
        if not h.password.setup_required:  # lost a race with another tab
            raise ApiError(409, "already_set", "口令已经设置过了，请直接登录")
        h.password.set_password(pw)
        return h.auth.create(remember=True, ip=ip, user_agent=request.headers.get("user-agent", ""))

    value, expires, max_age = await run_in_threadpool(apply)
    h.setup_limiter.success(ip)
    resp = JSONResponse({"ok": True, "expires_at": expires})
    resp.headers["set-cookie"] = cookie_header(h.settings, value, max_age)
    return resp


@router.post("/api/auth/password")
async def change_password(request: Request) -> Any:
    return await _credential_request(request, _change_password)


async def _change_password(request: Request, data: dict[str, Any]) -> Any:
    h = hub_of(request)
    if h.password.source == "env":
        raise ApiError(409, "password_managed_by_env",
                       "口令写在服务器的配置文件里，只能在服务器上用 hash_password.py 修改")
    ip = ip_of(request)
    lim = h.login_limiter.check(ip)
    if not lim.allowed:
        return _rate_limited(lim.retry_after)
    current = data.get("current")
    ok = await run_in_threadpool(h.password.verify, current if isinstance(current, str) else "")
    if not ok:
        res = h.login_limiter.fail(ip)
        if not res.allowed:
            return _rate_limited(res.retry_after)
        return JSONResponse({"error": {"code": "bad_password", "message": "当前口令不对", "remaining": res.remaining}},
                            status_code=401)
    try:
        pw = check_new_password(data.get("password"), data.get("password2"))
    except PasswordError as exc:
        raise ApiError(400, "invalid_password", str(exc)) from None
    h.login_limiter.success(ip)
    keep = request.cookies.get(h.settings.cookie_name) or ""

    def apply() -> int:
        return h.password.set_password(pw, keep=keep)

    others = await run_in_threadpool(apply)
    return {"ok": True, "signed_out_sessions": others}


@public.post("/api/auth/logout")
async def logout(request: Request) -> Any:
    h = hub_of(request)
    await run_in_threadpool(h.auth.revoke, request.cookies.get(h.settings.cookie_name))
    resp = JSONResponse({"ok": True})
    resp.headers["set-cookie"] = clear_cookie_header(h.settings)
    resp.headers["clear-site-data"] = '"cache"'
    return resp


@router.get("/api/me")
def me(request: Request, sess: dict[str, Any] = Depends(require_login)) -> Any:
    h = hub_of(request)
    s = h.settings
    return {"ok": True, "user": {"name": "我"}, "timezone": s.timezone, "today": local_today(s.tz).isoformat(),
            "server_time": now_iso(), "session_expires_at": sess["expires_at"],
            "features": {"engine_auto": h.engine.runner is not None, "engine_manual": bool(s.shared_secret),
                         "dict": h.dictionary.available, "password_change": h.password.source == "db"}}


# ======================================================================= catalog
@router.get("/api/catalog")
def catalog(request: Request) -> Any:
    h = hub_of(request)
    chars = [public_character(c, h.avatars.avatar_info(c["id"])) for c in h.characters.all()]
    return {"characters": chars, "scenarios": SCENARIOS, "levels": LEVELS, "modes": MODES,
            "vendor": {"cubism_core_url": h.avatars.vendor_url()},
            "limits": {"engine_hard_limit_s": h.settings.hard_limit_s, "engine_idle_timeout_s": 900,
                       "recording_local_days": h.settings.recording_local_days}}


# ====================================================================== settings
SETTING_DEFAULTS: dict[str, Any] = {
    "character": "maple", "scenario": "free_talk", "mode": "coach", "level": "B1", "speed": 1.0,
    "view": "bubbles", "auto_translate": True, "zh_triggers_help": True, "guide_targets": True,
    "daily_goal_min": 20, "reminder_time": None, "theme": "system", "reduce_motion": False,
    "ready_notify": True, "custom_scenario_id": None,
}
_BOOL_KEYS = {"auto_translate", "zh_triggers_help", "guide_targets", "reduce_motion", "ready_notify"}
_ENUMS = {"mode": ("coach", "duplex"), "level": LEVEL_KEYS, "view": ("bubbles", "subtitles"),
          "theme": ("system", "light", "dark"), "scenario": SCENARIO_KEYS}


def _validate_setting(h: Any, key: str, value: Any) -> Any:
    bad = ApiError(400, "invalid_setting", f"设置项 {key} 的值不对", field=key)
    if key not in SETTING_DEFAULTS:
        raise ApiError(400, "invalid_setting", f"没有设置项 {key}", field=key)
    if key in _BOOL_KEYS:
        if not isinstance(value, bool):
            raise bad
        return value
    if key in _ENUMS:
        if value not in _ENUMS[key]:
            raise bad
        return value
    if key == "character":
        if value not in h.characters.ids():
            raise bad
        return value
    if key == "speed":
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not 0.7 <= value <= 1.2:
            raise bad
        return round(float(value), 2)
    if key == "daily_goal_min":
        if isinstance(value, bool) or not isinstance(value, int) or not 5 <= value <= 180:
            raise bad
        return value
    if key == "reminder_time":
        if value is None or (isinstance(value, str) and re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d", value)):
            return value
        raise bad
    if key == "custom_scenario_id":
        if value is None:
            return None
        if not isinstance(value, str) or h.db.one("SELECT 1 FROM custom_scenarios WHERE id=? AND deleted_at IS NULL",
                                                  (value,)) is None:
            raise bad
        return value
    raise bad


def _settings(h: Any) -> dict[str, Any]:
    out = dict(SETTING_DEFAULTS)
    updated = None
    for r in h.db.all("SELECT key, value_json, updated_at FROM settings"):
        if r["key"] in out:
            out[r["key"]] = loads(r["value_json"])
            updated = max(updated or "", r["updated_at"])
    return {"settings": out, "updated_at": updated}


@router.get("/api/settings")
def get_settings(request: Request) -> Any:
    return _settings(hub_of(request))


@router.put("/api/settings")
async def put_settings(request: Request) -> Any:
    h = hub_of(request)
    data = await read_json(request, 16 * 1024)

    def apply() -> dict[str, Any]:
        clean = {k: _validate_setting(h, k, v) for k, v in data.items()}
        with h.db.tx() as c:
            for k, v in clean.items():
                c.execute("INSERT INTO settings(key, value_json, updated_at) VALUES (?,?,?) ON CONFLICT(key) DO UPDATE "
                          "SET value_json=excluded.value_json, updated_at=excluded.updated_at", (k, dumps(v), now_iso()))
        return _settings(h)

    return await run_in_threadpool(apply)


# ============================================================ custom scenarios
def _scenario_json(r: Any) -> dict[str, Any]:
    return {k: r[k] for k in ("id", "title", "prompt_zh", "level", "created_at", "updated_at")}


def _scenario_fields(data: dict[str, Any], partial: bool) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key, maxlen in (("title", 40), ("prompt_zh", 500)):
        if key in data or not partial:
            v = data.get(key)
            if not isinstance(v, str) or not v.strip() or len(v.strip()) > maxlen:
                raise ApiError(400, "invalid_request", f"{key} 不能为空，最长 {maxlen} 字", field=key)
            out[key] = v.strip()
    if "level" in data:
        if data["level"] not in (*LEVEL_KEYS, None):
            raise ApiError(400, "invalid_request", "level 不对", field="level")
        out["level"] = data["level"]
    return out


@router.get("/api/scenarios/custom")
def list_scenarios(request: Request) -> Any:
    rows = hub_of(request).db.all("SELECT * FROM custom_scenarios WHERE deleted_at IS NULL ORDER BY created_at DESC")
    return {"items": [_scenario_json(r) for r in rows]}


@router.post("/api/scenarios/custom")
async def create_scenario(request: Request) -> Any:
    h = hub_of(request)
    f = _scenario_fields(await read_json(request, 8192), partial=False)

    def run() -> dict[str, Any]:
        with h.db.tx() as c:
            n = c.execute("SELECT COUNT(*) FROM custom_scenarios WHERE deleted_at IS NULL").fetchone()[0]
            if n >= 50:
                raise ApiError(409, "too_many", "自定义场景最多 50 个")
            sid, now_s = new_ulid(), now_iso()
            c.execute("INSERT INTO custom_scenarios(id, title, prompt_zh, level, created_at, updated_at) VALUES "
                      "(?,?,?,?,?,?)", (sid, f["title"], f["prompt_zh"], f.get("level"), now_s, now_s))
            return _scenario_json(c.execute("SELECT * FROM custom_scenarios WHERE id=?", (sid,)).fetchone())

    return JSONResponse(await run_in_threadpool(run), status_code=201)


@router.put("/api/scenarios/custom/{sid}")
async def update_scenario(sid: str, request: Request) -> Any:
    h = hub_of(request)
    f = _scenario_fields(await read_json(request, 8192), partial=True)

    def run() -> dict[str, Any]:
        with h.db.tx() as c:
            if c.execute("SELECT 1 FROM custom_scenarios WHERE id=? AND deleted_at IS NULL", (sid,)).fetchone() is None:
                raise ApiError(404, "not_found", "没有这个场景")
            if f:
                sets = ", ".join(f"{k}=?" for k in f)
                c.execute(f"UPDATE custom_scenarios SET {sets}, updated_at=? WHERE id=?", (*f.values(), now_iso(), sid))
            return _scenario_json(c.execute("SELECT * FROM custom_scenarios WHERE id=?", (sid,)).fetchone())

    return await run_in_threadpool(run)


@router.delete("/api/scenarios/custom/{sid}")
def delete_scenario(sid: str, request: Request) -> Any:
    h = hub_of(request)
    with h.db.tx() as c:
        n = c.execute("UPDATE custom_scenarios SET deleted_at=? WHERE id=? AND deleted_at IS NULL",
                      (now_iso(), sid)).rowcount
    if not n:
        raise ApiError(404, "not_found", "没有这个场景")
    return {"ok": True}


# ========================================================================= home
@router.get("/api/me/home")
def home(request: Request) -> Any:
    h = hub_of(request)
    tz = h.settings.tz
    due = stats.due_counts(h.db, tz)
    end = iso(local_day_end_utc(local_today(tz), tz))
    prev = h.db.one("SELECT * FROM srs_items WHERE deleted_at IS NULL AND item_type='error' AND due_at < ? "
                    "ORDER BY due_at LIMIT 1", (end,))
    recent = h.db.all("SELECT * FROM sessions WHERE deleted_at IS NULL ORDER BY started_at DESC LIMIT 3")
    pending = h.db.scalar("SELECT COUNT(*) FROM engine_runs WHERE ended_ts IS NOT NULL AND hub_saved=0 AND "
                          "outbox_checked=0 AND outbox_checks<6", default=0)
    return {
        "today": stats.today_entry(h.db, tz), "streak": stats.streak(h.db, tz), "week": stats.week(h.db, tz),
        "srs": {"due_error": due["error"], "due_vocab": due["vocab"],
                "preview": {k: prev[k] for k in ("id", "item_type", "original", "natural", "prompt_zh")} if prev else None},
        "targets": srs.pick_targets(h.db.conn(), 3),
        "recent_sessions": [_session_item(r) for r in recent],
        "pending_sync": {"sessions": pending,
                         "message": f"{pending} 次复盘待同步（已写到 Drive outbox，云端会自动补导入）" if pending else None},
    }


# ===================================================================== sessions
def _session_item(r: Any) -> dict[str, Any]:
    scores = loads(r["scores_json"], {}) or {}
    ielts = loads(r["ielts_json"], None)
    return {"id": r["id"], "character": r["character_id"], "scenario": r["scenario_key"], "custom_title": None,
            "mode": r["mode"], "level": r["level"], "started_at": r["started_at"], "date_local": r["date_local"],
            "duration_s": r["duration_s"], "words": r["word_count"], "turns": r["turn_count"], "status": r["status"],
            "error_count": r["error_count"], "overall": scores.get("overall"),
            "ielts_band": ielts.get("band") if isinstance(ielts, dict) else None,
            "pron_validated": bool(r["pron_validated"]), "has_review": bool(r["summary_zh"] or r["review_json"])}


@router.get("/api/sessions")
def list_sessions(request: Request, cursor: str | None = None, limit: int | None = None) -> Any:
    h = hub_of(request)
    n = clamp_limit(limit, 20, 100)
    cur = decode_cursor(cursor, 2)
    if cur:
        rows = h.db.all("SELECT * FROM sessions WHERE deleted_at IS NULL AND (started_at < ? OR (started_at = ? AND "
                        "id < ?)) ORDER BY started_at DESC, id DESC LIMIT ?", (cur[0], cur[0], cur[1], n + 1))
    else:
        rows = h.db.all("SELECT * FROM sessions WHERE deleted_at IS NULL ORDER BY started_at DESC, id DESC LIMIT ?",
                        (n + 1,))
    items = [_session_item(r) for r in rows[:n]]
    nxt = encode_cursor(rows[n - 1]["started_at"], rows[n - 1]["id"]) if len(rows) > n else None
    return {"items": items, "next_cursor": nxt}


def _session_row(h: Any, sid: str) -> Any:
    row = h.db.one("SELECT * FROM sessions WHERE id=? AND deleted_at IS NULL", (sid,))
    if row is None:
        raise ApiError(404, "not_found", "没有这次练习")
    return row


@router.get("/api/sessions/{sid}")
def get_session(sid: str, request: Request) -> Any:
    h = hub_of(request)
    r = _session_row(h, sid)
    review = loads(r["review_json"], {}) or {}
    turns = h.db.all("SELECT * FROM turns WHERE session_id=? ORDER BY turn_index", (sid,))
    if not review.get("transcript"):
        transcript = []
        for t in turns:
            transcript.append({"role": "user", "text": t["user_text"], "zh": None, "t": t["user_t_offset_s"],
                               "turn_index": t["turn_index"], "clip_id": t["user_clip_id"]})
            if t["ai_text"]:
                transcript.append({"role": "ai", "text": t["ai_text"], "zh": None, "t": t["ai_t_offset_s"]})
        review["transcript"] = transcript
    for key, value in (("session_id", sid), ("character", r["character_id"]), ("scenario", r["scenario_key"]),
                       ("mode", r["mode"]), ("level", r["level"]), ("started_at", r["started_at"]),
                       ("duration_s", r["duration_s"]), ("words", r["word_count"]), ("turns", r["turn_count"]),
                       ("pron_validated", bool(r["pron_validated"])), ("fluency_validated", bool(r["fluency_validated"]))):
        review.setdefault(key, value)
    # Each sentence's error card (for self-rating after shadowing); null when the sentence made no
    # card or the owner deleted it.
    items = {m["sentence_id"]: m["item_id"] for m in h.db.all(
        "SELECT m.sentence_id, m.item_id FROM session_items m JOIN srs_items i ON i.id = m.item_id "
        "WHERE m.session_id=? AND i.deleted_at IS NULL", (sid,))}
    if isinstance(review.get("sentences"), list):
        review["sentences"] = [{**s, "item_id": items.get(s.get("id")) if isinstance(s.get("id"), str) else None}
                               if isinstance(s, dict) else s for s in review["sentences"]]
    audio = {}
    for c in h.db.all("SELECT * FROM audio_clips WHERE session_id=?", (sid,)):
        audio[c["clip_id"]] = {"url": f"/api/sessions/{sid}/audio/{c['clip_id']}", "kind": c["kind"],
                               "duration_s": c["duration_s"],
                               "available": c["deleted_at"] is None and bool(c["local_path"] or c["drive_path"])}
    shadows = [{"review_id": s["review_id"], "sentence_id": s["sentence_id"], "clip_id": s["clip_id"],
                "url": f"/api/sessions/{sid}/audio/{s['clip_id']}" if s["clip_id"] else None,
                "scores": loads(s["scores_json"]), "created_at": s["created_at"]}
               for s in h.db.all("SELECT * FROM shadow_attempts WHERE session_id=? ORDER BY created_at", (sid,))]
    return {"id": sid, "status": r["status"], "source": r["source"], "review": review, "audio": audio,
            "shadows": shadows, "review_error": r["review_error"]}


@router.get("/api/sessions/{sid}/audio/{clip_id}")
def get_audio(sid: str, clip_id: str, request: Request) -> Any:
    h = hub_of(request)
    found = h.recordings.local_file(sid, clip_id)
    if found is None:
        raise ApiError(404, "not_found", "没有这段录音")
    path, mime = found
    return FileResponse(path, media_type=mime, headers={"Cache-Control": "private, max-age=31536000, immutable"})


@router.post("/api/sessions/{sid}/shadow")
async def shadow(sid: str, request: Request) -> Any:
    h = hub_of(request)
    ctype = (request.headers.get("content-type") or "").lower()
    if not ctype.startswith("multipart/form-data"):
        raise ApiError(415, "unsupported_media_type", "请用 multipart/form-data 上传")
    cl = request.headers.get("content-length")
    if cl is None or not cl.isdigit() or int(cl) > ingest.MAX_BLOB_BYTES + 64 * 1024:
        raise ApiError(413, "too_large", "录音不能超过 2 MB")
    form = await request.form(max_files=1, max_fields=4)
    try:
        meta = json.loads(str(form.get("meta") or "{}"))
    except ValueError:
        raise ApiError(400, "invalid_request", "meta 不是 JSON") from None
    upload = form.get("audio")
    audio = await upload.read() if upload is not None and hasattr(upload, "read") else None
    mime = (getattr(upload, "content_type", None) or "audio/mp4").split(";")[0].strip().lower() if audio else None
    return await run_in_threadpool(_shadow, h, sid, meta, audio, mime)


def _shadow(h: Any, sid: str, meta: Any, audio: bytes | None, mime: str | None) -> dict[str, Any]:
    if not isinstance(meta, dict) or not isinstance(meta.get("review_id"), str) or not ingest.ID_RE.match(meta["review_id"]):
        raise ApiError(400, "invalid_request", "meta.review_id 必填（ULID）")
    _session_row(h, sid)
    rid = meta["review_id"]
    prev = h.db.one("SELECT * FROM shadow_attempts WHERE review_id=?", (rid,))
    if prev is not None:
        return {"ok": True, "clip_id": prev["clip_id"], "srs": loads(prev["srs_json"], {}), "duplicate": True}
    clip_id = None
    if audio:
        if mime not in ingest.MIME_EXT:
            raise ApiError(415, "unsupported_media_type", "录音格式不支持")
        clip_id = new_ulid()
        ingest.store_blob(h.db, h.settings.audio_dir, h.settings.tz, engine_id=None, session_id=sid, clip_id=clip_id,
                          kind="shadow", data=audio, sha256=None, mime=mime)
    scores = meta.get("scores") if isinstance(meta.get("scores"), dict) else None
    answered = parse_iso(meta.get("answered_at")) or utcnow()
    sentence_id = meta.get("sentence_id") if isinstance(meta.get("sentence_id"), str) else None
    item_id = meta.get("item_id") if isinstance(meta.get("item_id"), str) else None
    with h.db.tx() as c:
        if item_id is None and sentence_id:
            row = c.execute("SELECT m.item_id FROM session_items m JOIN srs_items i ON i.id = m.item_id "
                            "WHERE m.session_id=? AND m.sentence_id=? AND i.deleted_at IS NULL",
                            (sid, sentence_id)).fetchone()
            item_id = row["item_id"] if row else None
        if item_id is None and sentence_id:
            review = loads(c.execute("SELECT review_json FROM sessions WHERE id=?", (sid,)).fetchone()[0], {}) or {}
            sent = next((s for s in review.get("sentences") or [] if isinstance(s, dict) and s.get("id") == sentence_id), None)
            if sent and sent.get("natural"):
                row = c.execute("SELECT id FROM srs_items WHERE dedupe_key=? AND deleted_at IS NULL",
                                (srs.error_key(sent["natural"]),)).fetchone()
                item_id = row["id"] if row else None
        overall = scores.get("overall") if scores else None
        validated = bool(scores and scores.get("validated") is True)
        result = {"applied": False, "item_id": item_id, "rating": None, "reason": None}
        if item_id is None:
            result["reason"] = "no_item"
        elif not validated:
            result["reason"] = "not_validated"
        elif not isinstance(overall, (int, float)) or overall < 80:
            result["reason"] = "below_threshold"
        else:
            status, _ = srs.apply_review(c, h.settings.tz, review_id=f"shadow:{rid}", item_id=item_id, rating=3,
                                         answered_at=answered, source="shadow", spoken_score=float(overall))
            result.update(applied=status == "applied", rating="good" if status == "applied" else None,
                          reason=None if status == "applied" else status)
        c.execute("INSERT INTO shadow_attempts(review_id, session_id, sentence_id, item_id, clip_id, scores_json, "
                  "srs_json, answered_at, created_at) VALUES (?,?,?,?,?,?,?,?,?)",
                  (rid, sid, sentence_id, item_id, clip_id, dumps(scores) if scores else None, dumps(result),
                   iso(answered), now_iso()))
    return {"ok": True, "clip_id": clip_id, "srs": result}


@router.delete("/api/sessions/{sid}")
def delete_session(sid: str, request: Request) -> Any:
    h = hub_of(request)
    _session_row(h, sid)
    now_s = now_iso()
    with h.db.tx() as c:
        c.execute("UPDATE sessions SET deleted_at=? WHERE id=?", (now_s, sid))
        clips = c.execute("SELECT * FROM audio_clips WHERE session_id=? AND kind IN ('user','shadow') "
                          "AND deleted_at IS NULL", (sid,)).fetchall()
        for cl in clips:
            if cl["local_path"]:
                (h.settings.audio_dir / cl["local_path"]).unlink(missing_ok=True)
            c.execute("UPDATE audio_clips SET deleted_at=?, local_path=NULL WHERE session_id=? AND clip_id=?",
                      (now_s, sid, cl["clip_id"]))
            if cl["drive_path"]:
                c.execute("INSERT OR IGNORE INTO drive_deletions(path, reason, created_at) VALUES (?,?,?)",
                          (cl["drive_path"], "session_deleted", now_s))
    return {"ok": True}


# ========================================================================== srs
def _session_meta(h: Any, ids: set[str]) -> dict[str, dict[str, Any]]:
    ids = {i for i in ids if i}
    if not ids:
        return {}
    rows = h.db.all(f"SELECT id, scenario_key, date_local FROM sessions WHERE id IN ({','.join('?' * len(ids))})",
                    tuple(ids))
    return {r["id"]: {"scenario": r["scenario_key"], "date_local": r["date_local"]} for r in rows}


def _items_json(h: Any, rows: list[Any], *, preview: bool = False) -> list[dict[str, Any]]:
    meta = _session_meta(h, {r["source_session_id"] for r in rows})
    now = utcnow()
    return [srs.item_json(r, now=now, with_preview=preview, session_meta=meta.get(r["source_session_id"]))
            for r in rows]


@router.get("/api/srs/summary")
def srs_summary(request: Request) -> Any:
    h = hub_of(request)
    tz = h.settings.tz
    due = stats.due_counts(h.db, tz)
    states = {k: 0 for k in ("new", "learning", "review", "mastered")}
    by_type = {t: dict(states) for t in ("error", "vocab")}
    for r in h.db.all("SELECT item_type, state, COUNT(*) n FROM srs_items WHERE deleted_at IS NULL GROUP BY 1, 2"):
        states[r["state"]] += r["n"]
        by_type[r["item_type"]][r["state"]] += r["n"]
    today = local_today(tz)
    t_end = iso(local_day_end_utc(today, tz))
    tm_end = iso(local_day_end_utc(today + timedelta(days=1), tz))
    tomorrow = h.db.scalar("SELECT COUNT(*) FROM srs_items WHERE deleted_at IS NULL AND due_at >= ? AND due_at < ?",
                           (t_end, tm_end), default=0)
    recent = h.db.all("SELECT * FROM srs_items WHERE deleted_at IS NULL ORDER BY created_at DESC LIMIT 5")
    return {"due": due, "est_minutes": math.ceil(due["total"] * 20 / 60), "states": states, "by_type": by_type,
            "tomorrow_due": tomorrow, "recent": _items_json(h, recent)}


@router.get("/api/srs/due")
def srs_due(request: Request, type: str = "all", limit: int | None = None) -> Any:  # noqa: A002
    h = hub_of(request)
    if type not in ("all", "error", "vocab"):
        raise ApiError(400, "invalid_request", "type 只能是 error / vocab / all")
    n = clamp_limit(limit, 50, 200)
    end = iso(local_day_end_utc(local_today(h.settings.tz), h.settings.tz))
    sql = "SELECT * FROM srs_items WHERE deleted_at IS NULL AND due_at < ?"
    args: list[Any] = [end]
    if type != "all":
        sql += " AND item_type=?"
        args.append(type)
    total = h.db.scalar(sql.replace("SELECT *", "SELECT COUNT(*)"), tuple(args), default=0)
    rows = h.db.all(sql + " ORDER BY due_at LIMIT ?", (*args, n))
    return {"items": _items_json(h, rows, preview=True), "total_due": total, "server_time": now_iso()}


@router.get("/api/srs/items")
def srs_items(request: Request, type: str | None = None, state: str | None = None, cursor: str | None = None,  # noqa: A002
              limit: int | None = None) -> Any:
    h = hub_of(request)
    n = clamp_limit(limit, 50, 200)
    sql, args = "SELECT * FROM srs_items WHERE deleted_at IS NULL", []
    if type:
        sql += " AND item_type=?"
        args.append(type)
    if state:
        sql += " AND state=?"
        args.append(state)
    cur = decode_cursor(cursor, 2)
    if cur:
        sql += " AND (created_at < ? OR (created_at = ? AND id < ?))"
        args += [cur[0], cur[0], cur[1]]
    rows = h.db.all(sql + " ORDER BY created_at DESC, id DESC LIMIT ?", (*args, n + 1))
    nxt = encode_cursor(rows[n - 1]["created_at"], rows[n - 1]["id"]) if len(rows) > n else None
    return {"items": _items_json(h, rows[:n]), "next_cursor": nxt}


@router.get("/api/srs/targets")
def srs_targets(request: Request, limit: int | None = None) -> Any:
    h = hub_of(request)
    return {"targets": srs.pick_targets(h.db.conn(), clamp_limit(limit, 3, 10))}


@router.post("/api/srs/reviews")
async def srs_reviews(request: Request) -> Any:
    h = hub_of(request)
    data = await read_json(request, 512 * 1024)
    reviews = data.get("reviews")
    if not isinstance(reviews, list) or len(reviews) > 500:
        raise ApiError(400, "invalid_request", "reviews 必须是数组，一次最多 500 条")
    return await run_in_threadpool(_apply_reviews, h, reviews)


def _apply_reviews(h: Any, reviews: list[Any]) -> dict[str, Any]:
    results, counts = [], {"applied": 0, "duplicate": 0, "rejected": 0}
    now = utcnow()
    ordered = sorted(enumerate(reviews), key=lambda x: str((x[1] or {}).get("answered_at") if isinstance(x[1], dict) else ""))
    out: dict[int, dict[str, Any]] = {}
    with h.db.tx() as c:
        for idx, r in ordered:
            rid = r.get("review_id") if isinstance(r, dict) else None
            entry: dict[str, Any] = {"review_id": rid}
            rating = srs.parse_rating(r.get("rating")) if isinstance(r, dict) else None
            answered = parse_iso(r.get("answered_at")) if isinstance(r, dict) else None
            source = (r.get("source") or "flashcard") if isinstance(r, dict) else "flashcard"
            if not isinstance(rid, str) or not ingest.ID_RE.match(rid) or rating is None or answered is None \
                    or not isinstance(r.get("item_id"), str) or source not in ("flashcard", "shadow"):
                entry.update(status="rejected", error="invalid")
            else:
                score = r.get("spoken_score")
                dur = r.get("duration_ms")
                status, item = srs.apply_review(
                    c, h.settings.tz, review_id=rid, item_id=r["item_id"], rating=rating, answered_at=answered,
                    source=source, spoken_score=float(score) if isinstance(score, (int, float)) and not isinstance(score, bool) else None,
                    duration_ms=int(dur) if isinstance(dur, int) and not isinstance(dur, bool) else None, now=now)
                entry["status"] = status
                if status == "rejected":
                    entry["error"] = "item_not_found"
                if item:
                    entry["item"] = {"id": item["id"], "state": item["state"], "due_at": item["due_at"]}
            counts[entry["status"]] += 1
            out[idx] = entry
    results = [out[i] for i in range(len(reviews))]
    return {**counts, "results": results}


@router.post("/api/vocab")
async def add_vocab(request: Request) -> Any:
    h = hub_of(request)
    data = await read_json(request, 8192)

    def run() -> tuple[int, dict[str, Any]]:
        word = (data.get("word") or "").strip() if isinstance(data.get("word"), str) else ""
        entry = h.dictionary.lookup(word) if word and h.dictionary.available else None
        if entry:
            data.setdefault("ipa", entry.get("ipa"))
            data.setdefault("pos", " ".join(entry.get("pos") or []) or None)
            data.setdefault("zh", "；".join(entry.get("zh") or [])[:300] or None)
        with h.db.tx() as c:
            item_id, existing = srs.upsert_vocab_item(c, data)
            row = c.execute("SELECT * FROM srs_items WHERE id=?", (item_id,)).fetchone()
        out = _items_json(h, [row])[0]
        if existing:
            out["existing"] = True
        return (200 if existing else 201), out

    code, body = await run_in_threadpool(run)
    return JSONResponse(body, status_code=code)


@router.delete("/api/srs/items/{item_id}")
def delete_item(item_id: str, request: Request) -> Any:
    h = hub_of(request)
    with h.db.tx() as c:
        n = c.execute("UPDATE srs_items SET deleted_at=?, updated_at=? WHERE id=? AND deleted_at IS NULL",
                      (now_iso(), now_iso(), item_id)).rowcount
    if not n:
        raise ApiError(404, "not_found", "没有这张卡")
    return {"ok": True}


# ======================================================================== stats
@router.get("/api/stats/overview")
def stats_overview(request: Request, range: str = "7d") -> Any:  # noqa: A002
    h = hub_of(request)
    return stats.overview(h.db, h.settings.tz, range)


@router.get("/api/stats/daily")
def stats_daily(request: Request, days: int = 14) -> Any:
    h = hub_of(request)
    return stats.daily(h.db, h.settings.tz, days)


@router.get("/api/stats/calendar")
def stats_calendar(request: Request, weeks: int = 18) -> Any:
    h = hub_of(request)
    return stats.calendar(h.db, h.settings.tz, weeks)


@router.get("/api/stats/errors")
def stats_errors(request: Request, weeks: int = 8) -> Any:
    h = hub_of(request)
    return stats.errors(h.db, h.settings.tz, weeks)


@router.get("/api/stats/cefr")
def stats_cefr(request: Request) -> Any:
    return stats.cefr(hub_of(request).db)


@router.get("/api/stats/fluency")
def stats_fluency(request: Request, weeks: int = 8) -> Any:
    h = hub_of(request)
    return stats.fluency(h.db, h.settings.tz, weeks)


# ===================================================================== dictionary
@router.get("/api/dict/{word}")
def dict_lookup(word: str, request: Request) -> Any:
    h = hub_of(request)
    if not h.dictionary.available:
        raise ApiError(503, "dict_unavailable", "离线词典还没导入")
    entry = h.dictionary.lookup(word)
    if entry is None:
        raise ApiError(404, "not_found", "词典里没有这个词")
    w = entry["word"].lower()
    examples = []
    if re.fullmatch(r"[a-z][a-z' -]{0,40}", w):
        pat = re.compile(r"\b" + re.escape(w) + r"\b", re.I)
        for r in h.db.all("SELECT session_id, user_text FROM turns WHERE user_text LIKE ? ORDER BY created_at DESC LIMIT 30",
                          (f"%{w}%",)):
            if pat.search(r["user_text"] or ""):
                examples.append({"en": r["user_text"][:300], "session_id": r["session_id"]})
                if len(examples) >= 3:
                    break
    item = h.db.one("SELECT id FROM srs_items WHERE dedupe_key=? AND deleted_at IS NULL", (srs.vocab_key(entry["word"]),))
    entry.update(examples=examples, in_vocab=item is not None, vocab_item_id=item["id"] if item else None)
    return JSONResponse(entry, headers={"Cache-Control": "private, max-age=86400"})


# ========================================================== export / recordings / sync
@router.get("/api/export")
def export(request: Request) -> Any:
    h = hub_of(request)
    def rows(sql: str) -> list[dict[str, Any]]:
        return [dict(r) for r in h.db.all(sql)]
    data = {
        "exported_at": now_iso(), "schema_version": h.db.kv_get("schema_version"),
        "settings": _settings(h)["settings"],
        "custom_scenarios": rows("SELECT * FROM custom_scenarios WHERE deleted_at IS NULL"),
        "sessions": [{**{k: v for k, v in s.items() if not k.endswith("_json") and k != "stats_counted_json"},
                      "review": loads(s.get("review_json"))}
                     for s in rows("SELECT * FROM sessions WHERE deleted_at IS NULL ORDER BY started_at")],
        "turns": rows("SELECT t.* FROM turns t JOIN sessions s ON s.id=t.session_id WHERE s.deleted_at IS NULL"),
        "srs_items": rows("SELECT * FROM srs_items WHERE deleted_at IS NULL"),
        "srs_review_logs": rows("SELECT * FROM srs_review_logs"),
        "daily_stats": rows("SELECT * FROM daily_stats ORDER BY date_local"),
    }
    name = f"oral-coach-export-{local_today(h.settings.tz).strftime('%Y%m%d')}.json"
    return Response(json.dumps(data, ensure_ascii=False, indent=1), media_type="application/json",
                    headers={"Content-Disposition": f'attachment; filename="{name}"'})


@router.get("/api/recordings/usage")
def recordings_usage(request: Request) -> Any:
    return hub_of(request).recordings.usage()


@router.delete("/api/recordings")
def delete_recordings(request: Request, before: str | None = None) -> Any:
    h = hub_of(request)
    if before is not None:
        try:
            date.fromisoformat(before)
        except ValueError:
            raise ApiError(400, "invalid_request", "before 必须是 YYYY-MM-DD") from None
    result = h.recordings.delete_owner_recordings(before)
    h.engine._bg(h.recordings.process_drive_deletions)
    return result


@router.get("/api/sync")
def sync_status(request: Request) -> Any:
    h = hub_of(request)
    pending = h.db.scalar("SELECT COUNT(*) FROM engine_runs WHERE ended_ts IS NOT NULL AND hub_saved=0 AND "
                          "outbox_checked=0", default=0)
    last_import = h.db.scalar("SELECT MAX(imported_at) FROM outbox_imports WHERE status='imported'")
    return {"outbox": {"last_scan_at": h.db.kv_get("last_outbox_scan_at"), "last_imported_at": last_import,
                       "pending_runs": pending},
            "partial_sessions": h.db.scalar("SELECT COUNT(*) FROM sessions WHERE status='partial' AND deleted_at IS NULL",
                                            default=0),
            "backup": {"last_ok_at": h.db.kv_get("last_backup_at")}}


@router.post("/api/sync/outbox")
async def sync_outbox(request: Request) -> Any:
    h = hub_of(request)
    await read_json(request, 1024)

    def scan_all() -> None:
        h.outbox.scan_manual()
        for r in h.db.all("SELECT engine_id FROM engine_runs WHERE ended_ts IS NOT NULL AND hub_saved=0 AND "
                          "outbox_checked=0 ORDER BY ended_ts DESC LIMIT 5"):
            h.outbox.scan_run(r["engine_id"])

    h.engine._bg(scan_all)
    return JSONResponse({"ok": True, "queued": True}, status_code=202)
