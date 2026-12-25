"""Engine → hub data path (docs/protocol.md §4.4–4.6, docs/schema.md §3): turns, audio blobs, sessions.

Everything that touches several tables runs in one ``BEGIN IMMEDIATE`` transaction: session
row + turns + SRS enqueue + call-target reviews + daily stats. Daily stats are counted once
per session (``stats_counted_json`` holds the contribution so an upgrade can undo it).
"""

from __future__ import annotations

import os
import re
import sqlite3
import tempfile
from collections import Counter
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from oral_hub import srs
from oral_hub.db import Database
from oral_hub.util import ApiError, dumps, iso, loads, local_date, now_iso, parse_iso, sha256_hex, utcnow, word_count

ID_RE = re.compile(r"^[0-9A-Za-z_-]{1,64}$")
MAX_BLOB_BYTES = 2 * 1024 * 1024
CLIP_KINDS = ("user", "native")
MIME_EXT = {"audio/mp4": ".m4a", "audio/m4a": ".m4a", "audio/x-m4a": ".m4a", "audio/aac": ".m4a",
            "audio/webm": ".webm", "audio/ogg": ".ogg", "audio/wav": ".wav", "audio/mpeg": ".mp3"}


def check_id(value: Any, name: str) -> str:
    if not isinstance(value, str) or not ID_RE.match(value):
        raise ApiError(400, "invalid_request", f"{name} 格式不对")
    return value


def _num(value: Any) -> float | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def ensure_session(conn: sqlite3.Connection, session_id: str, engine_id: str | None, tz: ZoneInfo,
                   now_s: str | None = None) -> sqlite3.Row:
    now_s = now_s or now_iso()
    row = conn.execute("SELECT * FROM sessions WHERE id=?", (session_id,)).fetchone()
    if row is not None:
        return row
    conn.execute(
        "INSERT INTO sessions(id, engine_id, status, source, started_at, date_local, created_at, updated_at) "
        "VALUES (?,?,?,?,?,?,?,?)",
        (session_id, engine_id, "partial", "hub", now_s, local_date(parse_iso(now_s), tz), now_s, now_s),
    )
    return conn.execute("SELECT * FROM sessions WHERE id=?", (session_id,)).fetchone()


# ------------------------------------------------------------------------ turns
def upsert_turn(conn: sqlite3.Connection, sid: str, t: dict[str, Any], now_s: str, *, source: str) -> bool:
    """Insert or overwrite one turn (docs/protocol.md §4.4 shape). False if the entry is malformed."""
    idx = t.get("turn_index")
    if not isinstance(idx, int) or isinstance(idx, bool) or not (0 <= idx < 100000):
        return False
    user = t.get("user") if isinstance(t.get("user"), dict) else {}
    ai = t.get("ai") if isinstance(t.get("ai"), dict) else {}
    clip = user.get("clip_id")
    conn.execute(
        "INSERT INTO turns(session_id, turn_index, user_text, user_t_offset_s, user_audio_seconds, user_clip_id, "
        "assessment_json, ai_text, ai_t_offset_s, ai_interrupted, silent_note_count, source, created_at, updated_at) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(session_id, turn_index) DO UPDATE SET "
        "user_text=excluded.user_text, user_t_offset_s=excluded.user_t_offset_s, "
        "user_audio_seconds=excluded.user_audio_seconds, user_clip_id=COALESCE(excluded.user_clip_id, user_clip_id), "
        "assessment_json=COALESCE(excluded.assessment_json, assessment_json), ai_text=excluded.ai_text, "
        "ai_t_offset_s=excluded.ai_t_offset_s, ai_interrupted=excluded.ai_interrupted, "
        "silent_note_count=excluded.silent_note_count, source=excluded.source, updated_at=excluded.updated_at",
        (sid, idx, str(user.get("text") or "")[:5000], _num(user.get("t_offset_s")), _num(user.get("audio_seconds")),
         clip if isinstance(clip, str) and ID_RE.match(clip) else None,
         dumps(user["assessment"]) if isinstance(user.get("assessment"), dict) else None,
         str(ai.get("text") or "")[:5000] or None, _num(ai.get("t_offset_s")), int(bool(ai.get("interrupted"))),
         int(t.get("silent_note_count") or 0), source, now_s, now_s),
    )
    return True


def ingest_turn(db: Database, tz: ZoneInfo, engine_id: str | None, body: dict[str, Any]) -> dict[str, Any]:
    sid = check_id(body.get("session_id"), "session_id")
    idx = body.get("turn_index")
    if not isinstance(idx, int) or isinstance(idx, bool) or not (0 <= idx < 100000):
        raise ApiError(400, "invalid_request", "turn_index 必须是非负整数")
    now_s = now_iso()
    with db.tx() as c:
        sess = ensure_session(c, sid, engine_id, tz, now_s)
        if sess["status"] == "finalized":
            return {"ok": True, "duplicate": True}
        existing = c.execute("SELECT 1 FROM turns WHERE session_id=? AND turn_index=?", (sid, idx)).fetchone()
        upsert_turn(c, sid, body, now_s, source="turn")
        n = c.execute("SELECT COUNT(*) FROM turns WHERE session_id=?", (sid,)).fetchone()[0]
        c.execute("UPDATE sessions SET turn_count=?, updated_at=? WHERE id=?", (n, now_s, sid))
    return {"ok": True, "duplicate": existing is not None}


# ------------------------------------------------------------------------ blobs
def clip_file(audio_dir: Path, session_id: str, clip_id: str, mime: str) -> Path:
    return audio_dir / session_id / (clip_id + MIME_EXT.get(mime, ".bin"))


def store_blob(
    db: Database,
    audio_dir: Path,
    tz: ZoneInfo,
    *,
    engine_id: str | None,
    session_id: str,
    clip_id: str,
    kind: str,
    data: bytes,
    sha256: str | None,
    turn_index: int | None = None,
    duration_s: float | None = None,
    mime: str = "audio/mp4",
) -> dict[str, Any]:
    check_id(session_id, "session_id")
    check_id(clip_id, "clip_id")
    if kind not in ("user", "native", "shadow"):
        raise ApiError(400, "invalid_request", "kind 只能是 user 或 native")
    if len(data) > MAX_BLOB_BYTES:
        raise ApiError(413, "too_large", "单个音频不能超过 2 MB")
    if not data:
        raise ApiError(400, "invalid_request", "音频为空")
    digest = sha256_hex(data)
    if sha256 is not None and sha256.strip().lower() != digest:
        raise ApiError(400, "sha256_mismatch", "音频哈希对不上，请重传")
    path = clip_file(audio_dir, session_id, clip_id, mime)
    path.parent.mkdir(parents=True, exist_ok=True)
    fh = tempfile.NamedTemporaryFile(dir=path.parent, suffix=".part", delete=False)
    tmp = Path(fh.name)
    try:
        with fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        now_s = now_iso()
        with db.tx() as c:
            existing = c.execute("SELECT sha256 FROM audio_clips WHERE session_id=? AND clip_id=?",
                                 (session_id, clip_id)).fetchone()
            if existing is not None:
                if existing["sha256"] == digest:
                    return {"ok": True, "duplicate": True}
                raise ApiError(409, "clip_conflict", "同一个 clip_id 已经存了不同的音频")
            ensure_session(c, session_id, engine_id, tz, now_s)
            c.execute(
                "INSERT INTO audio_clips(session_id, clip_id, kind, turn_index, mime, local_path, size_bytes, duration_s, "
                "sha256, created_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
                (session_id, clip_id, kind, turn_index, mime, str(path.relative_to(audio_dir)), len(data),
                 duration_s, digest, now_s),
            )
            os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)
    return {"ok": True, "duplicate": False}


# ---------------------------------------------------------------------- session
def _contribution(review: dict[str, Any], sess: dict[str, Any], turns: list[sqlite3.Row], tz: ZoneInfo,
                  now: datetime) -> dict[str, Any]:
    started = parse_iso(review.get("started_at")) or parse_iso(sess.get("started_at")) or now
    ended = parse_iso(review.get("ended_at")) or parse_iso(sess.get("ended_at"))
    duration = _num(review.get("duration_s"))
    if duration is None and ended is not None:
        duration = max(0.0, (ended - started).total_seconds())
    if duration is None:
        offs = [t["ai_t_offset_s"] or t["user_t_offset_s"] or 0 for t in turns]
        duration = float(max(offs)) if offs else 0.0
    words = review.get("words")
    if not isinstance(words, int) or isinstance(words, bool):
        words = sum(word_count(t["user_text"]) for t in turns)
    errors: Counter[str] = Counter()
    for s in review.get("sentences") or []:
        if isinstance(s, dict):
            for cat in s.get("categories") or []:
                if isinstance(cat, str):
                    errors[cat if cat in srs.CATEGORIES else "other"] += 1
    return {"date_local": local_date(started, tz), "duration_s": round(float(duration), 1), "word_count": int(words),
            "sessions": 1, "errors": dict(errors)}


def _add_stats(conn: sqlite3.Connection, contrib: dict[str, Any], sign: int) -> None:
    day = contrib["date_local"]
    row = conn.execute("SELECT * FROM daily_stats WHERE date_local=?", (day,)).fetchone()
    now_s = now_iso()
    if row is None:
        conn.execute("INSERT INTO daily_stats(date_local, updated_at) VALUES (?,?)", (day, now_s))
        row = conn.execute("SELECT * FROM daily_stats WHERE date_local=?", (day,)).fetchone()
    errs = loads(row["error_counts_json"], {}) or {}
    for k, v in (contrib.get("errors") or {}).items():
        errs[k] = max(0, int(errs.get(k, 0)) + sign * int(v))
    errs = {k: v for k, v in errs.items() if v}
    conn.execute(
        "UPDATE daily_stats SET duration_s=MAX(0, duration_s+?), word_count=MAX(0, word_count+?), "
        "session_count=MAX(0, session_count+?), error_counts_json=?, updated_at=? WHERE date_local=?",
        (sign * contrib["duration_s"], sign * contrib["word_count"], sign * contrib["sessions"], dumps(errs), now_s, day),
    )


def recount_stats(conn: sqlite3.Connection, session_id: str, contrib: dict[str, Any]) -> None:
    old = loads(conn.execute("SELECT stats_counted_json FROM sessions WHERE id=?", (session_id,)).fetchone()[0])
    if old:
        _add_stats(conn, old, -1)
    _add_stats(conn, contrib, +1)
    conn.execute("UPDATE sessions SET stats_counted_json=? WHERE id=?", (dumps(contrib), session_id))


def _transcript_turns(conn: sqlite3.Connection, sid: str, transcript: list[Any], now_s: str) -> None:
    """Fill ``turns`` from ``review.transcript`` without clobbering what ingest/turn stored."""
    current: int | None = None
    for entry in transcript:
        if not isinstance(entry, dict):
            continue
        role = entry.get("role")
        if role == "user" and isinstance(entry.get("turn_index"), int):
            current = entry["turn_index"]
            clip = entry.get("clip_id") if isinstance(entry.get("clip_id"), str) else None
            conn.execute(
                "INSERT INTO turns(session_id, turn_index, user_text, user_t_offset_s, user_clip_id, source, created_at, "
                "updated_at) VALUES (?,?,?,?,?,?,?,?) ON CONFLICT(session_id, turn_index) DO UPDATE SET "
                "user_text=CASE WHEN user_text='' THEN excluded.user_text ELSE user_text END, "
                "user_clip_id=COALESCE(user_clip_id, excluded.user_clip_id), updated_at=excluded.updated_at",
                (sid, current, str(entry.get("text") or "")[:5000], _num(entry.get("t")), clip, "session", now_s, now_s),
            )
        elif role in ("ai", "assistant") and current is not None:
            conn.execute(
                "UPDATE turns SET ai_text=COALESCE(ai_text, ?), ai_t_offset_s=COALESCE(ai_t_offset_s, ?) "
                "WHERE session_id=? AND turn_index=?",
                (str(entry.get("text") or "")[:5000], _num(entry.get("t")), sid, current),
            )


def ingest_session(
    db: Database,
    tz: ZoneInfo,
    engine_id: str | None,
    body: dict[str, Any],
    *,
    source: str = "hub",
    allow_missing_clips: bool = False,
    now: datetime | None = None,
) -> dict[str, Any]:
    now = now or utcnow()
    now_s = iso(now)
    sid = check_id(body.get("session_id"), "session_id")
    status = body.get("status") or "finalized"
    if status not in ("finalized", "partial"):
        raise ApiError(400, "invalid_request", "status 只能是 finalized 或 partial")
    review = body.get("review") if isinstance(body.get("review"), dict) else {}
    if review.get("session_id") not in (None, sid):
        raise ApiError(400, "invalid_request", "review.session_id 和 session_id 不一致")
    clips = [c for c in (body.get("clips") or []) if isinstance(c, str)]
    with db.tx() as c:
        sess = c.execute("SELECT * FROM sessions WHERE id=?", (sid,)).fetchone()
        if sess is not None and sess["status"] == "finalized":
            return {"ok": True, "duplicate": True}
        if clips and not allow_missing_clips:
            have = {r[0] for r in c.execute("SELECT clip_id FROM audio_clips WHERE session_id=?", (sid,))}
            missing = [x for x in clips if x not in have]
            if missing:
                raise ApiError(409, "missing_clips", f"还有 {len(missing)} 段音频没收到", missing=missing)
        sess = dict(ensure_session(c, sid, engine_id or review.get("engine_id"), tz, now_s))
        for t in body.get("turns") or []:  # final values from the engine's WAL (docs/protocol.md §4.6)
            if isinstance(t, dict):
                upsert_turn(c, sid, t, now_s, source="session")
        _transcript_turns(c, sid, review.get("transcript") or [], now_s)
        turns = c.execute("SELECT * FROM turns WHERE session_id=? ORDER BY turn_index", (sid,)).fetchall()
        contrib = _contribution(review, sess, turns, tz, now)
        sentences = [s for s in (review.get("sentences") or []) if isinstance(s, dict)]
        started = parse_iso(review.get("started_at")) or parse_iso(sess["started_at"]) or now
        scores = review.get("scores") if isinstance(review.get("scores"), dict) else None
        c.execute(
            "UPDATE sessions SET engine_id=COALESCE(engine_id, ?), mode=?, character_id=?, scenario_key=?, level=?, "
            "started_at=?, ended_at=?, date_local=?, duration_s=?, word_count=?, turn_count=?, status=?, source=?, "
            "scores_json=?, fluency_json=?, ielts_json=?, targets_json=?, tips_json=?, summary_zh=?, review_json=?, "
            "legacy_markdown=?, review_error=?, pron_validated=?, fluency_validated=?, error_count=?, "
            "error_counts_json=?, updated_at=?, finalized_at=? WHERE id=?",
            (engine_id or review.get("engine_id"), review.get("mode") or sess.get("mode"),
             review.get("character") or sess.get("character_id"), review.get("scenario") or sess.get("scenario_key"),
             review.get("level") or sess.get("level"), iso(started),
             iso(parse_iso(review.get("ended_at"))) or sess.get("ended_at") or now_s,
             contrib["date_local"], contrib["duration_s"], contrib["word_count"],
             review.get("turns") if isinstance(review.get("turns"), int) else len(turns),
             status, source, dumps(scores) if scores else None,
             dumps(review["fluency"]) if isinstance(review.get("fluency"), dict) else None,
             dumps(review["ielts"]) if isinstance(review.get("ielts"), dict) else None,
             dumps(review["targets"]) if isinstance(review.get("targets"), list) else None,
             dumps(review["tips_zh"]) if isinstance(review.get("tips_zh"), list) else None,
             review.get("summary_zh") or None, dumps(review) if review else None,
             review.get("legacy_markdown") or None, body.get("review_error") or review.get("review_error") or None,
             int(bool(review.get("pron_validated"))), int(bool(review.get("fluency_validated"))),
             len(sentences), dumps(contrib["errors"]), now_s, now_s if status == "finalized" else None, sid),
        )
        added = 0
        for s in sentences:
            item_id = srs.upsert_error_item(c, s, session_id=sid, now_s=now_s)
            if item_id:
                added += 1
                if isinstance(s.get("id"), str) and s["id"]:
                    # review.sentences[].item_id in GET /api/sessions/{id} (docs/schema.md §4)
                    c.execute("INSERT INTO session_items(session_id, sentence_id, item_id, created_at) VALUES (?,?,?,?) "
                              "ON CONFLICT(session_id, sentence_id) DO UPDATE SET item_id=excluded.item_id",
                              (sid, s["id"][:64], item_id, now_s))
        for t in review.get("targets") or []:
            if not (isinstance(t, dict) and t.get("used")):
                continue
            item = None
            if isinstance(t.get("item_id"), str):
                item = c.execute("SELECT id FROM srs_items WHERE id=? AND deleted_at IS NULL", (t["item_id"],)).fetchone()
            if item is None and isinstance(t.get("expression"), str):
                item = c.execute(
                    "SELECT id FROM srs_items WHERE deleted_at IS NULL AND (expression=? OR natural=? OR word=?) LIMIT 1",
                    (t["expression"], t["expression"], t["expression"])).fetchone()
            if item is None:
                continue
            at = parse_iso(review.get("ended_at")) or now
            result, _ = srs.apply_review(c, tz, review_id=f"call:{sid}:{item['id']}", item_id=item["id"], rating=3,
                                         answered_at=at, source="call_target", now=now)
            if result == "applied":
                c.execute("UPDATE srs_items SET used_in_call_count=used_in_call_count+1 WHERE id=?", (item["id"],))
        recount_stats(c, sid, contrib)
    return {"ok": True, "duplicate": False, "status": status, "srs_items": added}


def close_stale_partials(db: Database, tz: ZoneInfo, *, now: datetime | None = None,
                         idle: timedelta = timedelta(minutes=10)) -> int:
    """Count partial sessions whose engine is gone (or that went quiet) into daily stats once."""
    now = now or utcnow()
    cutoff = iso(now - idle)
    rows = db.all(
        "SELECT s.id FROM sessions s LEFT JOIN engine_runs r ON r.engine_id = s.engine_id "
        "WHERE s.status='partial' AND s.stats_counted_json IS NULL AND s.deleted_at IS NULL AND s.updated_at < ? "
        "AND (r.engine_id IS NULL OR r.ended_ts IS NOT NULL OR s.updated_at < ?)",
        (cutoff, iso(now - timedelta(hours=3))),
    )
    n = 0
    for row in rows:
        with db.tx() as c:
            sess = c.execute("SELECT * FROM sessions WHERE id=?", (row["id"],)).fetchone()
            if sess is None or sess["status"] != "partial" or sess["stats_counted_json"] is not None:
                continue
            turns = c.execute("SELECT * FROM turns WHERE session_id=?", (row["id"],)).fetchall()
            if not turns:
                c.execute("UPDATE sessions SET stats_counted_json=? WHERE id=?", (dumps({"date_local": sess["date_local"],
                          "duration_s": 0, "word_count": 0, "sessions": 0, "errors": {}}), row["id"]))
                continue
            contrib = _contribution({}, dict(sess), turns, tz, now)
            c.execute("UPDATE sessions SET source='partial_close', duration_s=?, word_count=?, turn_count=?, "
                      "date_local=?, updated_at=? WHERE id=?",
                      (contrib["duration_s"], contrib["word_count"], len(turns), contrib["date_local"], iso(now), row["id"]))
            recount_stats(c, row["id"], contrib)
            n += 1
    return n
