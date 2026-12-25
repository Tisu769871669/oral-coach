"""Progress numbers: home aggregate, streak, daily / calendar / error / CEFR / fluency series."""

from __future__ import annotations

from collections import Counter, defaultdict
from datetime import date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from oral_hub.db import Database
from oral_hub.srs import CATEGORIES
from oral_hub.util import iso, loads, local_day_end_utc, local_today, utcnow

PRACTICE_MIN_S = 60
CEFR_ORDER = ["A1", "A1+", "A2", "A2+", "B1", "B1+", "B2", "B2+", "C1", "C1+", "C2"]


def _days(db: Database, start: date, end: date) -> dict[str, dict[str, Any]]:
    rows = db.all("SELECT * FROM daily_stats WHERE date_local BETWEEN ? AND ?", (start.isoformat(), end.isoformat()))
    return {r["date_local"]: dict(r) for r in rows}


def _day_entry(d: date, row: dict[str, Any] | None) -> dict[str, Any]:
    row = row or {}
    return {"date": d.isoformat(), "practice_s": round(row.get("duration_s") or 0), "words": row.get("word_count") or 0,
            "sessions": row.get("session_count") or 0, "reviews": row.get("reviews_done") or 0}


def _active(row: dict[str, Any] | None) -> bool:
    return bool(row) and ((row.get("duration_s") or 0) >= PRACTICE_MIN_S or (row.get("reviews_done") or 0) >= 1)


def streak(db: Database, tz: ZoneInfo, now: datetime | None = None) -> dict[str, int]:
    today = local_today(tz, now)
    rows = db.all("SELECT * FROM daily_stats WHERE date_local <= ? ORDER BY date_local", (today.isoformat(),))
    active = sorted(date.fromisoformat(r["date_local"]) for r in rows if _active(dict(r)))
    longest, run, prev = 0, 0, None
    for d in active:
        run = run + 1 if prev is not None and (d - prev).days == 1 else 1
        longest = max(longest, run)
        prev = d
    current = 0
    aset = set(active)
    cursor = today if today in aset else today - timedelta(days=1)
    while cursor in aset:
        current += 1
        cursor -= timedelta(days=1)
    return {"current": current, "longest": longest}


def goal_min(db: Database) -> int:
    row = db.one("SELECT value_json FROM settings WHERE key='daily_goal_min'")
    v = loads(row["value_json"]) if row else None
    return int(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else 20


def daily(db: Database, tz: ZoneInfo, days: int, now: datetime | None = None) -> dict[str, Any]:
    days = max(1, min(366, days))
    today = local_today(tz, now)
    start = today - timedelta(days=days - 1)
    data = _days(db, start, today)
    out = [_day_entry(start + timedelta(days=i), data.get((start + timedelta(days=i)).isoformat())) for i in range(days)]
    return {"goal_min": goal_min(db), "days": out}


def calendar(db: Database, tz: ZoneInfo, weeks: int, now: datetime | None = None) -> dict[str, Any]:
    weeks = max(1, min(60, weeks))
    today = local_today(tz, now)
    start = today - timedelta(days=today.weekday()) - timedelta(weeks=weeks - 1)
    data = _days(db, start, today)
    goal_s = goal_min(db) * 60
    out = []
    d = start
    while d <= today:
        row = data.get(d.isoformat()) or {}
        s = row.get("duration_s") or 0
        level = 0 if s <= 0 else 1 if s < goal_s / 2 else 2 if s < goal_s else 3 if s < goal_s * 2 else 4
        out.append({"date": d.isoformat(), "practice_s": round(s), "reviews": row.get("reviews_done") or 0, "level": level})
        d += timedelta(days=1)
    return {"start": start.isoformat(), "end": today.isoformat(), "goal_min": goal_s // 60, "days": out}


def overview(db: Database, tz: ZoneInfo, rng: str, now: datetime | None = None) -> dict[str, Any]:
    today = local_today(tz, now)
    span = {"7d": 7, "30d": 30}.get(rng)
    if span is None:
        rng = "all"
    def total(a: date | None, b: date) -> dict[str, float]:
        if a is None:
            r = db.one("SELECT SUM(duration_s) d, SUM(word_count) w, SUM(session_count) s, SUM(reviews_done) r "
                       "FROM daily_stats WHERE date_local <= ?", (b.isoformat(),))
        else:
            r = db.one("SELECT SUM(duration_s) d, SUM(word_count) w, SUM(session_count) s, SUM(reviews_done) r "
                       "FROM daily_stats WHERE date_local BETWEEN ? AND ?", (a.isoformat(), b.isoformat()))
        return {k: (r[k] or 0) for k in ("d", "w", "s", "r")}
    if span:
        cur = total(today - timedelta(days=span - 1), today)
        prev = total(today - timedelta(days=2 * span - 1), today - timedelta(days=span))
    else:
        cur, prev = total(None, today), None
    change = None
    if prev and prev["d"]:
        change = round((cur["d"] - prev["d"]) * 100.0 / prev["d"], 1)
    return {"range": rng, "practice_s": round(cur["d"]), "practice_s_prev": round(prev["d"]) if prev else None,
            "practice_change_pct": change, "words": int(cur["w"]), "words_prev": int(prev["w"]) if prev else None,
            "sessions": int(cur["s"]), "reviews": int(cur["r"]), "streak": streak(db, tz, now),
            "cefr": {"estimate": cefr_current(db), "estimated": True}}


def _week_start(d: date) -> date:
    return d - timedelta(days=d.weekday())


def _sessions_since(db: Database, start: date) -> list[dict[str, Any]]:
    return [dict(r) for r in db.all(
        "SELECT date_local, word_count, error_counts_json, fluency_json, scores_json, duration_s FROM sessions "
        "WHERE deleted_at IS NULL AND date_local >= ? AND (status='finalized' OR source='partial_close')",
        (start.isoformat(),))]


def errors(db: Database, tz: ZoneInfo, weeks: int, now: datetime | None = None) -> dict[str, Any]:
    weeks = max(1, min(52, weeks))
    first = _week_start(local_today(tz, now)) - timedelta(weeks=weeks - 1)
    words: dict[date, int] = defaultdict(int)
    counts: dict[date, Counter[str]] = defaultdict(Counter)
    for s in _sessions_since(db, first):
        wk = _week_start(date.fromisoformat(s["date_local"]))
        words[wk] += s["word_count"] or 0
        counts[wk].update(loads(s["error_counts_json"], {}) or {})
    out = []
    for i in range(weeks):
        wk = first + timedelta(weeks=i)
        w = words.get(wk, 0)
        out.append({"week_start": wk.isoformat(), "words": w,
                    "per100": {c: (round(counts[wk].get(c, 0) * 100.0 / w, 2) if w else None) for c in CATEGORIES}})
    return {"categories": list(CATEGORIES), "weeks": out}


def fluency(db: Database, tz: ZoneInfo, weeks: int, now: datetime | None = None) -> dict[str, Any]:
    weeks = max(1, min(52, weeks))
    first = _week_start(local_today(tz, now)) - timedelta(weeks=weeks - 1)
    acc: dict[date, dict[str, float]] = defaultdict(lambda: defaultdict(float))
    for s in _sessions_since(db, first):
        f = loads(s["fluency_json"], {}) or {}
        wk = _week_start(date.fromisoformat(s["date_local"]))
        a = acc[wk]
        a["sessions"] += 1
        if isinstance(f.get("wpm"), (int, float)):
            a["wpm_sum"] += f["wpm"]
            a["wpm_n"] += 1
        a["words"] += s["word_count"] or 0
        a["minutes"] += (s["duration_s"] or 0) / 60.0
        a["fillers"] += sum(int(x.get("n") or 0) for x in (f.get("fillers") or []) if isinstance(x, dict))
        a["pauses"] += int(f.get("pauses_gt1s") or 0)
    out = []
    for i in range(weeks):
        wk = first + timedelta(weeks=i)
        a = acc.get(wk)
        if not a:
            out.append({"week_start": wk.isoformat(), "wpm": None, "fillers_per100": None, "pauses_gt1s_per_min": None,
                        "sessions": 0})
            continue
        out.append({"week_start": wk.isoformat(),
                    "wpm": round(a["wpm_sum"] / a["wpm_n"], 1) if a["wpm_n"] else None,
                    "fillers_per100": round(a["fillers"] * 100.0 / a["words"], 2) if a["words"] else None,
                    "pauses_gt1s_per_min": round(a["pauses"] / a["minutes"], 2) if a["minutes"] else None,
                    "sessions": int(a["sessions"])})
    return {"weeks": out}


def _cefr_rows(db: Database) -> list[tuple[str, str]]:
    rows = db.all("SELECT date_local, scores_json FROM sessions WHERE deleted_at IS NULL AND status='finalized' "
                  "AND scores_json IS NOT NULL ORDER BY started_at")
    out = []
    for r in rows:
        c = (loads(r["scores_json"], {}) or {}).get("cefr")
        if isinstance(c, str) and c in CEFR_ORDER:
            out.append((r["date_local"], c))
    return out


def cefr_current(db: Database) -> str | None:
    rows = _cefr_rows(db)[-5:]
    if not rows:
        return None
    return Counter(c for _, c in rows).most_common(1)[0][0]


def cefr(db: Database) -> dict[str, Any]:
    by_month: dict[str, Counter[str]] = defaultdict(Counter)
    for d, c in _cefr_rows(db):
        by_month[d[:7]][c] += 1
    history = [{"month": m, "cefr": cnt.most_common(1)[0][0]} for m, cnt in sorted(by_month.items())]
    return {"current": cefr_current(db), "estimated": True, "history": history}


def due_counts(db: Database, tz: ZoneInfo, now: datetime | None = None) -> dict[str, int]:
    end = iso(local_day_end_utc(local_today(tz, now), tz))
    rows = db.all("SELECT item_type, COUNT(*) n FROM srs_items WHERE deleted_at IS NULL AND due_at < ? GROUP BY item_type",
                  (end,))
    d = {r["item_type"]: r["n"] for r in rows}
    return {"error": d.get("error", 0), "vocab": d.get("vocab", 0), "total": d.get("error", 0) + d.get("vocab", 0)}


def today_entry(db: Database, tz: ZoneInfo, now: datetime | None = None) -> dict[str, Any]:
    today = local_today(tz, now or utcnow())
    row = db.one("SELECT * FROM daily_stats WHERE date_local=?", (today.isoformat(),))
    e = _day_entry(today, dict(row) if row else None)
    g = goal_min(db)
    return {"date": e["date"], "goal_min": g, "practice_s": e["practice_s"], "sessions": e["sessions"],
            "reviews": e["reviews"], "goal_met": e["practice_s"] >= g * 60}


def week(db: Database, tz: ZoneInfo, now: datetime | None = None) -> list[dict[str, Any]]:
    g = goal_min(db) * 60
    return [{"date": d["date"], "practice_s": d["practice_s"], "met": d["practice_s"] >= g}
            for d in daily(db, tz, 7, now)["days"]]
