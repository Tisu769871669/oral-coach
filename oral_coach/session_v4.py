"""v4 practice sessions: ULID ids, per-turn WAL + incremental ingest, review, outbox packages.

One :class:`SessionManager` per engine. Life of a session (docs/protocol.md §5.2, §8):

* ``start()`` (``POST /avatar/api/session/start``) allocates a ULID, resets the Coach
  session, applies level / custom prompt / review targets to the system prompt.
* Every finished Coach turn (``on_coach_turn``) is appended to the WAL
  ``<outbox>/<session_id>/turns.jsonl`` *first*; a background worker then encodes the
  user's audio to M4A (``clips/<clip_id>.m4a``), runs the per-turn assessment (pronunciation
  if enabled, otherwise objective fluency only), and pushes ``ingest/blob`` +
  ``ingest/turn`` to oral-hub.
* ``finish()`` (``POST /avatar/api/session/finish``) builds the review in the background:
  LLM review + extras, native-speaker audio, ``ingest/blob`` x N, ``ingest/session``,
  ``session.json`` + ``DONE`` (+ ``HUB_SAVED``) in the package, SSE ``review_ready``. The
  session is marked finalized, so an idle shutdown never reviews it twice.
* ``finalize_for_shutdown(fast=True)`` (SIGTERM) writes the partial package immediately,
  then tries one short ``ingest/session``.
"""

from __future__ import annotations

import json
import os
import queue
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from oral_coach.ulid import is_ulid, new_ulid

Publish = Callable[..., Any]


def _iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, tz=timezone.utc).isoformat(timespec="seconds")


def _atomic_write(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.tmp{os.getpid()}")
    tmp.write_bytes(data)
    os.replace(tmp, path)


@dataclass
class ClipInfo:
    clip_id: str
    kind: str  # user | native
    turn_index: int | None
    path: Path
    sha256: str
    duration_s: float
    uploaded: bool = False


@dataclass
class SessionRecord:
    session_id: str
    params: dict[str, Any]
    started_at: float
    directory: Path
    practice: Any = None  # PracticeSession (Coach) bound at start
    user_turns: list[dict[str, Any]] = field(default_factory=list)  # turn_index -> {user, ai}
    ai_prelude: list[dict[str, Any]] = field(default_factory=list)  # opener lines before turn 0
    assessments: dict[int, dict[str, Any]] = field(default_factory=dict)
    clips: dict[str, ClipInfo] = field(default_factory=dict)
    translations: dict[int, str] = field(default_factory=dict)  # reply_id -> zh (joined)
    status: str = "active"  # active | finalizing | finalized
    review: dict[str, Any] | None = None
    review_status: str = "pending"  # pending | generating | ready | failed | empty
    hub_saved: bool = False
    ended_at: float | None = None
    lock: threading.Lock = field(default_factory=threading.Lock)

    @property
    def mode(self) -> str:
        return str(self.params.get("mode", "coach"))

    def t_offset(self, ts: float | None = None) -> float:
        return round((ts or time.time()) - self.started_at, 2)


DEFAULT_PARAMS = {"character": None, "scenario": "free_talk", "level": "B1", "speed": 1.0, "mode": "coach",
                  "custom_prompt": None, "auto_translate": False, "targets": []}


class SessionManager:
    def __init__(
        self,
        *,
        engine_id: str,
        outbox_root: Path,
        coordinator: Any,
        hub: Any | None = None,
        publish: Publish | None = None,
        encode_audio: Callable[[tuple[int, Any]], bytes] | None = None,
        log: Callable[[str], None] = print,
    ) -> None:
        from oral_coach.media import encode_m4a

        self.engine_id = engine_id
        self.outbox_root = Path(outbox_root)
        self.coordinator = coordinator
        self.hub = hub
        self.publish = publish
        self.encode = encode_audio or encode_m4a
        self.log = log
        self.current: SessionRecord | None = None
        self.records: dict[str, SessionRecord] = {}
        self._lock = threading.RLock()
        self._tasks: "queue.Queue[Callable[[], None] | None]" = queue.Queue()
        self._worker = threading.Thread(target=self._run_worker, name="oral-session-worker", daemon=True)
        self._worker.start()
        self._finishers: list[threading.Thread] = []

    # ------------------------------------------------------------------ utils
    def _emit(self, event_type: str, **payload: Any) -> None:
        if self.publish is None:
            return
        try:
            self.publish(event_type, **payload)
        except Exception:
            pass

    def _run_worker(self) -> None:
        while True:
            task = self._tasks.get()
            try:
                if task is None:
                    return
                task()
            except Exception as exc:  # noqa: BLE001 - background work must never kill the engine
                self.log(f"[engine] session worker error: {type(exc).__name__}: {exc}")
            finally:
                self._tasks.task_done()

    def drain(self, timeout: float) -> bool:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            with self._tasks.mutex:
                if self._tasks.unfinished_tasks == 0:
                    return True
            time.sleep(0.02)
        return False

    def _wal(self, rec: SessionRecord, entry: dict[str, Any]) -> None:
        rec.directory.mkdir(parents=True, exist_ok=True)
        with open(rec.directory / "turns.jsonl", "a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry, ensure_ascii=False) + "\n")
            fh.flush()
            os.fsync(fh.fileno())

    @property
    def coach(self) -> Any:
        return self.coordinator.coach

    # ------------------------------------------------------------- lifecycle
    def start(self, params: dict[str, Any] | None = None) -> SessionRecord:
        p = dict(DEFAULT_PARAMS)
        p.update({k: v for k, v in (params or {}).items() if v is not None or k in ("custom_prompt",)})
        p["mode"] = "duplex" if p.get("mode") == "duplex" else "coach"
        try:
            p["speed"] = float(min(1.2, max(0.7, float(p.get("speed") or 1.0))))
        except (TypeError, ValueError):
            p["speed"] = 1.0
        with self._lock:
            old = self.current
            if old is not None and old.status == "active":
                if self._has_content(old):
                    self._finish_async(old, reason="replaced", shutdown_after=None)
                else:
                    old.status = "finalized"
                    old.review_status = "empty"
            sid = new_ulid()
            rec = SessionRecord(session_id=sid, params=p, started_at=time.time(), directory=self.outbox_root / sid)
            if p["mode"] == "coach":
                practice = self.coach.reset_session(p.get("scenario") or None)
                rec.practice = practice
                targets = list(p.get("targets") or [])
                if not targets and self.hub is not None:
                    try:
                        targets = self.hub.context(sid)
                    except Exception:
                        targets = []
                p["targets"] = targets
                self._apply_prompt(p)
                if hasattr(self.coach, "set_voice"):
                    self.coach.set_voice(self.coach.voice, speed=p["speed"])
            self.current = rec
            self.records[sid] = rec
        self._emit("session_started", session_id=sid, mode=p["mode"], scenario=p.get("scenario"))
        return rec

    def _apply_prompt(self, p: dict[str, Any]) -> None:
        lines = []
        level = p.get("level")
        if level:
            lines.append(f"The learner's level is about CEFR {level}: keep your English at that level, slightly above.")
        if p.get("custom_prompt"):
            lines.append(f"Scenario set by the learner (may be in Chinese): {str(p['custom_prompt'])[:400]}")
        exprs = [str(t.get("expression") or t.get("natural") or "").strip() for t in p.get("targets") or []]
        exprs = [e for e in exprs if e][:3]
        if exprs:
            lines.append(
                "Review goal: during the chat, naturally create chances for the learner to use these expressions "
                "(never quiz them, never correct them): " + "; ".join(exprs) + "."
            )
        self.coach.extra_system = "\n".join(lines) if lines else None

    def ensure_current(self, mode: str = "coach") -> SessionRecord:
        with self._lock:
            if self.current is None or self.current.status != "active":
                return self.start({"mode": mode})
            return self.current

    def active_session_id(self) -> str | None:
        cur = self.current
        return cur.session_id if cur is not None and cur.status == "active" else None

    @staticmethod
    def _has_content(rec: SessionRecord) -> bool:
        if rec.mode == "duplex":
            return True
        return bool(rec.user_turns)

    # ----------------------------------------------------------- turn hooks
    def on_ai_line(self, text: str) -> None:
        """Opener (no user turn yet) goes into the transcript prelude."""
        rec = self.ensure_current()
        if not rec.user_turns and text:
            entry = {"role": "ai", "text": text, "t": rec.t_offset()}
            rec.ai_prelude.append(entry)
            self._wal(rec, {"type": "ai", **entry})

    def on_coach_turn(
        self,
        *,
        user_text: str,
        reply_text: str,
        audio: tuple[int, Any] | None,
        words: Any,
        interrupted: bool,
        user_ts: float,
        reply_id: int | None = None,
    ) -> dict[str, Any] | None:
        if not (user_text or "").strip():
            return None
        rec = self.ensure_current("coach")
        with rec.lock:
            rec.practice = self.coach.session  # the PracticeSession this turn actually went into
            ti = len(rec.user_turns)
            clip_id = new_ulid() if audio is not None else None
            audio_s = None
            if audio is not None:
                from oral_coach.media import duration_s

                audio_s = duration_s(audio)
            turn = {
                "turn_index": ti,
                "user": {"text": user_text, "t_offset_s": rec.t_offset(user_ts), "audio_seconds": audio_s,
                         "clip_id": clip_id, "assessment": None},
                "ai": {"text": reply_text, "t_offset_s": rec.t_offset(), "interrupted": bool(interrupted),
                       "reply_id": reply_id},
                "silent_note_count": 0,
            }
            rec.user_turns.append(turn)
        self._wal(rec, {"type": "turn", **turn})
        self._tasks.put(lambda: self._process_turn(rec, turn, audio, words))
        return turn

    def _process_turn(self, rec: SessionRecord, turn: dict[str, Any], audio: Any, words: Any) -> None:
        ti = turn["turn_index"]
        clip_id = turn["user"]["clip_id"]
        if audio is not None and clip_id:
            try:
                self._save_clip(rec, clip_id, "user", ti, audio)
            except Exception as exc:  # noqa: BLE001
                self.log(f"[engine] clip encode failed: {type(exc).__name__}")
                turn["user"]["clip_id"] = None
        assessment = self._assess_turn(rec, ti, turn["user"]["text"], audio, words)
        if assessment is not None:
            turn["user"]["assessment"] = assessment
            rec.assessments[ti] = assessment
            self._wal(rec, {"type": "assessment", "turn_index": ti, "assessment": assessment})
            self._emit("assessment", session_id=rec.session_id, turn_index=ti, assessment=assessment)
        if self.hub is not None and getattr(self.hub, "enabled", False):
            self._upload_pending_clips(rec)
            self.hub.ingest_turn({"session_id": rec.session_id, **{k: v for k, v in turn.items()}})

    def _assess_turn(self, rec: SessionRecord, ti: int, text: str, audio: Any, words: Any) -> dict[str, Any] | None:
        assessor = getattr(self.coordinator, "assessor", None)
        if assessor is not None and audio is not None:
            from oral_coach.assess.service import AssessJob

            try:
                result = assessor.score_now(AssessJob(audio=audio, transcript=text, words=words,
                                                      utterance_id=f"{rec.session_id}#{ti}"))
                return result
            except Exception as exc:  # noqa: BLE001
                self.log(f"[engine] assessment failed: {type(exc).__name__}")
        if words:
            from oral_coach.assess.fluency import compute_fluency
            from oral_coach.assess.pronunciation import to_16k_mono
            from oral_coach.assess.schema import empty_assessment

            wave = to_16k_mono(audio) if audio is not None else None
            fl = compute_fluency(words, audio=wave, sample_rate=16000)
            return empty_assessment(utterance_id=f"{rec.session_id}#{ti}", transcript=text, reference_text=text,
                                    fluency=fl, scores={"total": None, "accuracy": None, "fluency": fl.get("score"),
                                                        "completeness": None}, validated_fluency=False,
                                    warnings=["pronunciation_disabled"])
        return None

    def _save_clip(self, rec: SessionRecord, clip_id: str, kind: str, ti: int | None, audio: tuple[int, Any]) -> ClipInfo:
        from oral_coach.media import duration_s, sha256_hex

        data = self.encode(audio)
        path = rec.directory / "clips" / f"{clip_id}.m4a"
        _atomic_write(path, data)
        info = ClipInfo(clip_id, kind, ti, path, sha256_hex(data), duration_s(audio))
        rec.clips[clip_id] = info
        return info

    def _upload_pending_clips(self, rec: SessionRecord, only: set[str] | None = None, attempts: int = 4) -> None:
        if self.hub is None or not getattr(self.hub, "enabled", False):
            return
        for info in list(rec.clips.values()):
            if info.uploaded or (only is not None and info.clip_id not in only):
                continue
            try:
                data = info.path.read_bytes()
            except OSError:
                continue
            info.uploaded = self.hub.ingest_blob(
                data, session_id=rec.session_id, clip_id=info.clip_id, kind=info.kind, turn_index=info.turn_index,
                duration_s=info.duration_s, sha256=info.sha256, attempts=attempts,
            )

    def on_silent_note(self, user_ordinal: int, count: int) -> None:
        rec = self.current
        if rec is None or count <= 0:
            return
        if 0 <= user_ordinal < len(rec.user_turns):
            rec.user_turns[user_ordinal]["silent_note_count"] += count
        self._emit("silent_note", session_id=rec.session_id, turn_index=user_ordinal, count=count)

    # ---------------------------------------------------------------- finish
    def finish(self, session_id: str, *, on_done: Callable[[SessionRecord], None] | None = None) -> str:
        """Returns ``generating`` / ``empty``; raises KeyError if ``session_id`` is not active."""
        with self._lock:
            rec = self.current
            if rec is None or rec.session_id != session_id or rec.status != "active":
                raise KeyError(session_id)
            if not self._has_content(rec):
                rec.status = "finalized"
                rec.review_status = "empty"
                self.current = None
                return "empty"
            self.current = None
            self._finish_async(rec, reason="user", shutdown_after=on_done)
            return "generating"

    def _finish_async(self, rec: SessionRecord, *, reason: str, shutdown_after: Callable[[SessionRecord], None] | None) -> None:
        rec.status = "finalizing"
        rec.review_status = "generating"
        if rec.mode == "coach":
            self.coach.reset_session()  # new talk goes to a fresh PracticeSession

        def _run() -> None:
            try:
                self.finalize_record(rec, reason=reason)
            finally:
                if shutdown_after is not None:
                    shutdown_after(rec)

        t = threading.Thread(target=_run, name=f"oral-finish-{rec.session_id[-6:]}", daemon=True)
        self._finishers.append(t)
        t.start()

    def finalize_record(self, rec: SessionRecord, *, reason: str, review_timeout: float = 180.0) -> dict[str, Any]:
        """Full (LLM) finalisation. Idempotent per record."""
        with rec.lock:
            if rec.status == "finalized" and rec.review is not None:
                return rec.review
            rec.status = "finalizing"
        rec.ended_at = rec.ended_at or time.time()
        self.drain(30.0)
        assessor = getattr(self.coordinator, "assessor", None)
        if assessor is not None:
            assessor.drain(10.0)
        report, err = self._make_report(rec, review_timeout)
        review = self._build_review(rec, report, with_extras=True, native_audio=True)
        rec.review = review
        rec.review_status = "ready" if report is not None else "failed"
        self._commit(rec, status="finalized" if report is not None else "partial", reason=reason,
                     review_error=err, ingest_attempts=3, ingest_timeout=30.0)
        rec.status = "finalized"
        self._emit("review_ready", session_id=rec.session_id, session_ids=[rec.session_id],
                   hub_saved=rec.hub_saved, status=rec.review_status)
        return review

    def checkpoint_pending(self, reason: str) -> None:
        """Save unfinished sessions before any network calls or waits for LLM workers."""
        with self._lock:
            records = list(self.records.values())
        for rec in records:
            if rec.status in ("active", "finalizing") and self._has_content(rec):
                try:
                    self._write_package(rec, status="partial", reason=reason, review_error="signal", checkpoint=True)
                except Exception as exc:  # one failed snapshot must not skip the other sessions
                    self.log(f"[engine] outbox checkpoint failed: {type(exc).__name__}")

    def finalize_for_shutdown(self, *, reason: str, fast: bool, budget_s: float) -> list[SessionRecord]:
        """Shutdown path: current session + any finish still running."""
        deadline = time.monotonic() + budget_s
        done: list[SessionRecord] = []
        with self._lock:
            rec = self.current
            self.current = None
        if rec is not None and rec.status == "active" and self._has_content(rec):
            if fast:
                rec.ended_at = time.time()
                rec.review = self._build_review(rec, None, with_extras=False, native_audio=False)
                rec.review_status = "failed"
                self._commit(rec, status="partial", reason=reason, review_error="signal", ingest_attempts=1,
                             ingest_timeout=5.0, upload=False)
                rec.status = "finalized"
            else:
                self.finalize_record(rec, reason=reason, review_timeout=max(10.0, deadline - time.monotonic() - 30))
            done.append(rec)
        if not fast:
            for t in list(self._finishers):
                t.join(max(0.0, deadline - time.monotonic()))
        return done

    # ----------------------------------------------------------- internals
    def _make_report(self, rec: SessionRecord, timeout: float) -> tuple[Any, str]:
        box: dict[str, Any] = {}

        def _run() -> None:
            try:
                if rec.mode == "duplex":
                    box["v"] = self.coordinator.finish_duplex_and_review(
                        scenario_key=rec.params.get("scenario") or "free_talk", save=True)
                else:
                    box["v"] = self.coach._review_generator.generate(rec.practice, paths=self.coordinator.paths,
                                                                    save=True)
            except Exception as exc:  # noqa: BLE001
                box["e"] = f"{type(exc).__name__}: {exc}"

        t = threading.Thread(target=_run, daemon=True)
        t.start()
        t.join(timeout)
        if t.is_alive():
            return None, f"timeout after {timeout:.0f}s"
        return box.get("v"), box.get("e", "")

    def _transcript(self, rec: SessionRecord, report: Any) -> list[dict[str, Any]]:
        if rec.mode == "duplex":
            out = []
            ui = 0
            turns = list(getattr(report, "turns", []) or [])
            t0 = turns[0].timestamp.timestamp() if turns else rec.started_at
            for t in turns:
                entry = {"role": "user" if t.role == "user" else "ai", "text": t.text, "zh": None,
                         "t": round(t.timestamp.timestamp() - t0, 2)}
                if t.role == "user":
                    entry["turn_index"] = ui
                    ui += 1
                out.append(entry)
            return out
        out = [dict(e, zh=None) for e in rec.ai_prelude]
        for turn in rec.user_turns:
            u, a = turn["user"], turn["ai"]
            out.append({"role": "user", "text": u["text"], "zh": None, "t": u["t_offset_s"],
                        "turn_index": turn["turn_index"], "clip_id": u.get("clip_id")})
            if a.get("text"):
                out.append({"role": "ai", "text": a["text"], "zh": rec.translations.get(a.get("reply_id") or -1),
                            "t": a["t_offset_s"]})
        return out

    def _corrections_turns(self, rec: SessionRecord, report: Any, transcript: list[dict[str, Any]]) -> list[int | None]:
        ordinal: dict[int, int] = {}
        practice_turns = list(getattr(rec.practice, "turns", []) or []) if rec.practice is not None else []
        n = 0
        for idx, t in enumerate(practice_turns):
            if t.role == "user":
                ordinal[idx] = n
                n += 1
        users = [(e["turn_index"], e["text"].lower()) for e in transcript if e.get("role") == "user"]
        out: list[int | None] = []
        for c in getattr(report, "corrections", []) or []:
            ti = ordinal.get(c.turn_index) if c.turn_index is not None else None
            if ti is None:
                key = (c.original or "").lower().strip(" .!?")[:40]
                ti = next((u for u, text in users if key and key in text), None)
            out.append(ti)
        return out

    def _build_review(self, rec: SessionRecord, report: Any, *, with_extras: bool, native_audio: bool) -> dict[str, Any]:
        from oral_coach.review_v4 import build_review

        transcript = self._transcript(rec, report)
        ct = self._corrections_turns(rec, report, transcript) if report is not None else []
        extras: dict[str, Any] = {}
        corrections = list(getattr(report, "corrections", []) or []) if report is not None else []
        if with_extras and report is not None:
            try:
                from oral_coach.llm_tasks import review_extras

                extras = review_extras(
                    self.coach._complete_review_text,
                    corrections=[{"original": c.original, "natural": c.natural} for c in corrections],
                    user_lines=[e["text"] for e in transcript if e.get("role") == "user"],
                    level=str(rec.params.get("level") or ""),
                )
            except Exception as exc:  # noqa: BLE001
                self.log(f"[engine] review extras failed: {type(exc).__name__}")
        native: dict[int, str] = {}
        if native_audio and corrections and hasattr(self.coach, "tts"):
            for i, c in enumerate(corrections[:20]):
                if not (c.natural or "").strip():
                    continue
                try:
                    audio = self.coach.tts.synthesize(c.natural, voice=self.coach.voice, speed=1.0)
                    clip_id = new_ulid()
                    ti = ct[i] if i < len(ct) else None
                    self._save_clip(rec, clip_id, "native", ti, audio)
                    native[i] = clip_id
                except Exception as exc:  # noqa: BLE001
                    self.log(f"[engine] native audio failed: {type(exc).__name__}")
                    break
        user_clips = {t["turn_index"]: t["user"]["clip_id"] for t in rec.user_turns if t["user"].get("clip_id")}
        ended = rec.ended_at or time.time()
        return build_review(
            session_id=rec.session_id, engine_id=self.engine_id, params=rec.params,
            started_at=_iso(rec.started_at), ended_at=_iso(ended), duration_s=ended - rec.started_at,
            transcript=transcript, report=report, corrections_turns=ct, assessments=dict(rec.assessments),
            extras=extras, native_clips=native, user_clips=user_clips, targets=rec.params.get("targets") or [],
        )

    def _session_body(self, rec: SessionRecord, *, status: str, reason: str) -> dict[str, Any]:
        return {"session_id": rec.session_id, "status": status, "reason": reason,
                "clips": sorted(c for c, clip in list(rec.clips.items()) if clip.path.exists()),
                "turns": [dict(t, session_id=rec.session_id) for t in rec.user_turns],
                "review": rec.review}

    def _write_package(self, rec: SessionRecord, *, status: str, reason: str, review_error: str = "",
                       checkpoint: bool = False) -> None:
        with rec.lock:
            # A normal finisher may already have saved a more complete review.
            if checkpoint and (rec.directory / "DONE").exists():
                return
            body = self._session_body(rec, status=status, reason=reason)
            if checkpoint and body["review"] is None:
                body["review"] = self._build_review(rec, None, with_extras=False, native_audio=False)
            body["review_error"] = review_error
            payload = {"protocol": 1, "engine_id": self.engine_id, **body}
            _atomic_write(rec.directory / "session.json", json.dumps(payload, ensure_ascii=False, indent=1).encode("utf-8"))
            _atomic_write(rec.directory / "DONE", b"")

    def _commit(self, rec: SessionRecord, *, status: str, reason: str, review_error: str, ingest_attempts: int,
                ingest_timeout: float, upload: bool = True) -> None:
        self._write_package(rec, status=status, reason=reason, review_error=review_error)  # outbox first
        if self.hub is None or not getattr(self.hub, "enabled", False):
            return
        if upload:
            self._upload_pending_clips(rec)
        body = self._session_body(rec, status=status, reason=reason)
        res = self.hub.ingest_session(body, attempts=ingest_attempts, timeout=ingest_timeout)
        if not res.get("ok") and res.get("missing") and upload:
            for cid in res["missing"]:
                if cid in rec.clips:
                    rec.clips[cid].uploaded = False
            self._upload_pending_clips(rec, only=set(res["missing"]))
            res = self.hub.ingest_session(body, attempts=1, timeout=ingest_timeout)
        if res.get("ok"):
            rec.hub_saved = True
            _atomic_write(rec.directory / "HUB_SAVED", b"")

    # ----------------------------------------------------------------- query
    def get(self, session_id: str) -> SessionRecord | None:
        return self.records.get(session_id) if is_ulid(session_id) else None

    def clip_path(self, session_id: str, clip_id: str) -> Path | None:
        rec = self.get(session_id)
        if rec is None or not is_ulid(clip_id) or clip_id not in rec.clips:
            return None
        p = rec.clips[clip_id].path
        return p if p.is_file() else None
