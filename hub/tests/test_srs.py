"""FSRS scheduling, offline replay dedupe, shadowing auto-review, vocab, settings, stats, recordings."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any

from fastapi.testclient import TestClient

from oral_hub import srs
from oral_hub.util import iso, new_ulid
from tests.test_ingest import AUDIO, CLIP_N, CLIP_U, SID, blob, session_body


def _item(hub, natural: str = "I had a meeting yesterday.", created: datetime | None = None) -> str:  # type: ignore[no-untyped-def]
    with hub.db.tx() as c:
        iid = srs.upsert_error_item(c, {"original": "I have a meeting yesterday.", "natural": natural,
                                        "prompt_zh": "我昨天开了个会", "categories": ["tense"]},
                                    session_id=SID, now_s=iso(created or datetime.now(timezone.utc) - timedelta(days=30)))
    assert iid
    return iid


def _rev(item: str, rating: str, at: datetime, rid: str | None = None) -> dict[str, Any]:
    return {"review_id": rid or new_ulid(), "item_id": item, "rating": rating, "answered_at": at.isoformat()}


def test_fsrs_ratings_order(authed: TestClient, hub) -> None:  # type: ignore[no-untyped-def]
    now = datetime.now(timezone.utc)
    dues = {}
    for rating in ("again", "hard", "good", "easy"):
        iid = _item(hub, f"Sentence for {rating}.")
        r = authed.post("/api/srs/reviews", json={"reviews": [_rev(iid, rating, now)]}).json()
        assert r["applied"] == 1
        dues[rating] = datetime.fromisoformat(r["results"][0]["item"]["due_at"].replace("Z", "+00:00"))
    assert dues["again"] <= dues["hard"] <= dues["good"] < dues["easy"]
    assert dues["easy"] - now > timedelta(days=1)
    st = hub.db.one("SELECT state, reps FROM srs_items WHERE natural='Sentence for easy.'")
    assert st["reps"] == 1 and st["state"] in ("review", "learning")


def test_offline_replay_dedupe_and_out_of_order(authed: TestClient, hub) -> None:  # type: ignore[no-untyped-def]
    t0 = datetime.now(timezone.utc) - timedelta(days=10)
    a, b = _item(hub, "Alpha sentence."), _item(hub, "Beta sentence.")
    seq = [("good", t0), ("good", t0 + timedelta(days=3)), ("again", t0 + timedelta(days=8)), ("good", t0 + timedelta(days=9))]
    revs_a = [_rev(a, r, t) for r, t in seq]
    revs_b = [_rev(b, r, t) for r, t in seq]
    # A: in order, one batch. B: two batches, out of order, with a re-sent duplicate.
    assert authed.post("/api/srs/reviews", json={"reviews": revs_a}).json()["applied"] == 4
    r1 = authed.post("/api/srs/reviews", json={"reviews": [revs_b[3], revs_b[0]]}).json()
    assert r1["applied"] == 2
    r2 = authed.post("/api/srs/reviews", json={"reviews": [revs_b[1], revs_b[2], revs_b[3]]}).json()
    assert (r2["applied"], r2["duplicate"]) == (2, 1)
    assert r2["results"][2] == {"review_id": revs_b[3]["review_id"], "status": "duplicate"}
    ra = hub.db.one("SELECT * FROM srs_items WHERE id=?", (a,))
    rb = hub.db.one("SELECT * FROM srs_items WHERE id=?", (b,))
    for col in ("due_at", "stability", "difficulty", "reps", "lapses", "fsrs_state", "last_reviewed_at"):
        assert ra[col] == rb[col], col
    assert ra["reps"] == 4 and ra["lapses"] == 1
    assert hub.db.scalar("SELECT COUNT(*) FROM srs_review_logs WHERE item_id=?", (b,)) == 4
    # whole-batch resend is a no-op
    again = authed.post("/api/srs/reviews", json={"reviews": revs_a}).json()
    assert again["duplicate"] == 4 and again["applied"] == 0
    assert hub.db.scalar("SELECT SUM(reviews_done) FROM daily_stats") == 8


def test_review_validation(authed: TestClient, hub) -> None:  # type: ignore[no-untyped-def]
    iid = _item(hub)
    now = datetime.now(timezone.utc)
    r = authed.post("/api/srs/reviews", json={"reviews": [
        _rev("01NOPE00000000000000000000", "good", now), {"review_id": "x", "item_id": iid},
        _rev(iid, "meh", now), _rev(iid, 4, now)]}).json()
    assert [x["status"] for x in r["results"]] == ["rejected", "rejected", "rejected", "applied"]
    assert r["results"][0]["error"] == "item_not_found"
    assert authed.post("/api/srs/reviews", json={"reviews": [{}] * 501}).status_code == 400


def test_due_summary_targets(authed: TestClient, hub) -> None:  # type: ignore[no-untyped-def]
    _item(hub, "First one.")
    _item(hub, "Second one.")
    due = authed.get("/api/srs/due?type=error").json()
    assert due["total_due"] == 2 and set(due["items"][0]["preview"]) == {"again", "hard", "good", "easy"}
    assert due["items"][0]["prompt_zh"] == "我昨天开了个会"
    summ = authed.get("/api/srs/summary").json()
    assert summ["due"]["error"] == 2 and summ["states"]["new"] == 2 and len(summ["recent"]) == 2
    t = authed.get("/api/srs/targets?limit=3").json()["targets"]
    assert len(t) == 2 and t[0]["expression"]
    home = authed.get("/api/me/home").json()
    assert home["srs"]["due_error"] == 2 and home["srs"]["preview"]["item_type"] == "error"
    assert authed.get("/api/srs/items?type=error&limit=1").json()["next_cursor"]


def test_shadow_auto_good_only_when_validated(authed: TestClient, hub, eng) -> None:  # type: ignore[no-untyped-def]
    blob(authed, eng, CLIP_U)
    blob(authed, eng, CLIP_N, kind="native")
    authed.post("/api/engine/ingest/session", json=session_body(), headers=eng["h"])

    def shadow(rid: str, scores: dict[str, Any] | None, audio: bytes | None = AUDIO):  # type: ignore[no-untyped-def]
        import json
        files = {"meta": (None, json.dumps({"review_id": rid, "sentence_id": "c1", "scores": scores}))}
        if audio:
            files["audio"] = ("a.m4a", audio, "audio/mp4")
        return authed.post(f"/api/sessions/{SID}/shadow", files=files)

    r = shadow(new_ulid(), {"overall": 95, "validated": False, "srs_passed": None}).json()
    assert r["srs"]["applied"] is False and r["srs"]["reason"] == "not_validated" and r["clip_id"]
    r = shadow(new_ulid(), {"overall": 70, "validated": True}).json()
    assert r["srs"]["reason"] == "below_threshold"
    rid = new_ulid()
    r = shadow(rid, {"overall": 86, "validated": True}).json()
    assert r["srs"]["applied"] is True and r["srs"]["rating"] == "good"
    item = hub.db.one("SELECT * FROM srs_items WHERE natural='I had a meeting yesterday.'")
    assert item["reps"] == 1
    again = shadow(rid, {"overall": 86, "validated": True}).json()
    assert again["duplicate"] is True and hub.db.one("SELECT reps FROM srs_items WHERE id=?", (item["id"],))["reps"] == 1
    v = authed.get(f"/api/sessions/{SID}").json()
    assert len(v["shadows"]) == 3


def test_vocab_dedupe_and_delete(authed: TestClient) -> None:
    r = authed.post("/api/vocab", json={"word": "bottleneck", "zh": "瓶颈"})
    assert r.status_code == 201
    iid = r.json()["id"]
    r2 = authed.post("/api/vocab", json={"word": "Bottleneck "})
    assert r2.status_code == 200 and r2.json()["existing"] is True and r2.json()["id"] == iid
    assert authed.delete(f"/api/srs/items/{iid}").json() == {"ok": True}
    assert authed.delete(f"/api/srs/items/{iid}").status_code == 404
    assert authed.post("/api/vocab", json={"word": ""}).status_code == 400


def test_settings_validation(authed: TestClient) -> None:
    s = authed.get("/api/settings").json()["settings"]
    assert s["mode"] == "coach" and "idle_minutes" not in s
    r = authed.put("/api/settings", json={"character": "tide", "level": "C1", "speed": 1.15})
    assert r.status_code == 200 and r.json()["settings"]["character"] == "tide"
    for bad in ({"speed": 2}, {"level": "D9"}, {"idle_minutes": 30}, {"character": "nobody"},
                {"daily_goal_min": True}, {"reminder_time": "25:00"}, {"custom_scenario_id": "nope"}):
        r = authed.put("/api/settings", json=bad)
        assert r.status_code == 400 and r.json()["error"]["code"] == "invalid_setting", bad
    sc = authed.post("/api/scenarios/custom", json={"title": "退押金", "prompt_zh": "和房东礼貌地谈退押金"})
    assert sc.status_code == 201
    assert authed.put("/api/settings", json={"custom_scenario_id": sc.json()["id"]}).status_code == 200
    assert authed.put(f"/api/scenarios/custom/{sc.json()['id']}", json={"title": "新标题"}).json()["title"] == "新标题"
    assert authed.post("/api/scenarios/custom", json={"title": "", "prompt_zh": "x"}).status_code == 400
    assert len(authed.get("/api/scenarios/custom").json()["items"]) == 1
    assert authed.delete(f"/api/scenarios/custom/{sc.json()['id']}").json() == {"ok": True}


def test_catalog(authed: TestClient) -> None:
    c = authed.get("/api/catalog").json()
    assert [x["id"] for x in c["characters"]][:4] == ["maple", "sage", "iris", "tide"]
    assert len(c["scenarios"]) == 9 and c["characters"][0]["avatar"]["available"] is False
    assert "persona" not in c["characters"][0] and "model_dir" not in c["characters"][3]["renderer_config"]


def test_stats_and_streak(authed: TestClient, hub) -> None:  # type: ignore[no-untyped-def]
    from oral_hub.util import local_today
    today = local_today(hub.settings.tz)
    with hub.db.tx() as c:
        for back, secs in ((0, 1300), (1, 600), (2, 90), (4, 2000)):
            c.execute("INSERT INTO daily_stats(date_local, duration_s, word_count, session_count, updated_at) "
                      "VALUES (?,?,?,?,?)", ((today - timedelta(days=back)).isoformat(), secs, 100, 1, "x"))
    o = authed.get("/api/stats/overview?range=7d").json()
    assert o["streak"] == {"current": 3, "longest": 3} and o["practice_s"] == 3990
    d = authed.get("/api/stats/daily?days=14").json()
    assert len(d["days"]) == 14 and d["days"][-1]["practice_s"] == 1300
    cal = authed.get("/api/stats/calendar?weeks=18").json()
    assert cal["days"][-1]["level"] == 3 and datetime.fromisoformat(cal["start"]).weekday() == 0
    assert len(authed.get("/api/stats/errors?weeks=8").json()["weeks"]) == 8
    assert authed.get("/api/stats/cefr").json()["estimated"] is True
    assert len(authed.get("/api/stats/fluency?weeks=4").json()["weeks"]) == 4
    assert authed.get("/api/me/home").json()["streak"]["current"] == 3


def test_recordings_cleanup_keeps_native_and_range(authed: TestClient, hub, eng, rclone_root) -> None:  # type: ignore[no-untyped-def]
    blob(authed, eng, CLIP_U)
    blob(authed, eng, CLIP_N, kind="native")
    authed.post("/api/engine/ingest/session", json=session_body(), headers=eng["h"])
    r = authed.get(f"/api/sessions/{SID}/audio/{CLIP_U}", headers={"Range": "bytes=0-9"})
    assert r.status_code == 206 and r.content == AUDIO[:10] and r.headers["content-type"] == "audio/mp4"
    assert "immutable" in r.headers["cache-control"]
    assert hub.recordings.archive() == 2
    archived = rclone_root / "gdrive" / "oral-coach" / "hub-audio" / SID
    assert sorted(p.name for p in archived.iterdir()) == [f"{CLIP_U}.m4a", f"{CLIP_N}.m4a"]
    usage = authed.get("/api/recordings/usage").json()
    assert usage["user"]["count"] == 1 and usage["native"]["count"] == 1 and usage["drive_archived"] == 2
    assert authed.delete("/api/recordings?before=bad").status_code == 400
    r = authed.delete("/api/recordings").json()
    assert r["deleted"]["count"] == 1 and r["drive_pending"] == 1
    assert sorted(p.name for p in archived.iterdir()) == [f"{CLIP_N}.m4a"]  # Drive copy of the user clip gone too
    assert authed.get(f"/api/sessions/{SID}/audio/{CLIP_U}").status_code == 404
    assert authed.get(f"/api/sessions/{SID}/audio/{CLIP_N}").status_code == 200
    v = authed.get(f"/api/sessions/{SID}").json()
    assert v["audio"][CLIP_U]["available"] is False and v["audio"][CLIP_N]["available"] is True


def test_evicted_clip_is_fetched_back(authed: TestClient, hub, eng) -> None:  # type: ignore[no-untyped-def]
    blob(authed, eng, CLIP_U)
    hub.recordings.archive()
    with hub.db.tx() as c:
        c.execute("UPDATE audio_clips SET created_at='2020-01-01T00:00:00Z'")
    assert hub.recordings.evict_local() == 1
    row = hub.db.one("SELECT * FROM audio_clips")
    assert row["local_path"] is None and row["local_evicted_at"]
    r = authed.get(f"/api/sessions/{SID}/audio/{CLIP_U}")
    assert r.status_code == 200 and r.content == AUDIO


def test_delete_session_and_export(authed: TestClient, hub, eng) -> None:  # type: ignore[no-untyped-def]
    blob(authed, eng, CLIP_U)
    blob(authed, eng, CLIP_N, kind="native")
    authed.post("/api/engine/ingest/session", json=session_body(), headers=eng["h"])
    ex = authed.get("/api/export")
    assert ex.status_code == 200 and "attachment" in ex.headers["content-disposition"]
    data = ex.json()
    assert data["sessions"][0]["review"]["summary_zh"] and len(data["srs_items"]) == 2
    assert authed.delete(f"/api/sessions/{SID}").json() == {"ok": True}
    assert authed.get(f"/api/sessions/{SID}").status_code == 404
    assert hub.db.scalar("SELECT SUM(session_count) FROM daily_stats") == 1  # practice stays counted
    assert hub.db.scalar("SELECT COUNT(*) FROM srs_items WHERE deleted_at IS NULL") == 2


def test_archive_only_marks_snapshot_and_honors_cleanup(authed, hub, eng, monkeypatch):
    blob(authed, eng, CLIP_U)
    copy = hub.rclone.copy

    def concurrent(*args):
        copy(*args)
        hub.recordings.delete_owner_recordings()
        blob(authed, eng, CLIP_N, kind="native")

    monkeypatch.setattr(hub.rclone, "copy", concurrent)
    assert hub.recordings.archive() == 0
    assert hub.db.scalar("SELECT count(*) FROM drive_deletions") == 1
    assert hub.recordings.usage()["drive_archived"] == 0
    monkeypatch.setattr(hub.rclone, "copy", copy)
    assert hub.recordings.archive() == 1


def test_readding_word_preserves_review_deduplication(authed, hub):
    def add():
        return authed.post("/api/vocab", json={"word": "reminder"}).json()["id"]

    old = add()
    body = {"reviews": [_rev(old, "good", datetime.now(timezone.utc))]}
    assert authed.post("/api/srs/reviews", json=body).json()["applied"] == 1
    assert authed.delete(f"/api/srs/items/{old}").status_code == 200
    new = add()
    assert new != old
    assert authed.post("/api/srs/reviews", json=body).json()["duplicate"] == 1
    assert hub.db.scalar("SELECT reps FROM srs_items WHERE id=?", (new,)) == 0
    assert hub.db.scalar("SELECT SUM(reviews_done) FROM daily_stats") == 1
