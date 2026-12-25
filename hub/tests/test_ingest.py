"""ingest/turn + blob + session: idempotency, one transaction, stats counted once, outbox import."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from oral_hub import srs
from tests.conftest import rclone_calls

SID = "01JF9A0B1C2D3E4F5G6H7J8K9M"
CLIP_U = "01JF9A2000000000000000000A"
CLIP_N = "01JF9A7000000000000000000B"
AUDIO = b"\x00\x00\x00\x1cftypM4A " + b"x" * 400


def turn(i: int, text: str = "I have a meeting yesterday.", clip: str | None = None) -> dict[str, Any]:
    return {"protocol": 1, "session_id": SID, "turn_index": i,
            "user": {"text": text, "t_offset_s": 5.0 + i * 10, "audio_seconds": 2.5, "clip_id": clip},
            "ai": {"text": "Oh nice! What happened?", "t_offset_s": 8.0 + i * 10, "interrupted": False},
            "silent_note_count": 1}


def blob(client: TestClient, eng: dict[str, Any], clip: str, kind: str = "user", data: bytes = AUDIO,
         sha: str | None = None):  # type: ignore[no-untyped-def]
    return client.post(f"/api/engine/ingest/blob?session_id={SID}&clip_id={clip}&kind={kind}&turn_index=0&duration_s=2.5",
                       content=data, headers={**eng["h"], "Content-Type": "audio/mp4",
                                              "X-Content-SHA256": sha or hashlib.sha256(data).hexdigest()})


def review(**over: Any) -> dict[str, Any]:
    r = {
        "schema": "oral-coach.review.v1", "session_id": SID, "character": "maple", "scenario": "free_talk",
        "level": "B1", "mode": "coach", "started_at": "2026-12-11T15:30:00+00:00",  # 23:30 Beijing → still 12-11
        "ended_at": "2026-12-11T15:44:02+00:00", "duration_s": 842, "words": 486, "turns": 2,
        "scores": {"overall": 76, "pron": None, "fluency": None, "grammar": 64, "vocab": 74, "cefr": "B1+"},
        "pron_validated": False, "fluency_validated": False, "ielts": None,
        "fluency": {"wpm": 108, "pauses_gt1s": 14, "avg_pause_s": 1.6, "longest_run": 18, "fillers": [{"w": "um", "n": 9}]},
        "summary_zh": "整体沟通顺畅", "tips_zh": ["多用过去式"],
        "sentences": [
            {"id": "c1", "turn_index": 0, "original": "I have a meeting yesterday.", "natural": "I had a meeting yesterday.",
             "prompt_zh": "我昨天开了一个会。", "categories": ["tense"], "explanation_zh": "过去式",
             "words": [], "pron_tips": {}, "user_audio": CLIP_U, "native_audio": CLIP_N},
            {"id": "c2", "turn_index": 1, "original": "He very like it.", "natural": "He really likes it.",
             "prompt_zh": "他很喜欢。", "categories": ["collocation", "agreement"], "explanation_zh": "…",
             "user_audio": None, "native_audio": None}],
        "targets": [],
        "transcript": [{"role": "ai", "text": "Hi! How was your day?", "zh": "嗨", "t": 0.0},
                       {"role": "user", "text": "I have a meeting yesterday.", "t": 5.0, "turn_index": 0, "clip_id": CLIP_U},
                       {"role": "ai", "text": "Oh nice!", "t": 8.0}],
        "legacy_markdown": "# 复盘",
    }
    r.update(over)
    return r


def session_body(status: str = "finalized", clips: list[str] | None = None, **over: Any) -> dict[str, Any]:
    return {"protocol": 1, "session_id": SID, "status": status, "reason": "user",
            "clips": [CLIP_U, CLIP_N] if clips is None else clips, "review": review(**over)}


def test_turn_idempotent(authed: TestClient, eng, hub) -> None:  # type: ignore[no-untyped-def]
    r = authed.post("/api/engine/ingest/turn", json=turn(0), headers=eng["h"])
    assert r.json() == {"ok": True, "duplicate": False}
    r = authed.post("/api/engine/ingest/turn", json=turn(0, "I have a meeting yesterday!"), headers=eng["h"])
    assert r.json() == {"ok": True, "duplicate": True}
    authed.post("/api/engine/ingest/turn", json=turn(1, "He very like it."), headers=eng["h"])
    s = hub.db.one("SELECT * FROM sessions WHERE id=?", (SID,))
    assert s["status"] == "partial" and s["turn_count"] == 2 and s["engine_id"] == eng["eid"]
    assert hub.db.scalar("SELECT COUNT(*) FROM turns WHERE session_id=?", (SID,)) == 2
    assert hub.db.scalar("SELECT COUNT(*) FROM daily_stats") == 0  # partial: not counted yet
    bad = turn(0)
    bad["turn_index"] = -1
    assert authed.post("/api/engine/ingest/turn", json=bad, headers=eng["h"]).status_code == 400


def test_blob_dedupe_conflict_and_hash(authed: TestClient, eng, hub) -> None:  # type: ignore[no-untyped-def]
    assert blob(authed, eng, CLIP_U).json() == {"ok": True, "duplicate": False}
    assert blob(authed, eng, CLIP_U).json() == {"ok": True, "duplicate": True}
    r = blob(authed, eng, CLIP_U, data=AUDIO + b"!")
    assert r.status_code == 409 and r.json()["error"]["code"] == "clip_conflict"
    r = blob(authed, eng, CLIP_N, sha="0" * 64)
    assert r.status_code == 400 and r.json()["error"]["code"] == "sha256_mismatch"
    r = blob(authed, eng, "../../etc")
    assert r.status_code == 400
    r = blob(authed, eng, CLIP_N, data=b"x" * (2 * 1024 * 1024 + 1))
    assert r.status_code == 413
    r = authed.post(f"/api/engine/ingest/blob?session_id={SID}&clip_id={CLIP_N}&kind=user", content=AUDIO,
                    headers={**eng["h"], "Content-Type": "text/html"})
    assert r.status_code == 415
    row = hub.db.one("SELECT * FROM audio_clips WHERE clip_id=?", (CLIP_U,))
    assert row["kind"] == "user" and (hub.settings.audio_dir / row["local_path"]).read_bytes() == AUDIO


def test_session_missing_clips_then_ok_and_duplicate(authed: TestClient, eng, hub) -> None:  # type: ignore[no-untyped-def]
    blob(authed, eng, CLIP_U)
    r = authed.post("/api/engine/ingest/session", json=session_body(), headers=eng["h"])
    assert r.status_code == 409
    assert r.json() == {"error": {"code": "missing_clips", "message": "还有 1 段音频没收到"}, "missing": [CLIP_N]}
    blob(authed, eng, CLIP_N, kind="native")
    r = authed.post("/api/engine/ingest/session", json=session_body(), headers=eng["h"])
    assert r.status_code == 200 and r.json()["duplicate"] is False and r.json()["srs_items"] == 2
    r = authed.post("/api/engine/ingest/session", json=session_body(), headers=eng["h"])
    assert r.json() == {"ok": True, "duplicate": True}
    day = hub.db.one("SELECT * FROM daily_stats WHERE date_local='2026-12-11'")
    assert day["session_count"] == 1 and day["duration_s"] == 842 and day["word_count"] == 486
    assert json.loads(day["error_counts_json"]) == {"tense": 1, "collocation": 1, "agreement": 1}
    items = hub.db.all("SELECT * FROM srs_items ORDER BY natural")
    assert [i["natural"] for i in items] == ["He really likes it.", "I had a meeting yesterday."]
    assert items[1]["native_clip_id"] == CLIP_N and items[1]["prompt_zh"] == "我昨天开了一个会。"
    # browser view
    v = authed.get(f"/api/sessions/{SID}").json()
    assert v["status"] == "finalized" and v["review"]["summary_zh"] == "整体沟通顺畅"
    assert v["audio"][CLIP_N]["kind"] == "native" and v["audio"][CLIP_U]["available"]
    lst = authed.get("/api/sessions").json()["items"]
    assert lst[0]["id"] == SID and lst[0]["overall"] == 76 and lst[0]["error_count"] == 2


def test_partial_then_finalized_counts_once(authed: TestClient, eng, hub) -> None:  # type: ignore[no-untyped-def]
    authed.post("/api/engine/ingest/turn", json=turn(0), headers=eng["h"])
    part = session_body(status="partial", clips=[], sentences=[], summary_zh="", duration_s=300, words=40)
    assert authed.post("/api/engine/ingest/session", json=part, headers=eng["h"]).json()["status"] == "partial"
    day = hub.db.one("SELECT * FROM daily_stats WHERE date_local='2026-12-11'")
    assert (day["session_count"], day["duration_s"], day["word_count"]) == (1, 300, 40)
    # the same partial again (outbox re-import / retry) does not double count
    authed.post("/api/engine/ingest/session", json=part, headers=eng["h"])
    blob(authed, eng, CLIP_U)
    blob(authed, eng, CLIP_N, kind="native")
    assert authed.post("/api/engine/ingest/session", json=session_body(), headers=eng["h"]).json()["status"] == "finalized"
    day = hub.db.one("SELECT * FROM daily_stats WHERE date_local='2026-12-11'")
    assert (day["session_count"], day["duration_s"], day["word_count"]) == (1, 842, 486)


def test_session_is_one_transaction(authed: TestClient, eng, hub, monkeypatch: pytest.MonkeyPatch) -> None:  # type: ignore[no-untyped-def]
    blob(authed, eng, CLIP_U)
    blob(authed, eng, CLIP_N, kind="native")
    calls = {"n": 0}
    real = srs.upsert_error_item

    def flaky(*a: Any, **kw: Any) -> Any:
        calls["n"] += 1
        if calls["n"] == 2:
            raise RuntimeError("disk full")
        return real(*a, **kw)

    monkeypatch.setattr(srs, "upsert_error_item", flaky)
    with pytest.raises(RuntimeError):
        authed.post("/api/engine/ingest/session", json=session_body(), headers=eng["h"])
    s = hub.db.one("SELECT status, summary_zh FROM sessions WHERE id=?", (SID,))
    assert s["status"] == "partial" and s["summary_zh"] is None
    assert hub.db.scalar("SELECT COUNT(*) FROM srs_items") == 0
    assert hub.db.scalar("SELECT COUNT(*) FROM daily_stats") == 0
    monkeypatch.setattr(srs, "upsert_error_item", real)
    assert authed.post("/api/engine/ingest/session", json=session_body(), headers=eng["h"]).status_code == 200
    assert hub.db.scalar("SELECT COUNT(*) FROM srs_items") == 2


def test_call_target_used_counts_once(authed: TestClient, eng, hub) -> None:  # type: ignore[no-untyped-def]
    with hub.db.tx() as c:
        item_id = srs.upsert_error_item(c, {"original": "I look forward to see you.",
                                            "natural": "I'm looking forward to seeing you.", "categories": ["tense"]},
                                        session_id=SID)
    ctx = authed.get("/api/engine/context?session_id=" + SID, headers=eng["h"]).json()
    assert ctx["targets"][0]["item_id"] == item_id
    targets = [{"item_id": item_id, "expression": "look forward to doing", "used": True, "turn_index": 1}]
    body = session_body(clips=[], targets=targets, sentences=[])
    authed.post("/api/engine/ingest/session", json=body, headers=eng["h"])
    row = hub.db.one("SELECT * FROM srs_items WHERE id=?", (item_id,))
    assert row["reps"] == 1 and row["used_in_call_count"] == 1
    log = hub.db.one("SELECT * FROM srs_review_logs WHERE item_id=?", (item_id,))
    assert log["source"] == "call_target" and log["review_id"] == f"call:{SID}:{item_id}"


def test_ingest_allowed_shortly_after_end_but_not_later(authed: TestClient, eng, hub, clock) -> None:  # type: ignore[no-untyped-def]
    authed.post("/api/engine/stage", headers=eng["h"], json={"engine_id": eng["eid"], "stage": "stopped", "detail": {}})
    assert authed.post("/api/engine/ingest/turn", json=turn(0), headers=eng["h"]).status_code == 200
    clock.advance(901)
    r = authed.post("/api/engine/ingest/turn", json=turn(1), headers=eng["h"])
    assert r.status_code == 409


def test_stale_partial_is_closed_into_stats(authed: TestClient, eng, hub, clock) -> None:  # type: ignore[no-untyped-def]
    from datetime import datetime, timedelta, timezone

    from oral_hub.ingest import close_stale_partials

    authed.post("/api/engine/ingest/turn", json=turn(0, "one two three four"), headers=eng["h"])
    authed.post("/api/engine/stage", headers=eng["h"], json={"engine_id": eng["eid"], "stage": "stopped", "detail": {}})
    later = datetime.now(timezone.utc) + timedelta(minutes=11)
    assert close_stale_partials(hub.db, hub.settings.tz, now=later) == 1
    assert close_stale_partials(hub.db, hub.settings.tz, now=later) == 0
    s = hub.db.one("SELECT * FROM sessions WHERE id=?", (SID,))
    assert s["source"] == "partial_close" and s["word_count"] == 4
    assert hub.db.scalar("SELECT SUM(session_count) FROM daily_stats") == 1


def _bundle(root: Path, base: str, sid: str, *, done: bool = True, saved: bool = False) -> Path:
    remote, rest = base.split(":", 1)
    d = root / remote / rest / sid
    (d / "clips").mkdir(parents=True)
    body = session_body()
    body["session_id"] = sid
    body["review"]["session_id"] = sid
    body["engine_id"] = "01JF8Z6Q3W8K2M5N7P9R1T3V5X"
    (d / "session.json").write_text(json.dumps(body))
    (d / "clips" / f"{CLIP_U}.m4a").write_bytes(AUDIO)
    (d / "clips" / f"{CLIP_N}.m4a").write_bytes(AUDIO + b"n")
    (d / "turns.jsonl").write_text("{}\n")
    if done:
        (d / "DONE").write_text("")
    if saved:
        (d / "HUB_SAVED").write_text("")
    return d


def test_manual_outbox_import(hub, rclone_root: Path) -> None:  # type: ignore[no-untyped-def]
    base = hub.settings.drive_manual_outbox
    _bundle(rclone_root, base, SID)
    _bundle(rclone_root, base, "01JF9B0000000000000000000C", done=False)          # incomplete → wait
    _bundle(rclone_root, base, "01JF9C0000000000000000000D", saved=True)          # already saved → skip
    rep = hub.outbox.scan_manual()
    assert rep == {"imported": 1, "duplicate": 0, "failed": 0, "pending": 1}
    s = hub.db.one("SELECT * FROM sessions WHERE id=?", (SID,))
    assert s["status"] == "finalized" and s["source"] == "outbox"
    kinds = {r["clip_id"]: r["kind"] for r in hub.db.all("SELECT * FROM audio_clips")}
    assert kinds == {CLIP_U: "user", CLIP_N: "native"}
    remote, rest = base.split(":", 1)
    assert (rclone_root / remote / rest / "imported" / SID / "DONE").exists()  # moved away
    assert hub.outbox.scan_manual()["imported"] == 0
    assert hub.db.scalar("SELECT SUM(session_count) FROM daily_stats") == 1
    assert not any(c[0] == "lsjson" and "MyDrive" in " ".join(c) for c in rclone_calls(rclone_root))


def test_run_outbox_checked_after_end(authed: TestClient, eng, hub, clock, rclone_root: Path) -> None:  # type: ignore[no-untyped-def]
    run = hub.engine.row(eng["eid"])
    base = run["drive_run_path"] + "/outputs/oral-coach/outbox"
    _bundle(rclone_root, base, SID)
    authed.post("/api/engine/stage", headers=eng["h"], json={"engine_id": eng["eid"], "stage": "stopped",
                "detail": {"sessions": [{"session_id": SID, "hub_saved": False}]}})
    hub.engine.tick()
    assert hub.db.one("SELECT status FROM sessions WHERE id=?", (SID,)) is None  # waits 90 s first
    clock.advance(91)
    hub.engine.tick()
    assert hub.db.one("SELECT status FROM sessions WHERE id=?", (SID,))["status"] == "finalized"
    lists = [c for c in rclone_calls(rclone_root) if c[0] == "lsjson"]
    allowed = {hub.settings.drive_manual_outbox, base}
    assert base in {c[1] for c in lists} and all(c[1] in allowed for c in lists)  # never scans runs/*


SID2 = "01JF9B0B1C2D3E4F5G6H7J8K9M"


def test_review_sentences_carry_item_id(authed: TestClient, eng, hub) -> None:  # type: ignore[no-untyped-def]
    """GET /api/sessions/{id}: review.sentences[].item_id = the error card each sentence became."""
    body = session_body(clips=[])
    body["review"]["sentences"].append({"id": "c3", "original": "Fine.", "natural": "Fine.", "categories": []})
    assert authed.post("/api/engine/ingest/session", json=body, headers=eng["h"]).status_code == 200
    ids = {r["natural"]: r["id"] for r in hub.db.all("SELECT id, natural FROM srs_items")}
    sents = {s["id"]: s for s in authed.get(f"/api/sessions/{SID}").json()["review"]["sentences"]}
    assert sents["c1"]["item_id"] == ids["I had a meeting yesterday."]
    assert sents["c2"]["item_id"] == ids["He really likes it."]
    assert sents["c3"]["item_id"] is None  # natural == original: no card
    # the same mistake in a later call reuses the card (dedupe) and moves srs_items.source_*;
    # the first session still maps its own sentence
    later = session_body(clips=[], session_id=SID2)
    later["session_id"] = SID2
    later["review"]["sentences"] = [{**later["review"]["sentences"][0], "id": "x9"}]
    assert authed.post("/api/engine/ingest/session", json=later, headers=eng["h"]).status_code == 200
    assert hub.db.one("SELECT source_session_id FROM srs_items WHERE id=?", (ids["I had a meeting yesterday."],))[0] == SID2
    first = {s["id"]: s["item_id"] for s in authed.get(f"/api/sessions/{SID}").json()["review"]["sentences"]}
    second = {s["id"]: s["item_id"] for s in authed.get(f"/api/sessions/{SID2}").json()["review"]["sentences"]}
    assert first["c1"] == second["x9"] == ids["I had a meeting yesterday."]
    # shadowing without item_id finds the card through the mapping
    r = authed.post(f"/api/sessions/{SID}/shadow", files={"meta": (None, json.dumps(
        {"review_id": "01JF9C0000000000000000000A", "sentence_id": "c2", "scores": {"overall": 50, "validated": False}}))})
    assert r.status_code == 200 and r.json()["srs"]["item_id"] == ids["He really likes it."]
    # a deleted card is no longer offered for self-rating
    assert authed.delete(f"/api/srs/items/{ids['He really likes it.']}").status_code == 200
    sents = {s["id"]: s for s in authed.get(f"/api/sessions/{SID}").json()["review"]["sentences"]}
    assert sents["c2"]["item_id"] is None and sents["c1"]["item_id"] is not None


def test_migration_v1_to_v2_backfills_session_items(tmp_path: Path) -> None:
    """An existing 2016566 (schema v1) database gets session_items filled from the stored reviews."""
    import sqlite3

    from oral_hub.db import SCHEMA_VERSION, Database

    path = tmp_path / "oral.db"
    db = Database(path)
    db.migrate()
    rv = review()
    with db.tx() as c:
        c.execute("DROP TABLE session_items")  # what a v1 database looks like
        c.execute("UPDATE kv SET value='1' WHERE key='schema_version'")
        c.execute("INSERT INTO sessions(id, status, review_json, created_at, updated_at) VALUES (?,?,?,?,?)",
                  (SID, "finalized", json.dumps(rv), "2026-12-11T15:44:02Z", "2026-12-11T15:44:02Z"))
        for s in rv["sentences"]:
            srs.upsert_error_item(c, s, session_id=SID)
        c.execute("UPDATE srs_items SET deleted_at='2026-12-12T00:00:00Z' WHERE natural='He really likes it.'")
    db.close()
    assert sqlite3.connect(path).execute("SELECT value FROM kv WHERE key='schema_version'").fetchone()[0] == "1"
    db = Database(path)
    db.migrate()
    db.migrate()  # idempotent
    assert db.schema_version == SCHEMA_VERSION == 2
    rows = db.all("SELECT m.sentence_id, i.natural FROM session_items m JOIN srs_items i ON i.id=m.item_id")
    assert [(r[0], r[1]) for r in rows] == [("c1", "I had a meeting yesterday.")]  # deleted card not mapped
    db.close()


def test_simultaneous_blob_uploads_agree_with_disk(authed, hub, eng):
    from concurrent.futures import ThreadPoolExecutor

    with ThreadPoolExecutor(6) as pool:
        results = list(pool.map(lambda data: blob(authed, eng, CLIP_U, data=data), [AUDIO, AUDIO + b"x"] * 3))
    assert sorted(r.status_code for r in results) == [200] * 3 + [409] * 3
    assert sum(not r.json()["duplicate"] for r in results if r.status_code == 200) == 1
    row = hub.db.one("SELECT * FROM audio_clips")
    path = hub.settings.audio_dir / row["local_path"]
    assert hashlib.sha256(path.read_bytes()).hexdigest() == row["sha256"]
    assert not list(path.parent.glob("*.part"))
