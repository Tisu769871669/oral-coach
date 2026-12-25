"""Spaced repetition on py-fsrs (MIT): card state per srs_items row, idempotent review log.

Fuzzing is off, so replaying a card's logs in ``answered_at`` order is deterministic: that is
how late / out-of-order offline reviews are merged (docs/schema.md §4).
"""

from __future__ import annotations

import re
import sqlite3
from datetime import datetime, timedelta
from typing import Any, Iterable
from zoneinfo import ZoneInfo

from fsrs import Card, Rating, Scheduler, State

from oral_hub.util import ApiError, dumps, iso, loads, local_date, new_ulid, now_iso, parse_iso, utcnow

SCHEDULER = Scheduler(
    desired_retention=0.9,
    learning_steps=(timedelta(minutes=1), timedelta(minutes=10)),
    relearning_steps=(timedelta(minutes=10),),
    enable_fuzzing=False,
)
RATINGS = {"again": 1, "hard": 2, "good": 3, "easy": 4}
RATING_NAMES = {v: k for k, v in RATINGS.items()}
SOURCES = ("flashcard", "shadow", "call_target")
MASTERED_STABILITY_DAYS = 21.0
CATEGORIES = ("tense", "article", "collocation", "chinglish", "preposition", "agreement",
              "word_order", "fluency", "other")


def parse_rating(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int) and 1 <= value <= 4:
        return value
    if isinstance(value, str):
        v = value.strip().lower()
        if v in RATINGS:
            return RATINGS[v]
        if v.isdigit() and 1 <= int(v) <= 4:
            return int(v)
    return None


def normalize_sentence(text: str) -> str:
    t = re.sub(r"\s+", " ", (text or "").strip().lower())
    return t.strip(" .,!?;:\"'“”‘’")


def error_key(natural: str) -> str:
    return "e:" + normalize_sentence(natural)


def vocab_key(word: str) -> str:
    return "v:" + re.sub(r"\s+", " ", (word or "").strip().lower())


# ------------------------------------------------------------------------ cards
def _initial_card(created_at: datetime) -> Card:
    return Card(card_id=1, state=State.Learning, step=0, due=created_at)


def card_from_row(row: sqlite3.Row | dict[str, Any]) -> Card:
    if not row["reps"]:
        return _initial_card(parse_iso(row["created_at"]) or utcnow())
    return Card(
        card_id=1,
        state=State(int(row["fsrs_state"])),
        step=row["fsrs_step"],
        stability=row["stability"],
        difficulty=row["difficulty"],
        due=parse_iso(row["due_at"]),
        last_review=parse_iso(row["last_reviewed_at"]),
    )


def display_state(reps: int, card: Card) -> str:
    if reps == 0:
        return "new"
    if card.state in (State.Learning, State.Relearning):
        return "learning"
    if (card.stability or 0) >= MASTERED_STABILITY_DAYS:
        return "mastered"
    return "review"


def _card_columns(card: Card, reps: int, lapses: int, reviewed_at: datetime | None) -> dict[str, Any]:
    due = card.due
    interval = 0.0
    if reviewed_at is not None:
        interval = max(0.0, (due - reviewed_at).total_seconds() / 86400.0)
    return {
        "fsrs_state": int(card.state.value),
        "fsrs_step": card.step,
        "stability": card.stability,
        "difficulty": card.difficulty,
        "due_at": iso(due),
        "interval_days": round(interval, 4),
        "reps": reps,
        "lapses": lapses,
        "last_reviewed_at": iso(reviewed_at) if reviewed_at else None,
        "state": display_state(reps, card),
    }


def review_once(card: Card, rating: int, at: datetime, reps: int, lapses: int) -> tuple[Card, int, int]:
    was_review = card.state == State.Review
    new_card, _ = SCHEDULER.review_card(card, Rating(rating), review_datetime=at)
    return new_card, reps + 1, lapses + (1 if (rating == 1 and was_review) else 0)


def replay(created_at: datetime, logs: Iterable[tuple[int, datetime]]) -> dict[str, Any]:
    card, reps, lapses, last = _initial_card(created_at), 0, 0, None
    for rating, at in sorted(logs, key=lambda x: x[1]):
        card, reps, lapses = review_once(card, rating, at, reps, lapses)
        last = at
    return _card_columns(card, reps, lapses, last)


def preview(row: sqlite3.Row | dict[str, Any], now: datetime | None = None) -> dict[str, int]:
    now = now or utcnow()
    card = card_from_row(row)
    out = {}
    for name, value in RATINGS.items():
        nxt, _ = SCHEDULER.review_card(card, Rating(value), review_datetime=now)
        out[name] = max(0, int((nxt.due - now).total_seconds()))
    return out


def _update_item(conn: sqlite3.Connection, item_id: str, cols: dict[str, Any]) -> None:
    sets = ", ".join(f"{k}=?" for k in cols) + ", updated_at=?"
    conn.execute(f"UPDATE srs_items SET {sets} WHERE id=?", (*cols.values(), now_iso(), item_id))


def apply_review(
    conn: sqlite3.Connection,
    tz: ZoneInfo,
    *,
    review_id: str,
    item_id: str,
    rating: int,
    answered_at: datetime,
    source: str = "flashcard",
    spoken_score: float | None = None,
    duration_ms: int | None = None,
    now: datetime | None = None,
) -> tuple[str, dict[str, Any] | None]:
    """Inside a transaction. Returns ``("applied"|"duplicate"|"rejected", item_row_or_None)``."""
    now = now or utcnow()
    if conn.execute("SELECT 1 FROM srs_review_logs WHERE review_id=?", (review_id,)).fetchone():
        return "duplicate", None
    item = conn.execute("SELECT * FROM srs_items WHERE id=? AND deleted_at IS NULL", (item_id,)).fetchone()
    if item is None:
        return "rejected", None
    if answered_at > now + timedelta(minutes=10):
        answered_at = now
    created = parse_iso(item["created_at"]) or now
    if answered_at < created:
        answered_at = created
    conn.execute(
        "INSERT INTO srs_review_logs(review_id, item_id, rating, spoken_score, source, answered_at, synced_at, "
        "duration_ms, date_local) VALUES (?,?,?,?,?,?,?,?,?)",
        (review_id, item_id, rating, spoken_score, source, iso(answered_at), iso(now), duration_ms,
         local_date(answered_at, tz)),
    )
    last = parse_iso(item["last_reviewed_at"])
    if last is not None and answered_at < last:
        logs = [(r["rating"], parse_iso(r["answered_at"])) for r in conn.execute(
            "SELECT rating, answered_at FROM srs_review_logs WHERE item_id=?", (item_id,))]
        cols = replay(created, logs)  # type: ignore[arg-type]
    else:
        card, reps, lapses = review_once(card_from_row(item), rating, answered_at, item["reps"], item["lapses"])
        cols = _card_columns(card, reps, lapses, answered_at)
    _update_item(conn, item_id, cols)
    day = local_date(answered_at, tz)
    conn.execute(
        "INSERT INTO daily_stats(date_local, reviews_done, updated_at) VALUES (?,1,?) "
        "ON CONFLICT(date_local) DO UPDATE SET reviews_done=reviews_done+1, updated_at=excluded.updated_at",
        (day, now_iso()),
    )
    return "applied", dict(conn.execute("SELECT * FROM srs_items WHERE id=?", (item_id,)).fetchone())


# ------------------------------------------------------------------ item upsert
def upsert_error_item(conn: sqlite3.Connection, sentence: dict[str, Any], *, session_id: str,
                      now_s: str | None = None) -> str | None:
    natural = (sentence.get("natural") or "").strip()
    original = (sentence.get("original") or "").strip()
    if not natural or normalize_sentence(natural) == normalize_sentence(original):
        return None
    now_s = now_s or now_iso()
    key = error_key(natural)
    cats = [c for c in (sentence.get("categories") or []) if isinstance(c, str)]
    row = conn.execute("SELECT id, prompt_zh, native_clip_id, deleted_at FROM srs_items WHERE dedupe_key=?",
                       (key,)).fetchone()
    native = sentence.get("native_audio") if isinstance(sentence.get("native_audio"), str) else None
    if row is not None:
        if row["deleted_at"] is not None:
            return None  # the owner deleted this card: do not resurrect it
        conn.execute(
            "UPDATE srs_items SET source_session_id=?, source_sentence_id=?, original=COALESCE(?, original), "
            "prompt_zh=COALESCE(prompt_zh, ?), native_clip_id=CASE WHEN ? IS NOT NULL THEN ? ELSE native_clip_id END, "
            "categories_json=?, explanation_zh=COALESCE(?, explanation_zh), updated_at=? WHERE id=?",
            (session_id, sentence.get("id"), original or None, sentence.get("prompt_zh"), native, native,
             dumps(cats), sentence.get("explanation_zh"), now_s, row["id"]),
        )
        return row["id"]
    item_id = new_ulid()
    conn.execute(
        "INSERT INTO srs_items(id, item_type, dedupe_key, source_session_id, source_sentence_id, source, original, "
        "natural, prompt_zh, categories_json, explanation_zh, native_clip_id, state, fsrs_state, due_at, created_at, "
        "updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (item_id, "error", key, session_id, sentence.get("id"), "review", original, natural,
         sentence.get("prompt_zh"), dumps(cats), sentence.get("explanation_zh"), native, "new", 1, now_s, now_s,
         now_s),
    )
    return item_id


def upsert_vocab_item(conn: sqlite3.Connection, data: dict[str, Any], now_s: str | None = None) -> tuple[str, bool]:
    """Returns ``(item_id, existing)``."""
    word = (data.get("word") or "").strip()
    if not word or len(word) > 80:
        raise ApiError(400, "invalid_request", "word 不能为空，最长 80 字")
    now_s = now_s or now_iso()
    key = vocab_key(word)
    row = conn.execute("SELECT id, deleted_at FROM srs_items WHERE dedupe_key=?", (key,)).fetchone()
    if row is not None and row["deleted_at"] is None:
        return row["id"], True
    fields = {k: (str(data[k])[:500] if data.get(k) is not None else None)
              for k in ("ipa", "pos", "zh", "example_en", "example_zh")}
    if row is not None:
        # Keep the tombstone and review IDs so queued offline retries cannot
        # advance the new schedule or increment daily statistics twice.
        conn.execute("UPDATE srs_items SET dedupe_key=? WHERE id=?",
                     ("deleted:" + row["id"], row["id"]))
    item_id = new_ulid()
    conn.execute(
        "INSERT INTO srs_items(id, item_type, dedupe_key, source_session_id, source, word, ipa, pos, zh, example_en, "
        "example_zh, state, fsrs_state, due_at, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (item_id, "vocab", key, data.get("source_session_id"), data.get("source") or "manual", word,
         *fields.values(), "new", 1, now_s, now_s, now_s),
    )
    return item_id, False


# ---------------------------------------------------------------------- output
def item_json(row: sqlite3.Row | dict[str, Any], *, now: datetime | None = None,
              with_preview: bool = False, session_meta: dict[str, Any] | None = None) -> dict[str, Any]:
    r = dict(row)
    native_url = None
    if r.get("native_clip_id") and r.get("source_session_id"):
        native_url = f"/api/sessions/{r['source_session_id']}/audio/{r['native_clip_id']}"
    out = {
        "id": r["id"], "item_type": r["item_type"],
        "prompt_zh": r.get("prompt_zh"), "original": r.get("original"), "natural": r.get("natural"),
        "expression": r.get("expression"), "categories": loads(r.get("categories_json"), []),
        "explanation_zh": r.get("explanation_zh"), "native_audio_url": native_url,
        "word": r.get("word"), "ipa": r.get("ipa"), "pos": r.get("pos"), "zh": r.get("zh"),
        "example_en": r.get("example_en"), "example_zh": r.get("example_zh"),
        "source": {"session_id": r.get("source_session_id"), "kind": r.get("source"), **(session_meta or {})},
        "state": r["state"], "due_at": r["due_at"], "reps": r["reps"], "lapses": r["lapses"],
        "interval_days": r["interval_days"], "last_reviewed_at": r.get("last_reviewed_at"),
        "created_at": r["created_at"],
    }
    if with_preview:
        out["preview"] = preview(r, now)
    return out


def target_json(row: sqlite3.Row | dict[str, Any]) -> dict[str, Any]:
    cats = loads(row["categories_json"], []) or []
    return {
        "item_id": row["id"],
        "expression": row["expression"] or row["natural"] or row["word"],
        "natural": row["natural"] or row["example_en"],
        "prompt_zh": row["prompt_zh"] or row["zh"],
        "category": cats[0] if cats else None,
    }


def pick_targets(conn: sqlite3.Connection, limit: int, *, now: datetime | None = None,
                 mark: bool = False) -> list[dict[str, Any]]:
    now_s = iso(now or utcnow())
    rows = conn.execute(
        "SELECT * FROM srs_items WHERE deleted_at IS NULL AND item_type='error' AND natural IS NOT NULL "
        "ORDER BY (due_at <= ?) DESC, used_in_call_count ASC, lapses DESC, due_at ASC LIMIT 200",
        (now_s,),
    ).fetchall()
    picked, seen_cats = [], set()
    for row in rows:
        cats = loads(row["categories_json"], []) or ["other"]
        if cats[0] in seen_cats:
            continue
        seen_cats.add(cats[0])
        picked.append(row)
        if len(picked) >= limit:
            break
    if len(picked) < limit:  # not enough distinct categories: fill up
        ids = {r["id"] for r in picked}
        for row in rows:
            if row["id"] not in ids:
                picked.append(row)
                ids.add(row["id"])
                if len(picked) >= limit:
                    break
    if mark and picked:
        conn.executemany("UPDATE srs_items SET last_targeted_at=? WHERE id=?", [(now_s, r["id"]) for r in picked])
    return [target_json(r) for r in picked]
