"""Engine runtime: v4.0 browser API, lifecycle glue, hub reporting, finalize and exit.

Stage 2 of ``python -m oral_coach.engine`` and cell 4 of the notebook. Routes added under
``/avatar/api`` (all behind :class:`~oral_coach.engine.auth.EngineGuard`; contract in
docs/protocol.md §5): ``health``, ``engine/status|keepalive|shutdown|login-ticket``,
``session/start|finish``, ``session/{id}/review``, ``session/{id}/clips/{clip}``,
``translate``, ``tts``, ``help``, ``assess``, ``assessments``.
"""

from __future__ import annotations

import asyncio
import base64
import io
import os
import shutil
import signal
import subprocess
import sys
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from oral_coach.engine.auth import LOGIN_PATH, LOGIN_TICKET_TTL_S, error_body, make_ticket
from oral_coach.engine.config import EngineConfig
from oral_coach.engine.hub_client import HubClient
from oral_coach.engine.lifecycle import REASON_ERROR, REASON_SIGTERM, REASON_USER, Lifecycle, Watchdog

try:  # FastAPI resolves the string annotations below from these module globals
    from fastapi import Request  # noqa: F401
except ImportError:  # pragma: no cover - module must import without fastapi
    Request = Any  # type: ignore[assignment,misc]

SRS_PASS_THRESHOLD = 80  # owner: read-aloud >= 80 counts as "remembered" -- only when validated
LLM_TIMEOUT_S = 20.0
FINALIZE_DELAY_S = 1.5  # let the last SSE frames (review_ready / stopped) reach the browser
Log = Callable[[str], None]


def iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, tz=timezone.utc).isoformat(timespec="seconds")


def default_outbox_dir(cfg: EngineConfig, storage_root: Path | None) -> Path | None:
    """``ORAL_OUTBOX_DIR`` > runner outputs (synced to Drive by the launcher) > Drive root."""
    if cfg.outbox_dir is not None:
        return cfg.outbox_dir
    out = os.environ.get("AUTOLAB_OUT_DIR")
    if out:
        return Path(out) / "oral-coach" / "outbox"
    if storage_root is not None:
        return Path(storage_root) / "outbox"
    return None


def guard_options(cfg: EngineConfig, lifecycle: Lifecycle | None,
                  self_origins: Callable[[], list[str]] | None = None) -> dict[str, Any]:
    tokens = cfg.client_tokens()
    return {
        "token_provider": (lambda: tokens),
        "allowed_origins": cfg.allowed_origins,
        "auth_required": cfg.auth_required,
        "expires_at": cfg.expires_at,
        "on_activity": lifecycle.touch if lifecycle is not None else None,
        "secure_cookie": cfg.share,
        "self_origins": self_origins,
    }


def decode_audio_bytes(data: bytes) -> tuple[int, Any]:
    """WAV/FLAC/OGG via soundfile; anything else (webm/m4a from MediaRecorder) via ffmpeg."""
    import numpy as np

    try:
        import soundfile as sf  # type: ignore[import-not-found]

        pcm, sr = sf.read(io.BytesIO(data), dtype="float32")
        return int(sr), pcm
    except Exception:
        pass
    if shutil.which("ffmpeg"):
        proc = subprocess.run(
            ["ffmpeg", "-hide_banner", "-loglevel", "error", "-i", "pipe:0", "-f", "f32le", "-ac", "1", "-ar", "16000", "pipe:1"],
            input=data, capture_output=True, timeout=30, check=False,
        )
        if proc.returncode == 0 and proc.stdout:
            return 16000, np.frombuffer(proc.stdout, dtype="<f4").copy()
    import wave

    with wave.open(io.BytesIO(data), "rb") as wav:
        sr = wav.getframerate()
        frames = wav.readframes(wav.getnframes())
        width = wav.getsampwidth()
        ch = wav.getnchannels()
    if width != 2:
        raise ValueError("unsupported audio")
    arr = np.frombuffer(frames, dtype="<i2").astype(np.float32) / 32768.0
    if ch > 1:
        arr = arr.reshape(-1, ch).mean(axis=1)
    return int(sr), arr


def compact_assessment(result: dict[str, Any]) -> dict[str, Any]:
    """docs/protocol.md §5.4 response shape (+ the full JSON under ``assessment``)."""
    scores = result.get("scores") or {}
    overall = scores.get("total")
    fluency = result.get("fluency") or {}
    validated = bool(result.get("validated"))
    passed = None
    if validated and overall is not None and result.get("mode") == "read_aloud":
        passed = overall >= SRS_PASS_THRESHOLD
    return {
        "overall": overall,
        "accuracy": scores.get("accuracy"),
        "fluency": scores.get("fluency"),
        "completeness": scores.get("completeness"),
        "wpm": fluency.get("wpm"),
        "words": [
            {"w": w["w"], "score": w["score"],
             "phonemes": [{"ipa": p["ipa"], "heard": p["heard"], "score": p["score"]} for p in w["phonemes"]]}
            for w in result.get("words", [])
        ],
        "validated": validated,
        "validated_fluency": bool(result.get("validated_fluency")),
        "srs": {"pass_threshold": SRS_PASS_THRESHOLD, "passed": passed},
        "fluency_metrics": fluency or None,
        "assessment": result,
    }


class EngineRuntime:
    """Glue between the launched app, sessions, the lifecycle and oral-hub."""

    def __init__(
        self,
        cfg: EngineConfig,
        *,
        hub: HubClient | None = None,
        lifecycle: Lifecycle | None = None,
        log: Log = print,
        exit_fn: Callable[[int], None] | None = None,
        outbox_dir: Path | None = None,
    ) -> None:
        self.cfg = cfg
        self.log = log
        self.lifecycle = lifecycle or Lifecycle(cfg)
        self.hub = hub or HubClient(cfg.hub_url, cfg.engine_id, cfg.hub_auth(), log=log)
        self.exit_fn = exit_fn
        self.outbox_dir = outbox_dir
        self.coordinator: Any = None
        self.assess_decision: Any = None  # oral_coach.assess.gate.AssessDecision (ORAL_ASSESS=auto|1|0)
        self.controller: Any = None
        self.launched: Any = None
        self.sessions: Any = None
        self.ready = False
        self.final_result: dict[str, Any] | None = None
        self.watchdog: Watchdog | None = None
        self._finalized = threading.Event()
        self._final_lock = threading.Lock()

    # ------------------------------------------------------------------ stages
    def stage(self, stage: str, *, progress: float | None = None, message: str = "", detail: dict[str, Any] | None = None) -> None:
        self.lifecycle.stage = stage
        if stage == "ready":
            self.ready = True
        if self.watchdog is not None and stage not in ("deps", "weights"):
            self.watchdog.stage(None)
        self.hub.stage(stage, progress=progress, message=message, detail=detail)
        if self.controller is not None:
            try:
                self.controller.bus.publish("engine_stage", stage=stage, progress=progress, message=message)
            except Exception:
                pass

    def start_watchdog(self) -> Watchdog:
        def _fire(reason: str) -> None:
            self.log(f"[engine] watchdog fired: {reason}")
            try:
                self.hub.stage("error", message=reason, detail={"code": "watchdog" if reason == "watchdog" else "stage_timeout"})
            finally:
                (self.exit_fn or os._exit)(1)

        self.watchdog = Watchdog(self.cfg.deadline, on_fire=_fire).start()
        return self.watchdog

    # ------------------------------------------------------------------ wiring
    def self_origins(self) -> list[str]:
        launched = self.launched
        return [u for u in (getattr(launched, "share_url", None), getattr(launched, "local_url", None)) if u]

    def guard(self) -> dict[str, Any]:
        return guard_options(self.cfg, self.lifecycle, self.self_origins)

    def on_app_ready(self, app: Any, controller: Any) -> None:
        from oral_coach.session_v4 import SessionManager

        self.controller = controller
        coach = self.coordinator.coach
        controller.activity_hook = self.lifecycle.touch
        coach.activity_hook = self.lifecycle.touch
        self.lifecycle.publish = controller.bus.publish
        outbox = self.outbox_dir or default_outbox_dir(self.cfg, self.coordinator.paths.root_dir) or Path("outbox")
        self.sessions = SessionManager(
            engine_id=self.cfg.engine_id, outbox_root=outbox, coordinator=self.coordinator,
            hub=self.hub, publish=controller.bus.publish, log=self.log,
        )
        coach.turn_hook = self.sessions.on_coach_turn
        coach.ai_line_hook = self.sessions.on_ai_line
        controller.coach_event_hooks.append(self._on_coach_event)
        controller.config_extras = self.config_extras
        app.include_router(self.build_router())

    def config_extras(self) -> dict[str, Any]:
        return {
            "engine_id": self.cfg.engine_id,
            "capabilities": self.capabilities(),
            "limits": {"idle_timeout_s": self.cfg.idle_timeout_s, "hard_limit_s": self.cfg.hard_limit_s,
                       "deadline": iso(self.cfg.deadline), "extendable": False},
            "active_session": self.sessions.active_session_id() if self.sessions else None,
            "assessment": self.assessment_info(),
        }

    def assessment_info(self) -> dict[str, Any]:
        """Whether pronunciation assessment is on and why (``/api/config``, status, register)."""
        d = self.assess_decision
        info: dict[str, Any] = d.public() if d is not None else {
            "enabled": False, "mode": self.cfg.assess_mode, "reason": "undecided", "message": "", "phoneme_model": None,
            "head_version": None, "validated": False}
        assessor = getattr(self.coordinator, "assessor", None)
        state = str(getattr(assessor, "load_state", "")) if assessor is not None else "none"
        info["model_state"] = state  # idle (lazy / unloaded for Duplex) | loading | ready | error | none
        info["loaded"] = state == "ready"
        if self.coordinator is not None and d is not None and d.enabled and (assessor is None or state == "error"):
            # decided "on" but the model is not usable: report it as off, with the real reason
            info.update(enabled=False, validated=False, reason="load_failed",
                        message="评测模型加载失败（依赖导入或模型加载出错）")
            err = getattr(assessor, "last_error", "") if assessor is not None else ""
            if err:
                info["error"] = str(err)[:200]
        return info

    def capabilities(self) -> dict[str, Any]:
        coord = self.coordinator
        return {"coach": True, "duplex": bool(coord is not None and coord.config.duplex.enabled),
                "assess": getattr(coord, "assessor", None) is not None, "help": True, "translate": True, "tts": True}

    def _on_coach_event(self, event_type: str, payload: dict[str, Any]) -> bool:
        if event_type == "silent_note" and self.sessions is not None:
            self.sessions.on_silent_note(int(payload.get("user_turn", -1)), int(payload.get("count", 0)))
            return True
        if event_type == "reply_end" and self.sessions is not None:
            rec = self.sessions.current
            text = str(payload.get("text") or "")
            if rec is not None and rec.params.get("auto_translate") and text and not payload.get("interrupted"):
                threading.Thread(target=self._translate_reply, args=(rec, payload.get("reply_id"), text),
                                 daemon=True).start()
        return False

    def _translate_reply(self, rec: Any, reply_id: Any, text: str) -> None:
        from oral_coach.llm import SentenceChunker
        from oral_coach.llm_tasks import translate_to_zh

        chunker = SentenceChunker(min_chars=18)
        sentences = chunker.feed(text) + chunker.flush()
        parts = []
        for i, sentence in enumerate(sentences or [text]):
            try:
                zh = translate_to_zh(self.coordinator.coach._complete_review_text, sentence)
            except Exception:
                return
            parts.append(zh)
            self.controller.bus.publish("translation", reply_id=reply_id, sentence_index=i, zh=zh)
        if reply_id is not None:
            rec.translations[int(reply_id)] = "".join(parts)

    def status(self) -> dict[str, Any]:
        st = self.lifecycle.status()
        if self.coordinator is not None and hasattr(self.coordinator, "warmup_status"):
            st["warmup"] = self.coordinator.warmup_status()
        assessor = getattr(self.coordinator, "assessor", None)
        if assessor is not None:
            st["assessment"] = assessor.status()
        st["assess_decision"] = self.assessment_info()
        if self.sessions is not None:
            st["active_session"] = self.sessions.active_session_id()
        from oral_coach.engine.auth import SEEN_HOSTS

        st["seen_hosts"] = list(SEEN_HOSTS)
        try:
            st.update({k: v for k, v in self._heartbeat_extra().items() if k not in st})
        except Exception:
            pass
        return st

    # ------------------------------------------------------------------ routes
    def build_router(self) -> Any:
        from fastapi import APIRouter
        from fastapi.concurrency import run_in_threadpool
        from fastapi.responses import FileResponse, JSONResponse

        router = APIRouter(prefix="/avatar/api")
        rt = self

        def err(status: int, code: str, message: str | None = None, **extra: Any) -> Any:
            return JSONResponse(dict(error_body(code, message), **extra), status_code=status)

        async def body_of(request: Request) -> dict[str, Any]:
            try:
                data = await request.json()
            except Exception:
                return {}
            return data if isinstance(data, dict) else {}

        async def llm(fn: Callable[[], Any]) -> Any:
            return await asyncio.wait_for(run_in_threadpool(fn), timeout=LLM_TIMEOUT_S)

        @router.get("/health")
        def _health() -> Any:
            warmup = rt.coordinator.warmup_status() if hasattr(rt.coordinator, "warmup_status") else None
            return {"ok": True, "engine_id": rt.cfg.engine_id, "ready": rt.ready, "warmup": warmup}

        @router.get("/engine/status")
        def _status() -> Any:
            return rt.status()

        @router.post("/engine/keepalive")
        def _keepalive() -> Any:
            st = rt.lifecycle.status()  # the guard already counted this request as activity
            return {"ok": True, "idle_shutdown_in_s": st["idle_shutdown_in_s"],
                    "hard_remaining_s": st["hard_remaining_s"], "extendable": False}

        @router.post("/engine/shutdown")
        def _shutdown() -> Any:
            first = rt.lifecycle.request_shutdown(REASON_USER)
            return JSONResponse({"ok": True, "accepted": first, "stage": "stopping"}, status_code=202)

        @router.post("/engine/login-ticket")
        def _login_ticket() -> Any:
            if not rt.cfg.has_secret:
                return err(400, "no_token_in_dev_mode", "开发模式未配置令牌")
            ticket = make_ticket(rt.cfg.engine_token(), scope="login")
            return {"ok": True, "ticket": ticket, "expires_in": LOGIN_TICKET_TTL_S,
                    "login_url": f"{LOGIN_PATH}?ticket={ticket}&next=%2F"}

        # ------------------------------------------------------------ sessions
        @router.post("/session/start")
        async def _session_start(request: Request) -> Any:
            data = await body_of(request)
            ctrl = rt.controller
            if data.get("character"):
                ctrl.select_character(str(data["character"]))
            mode = "duplex" if data.get("mode") == "duplex" else "coach"
            if mode != ctrl.mode:
                res = ctrl.select_mode(mode)
                if not res.get("ok"):
                    return err(409, "duplex_disabled", str(res.get("error") or "Duplex 不可用"))
            if data.get("scenario"):
                ctrl.select_scenario(str(data["scenario"]))
            params = {k: data.get(k) for k in ("character", "scenario", "level", "speed", "custom_prompt",
                                                "auto_translate", "targets")}
            params["mode"] = mode
            params["character"] = params["character"] or ctrl.character.id
            params["scenario"] = params["scenario"] or ctrl.scenario_key
            if not isinstance(params.get("targets"), list):
                params["targets"] = []
            rec = await run_in_threadpool(rt.sessions.start, params)
            return {"ok": True, "session_id": rec.session_id, "mode": rec.mode, "scenario": rec.params.get("scenario"),
                    "targets": [{"item_id": t.get("item_id"), "expression": t.get("expression")}
                                for t in rec.params.get("targets") or []],
                    "started_at": iso(rec.started_at)}

        @router.post("/session/finish")
        async def _session_finish(request: Request) -> Any:
            data = await body_of(request)
            sid = str(data.get("session_id") or "")
            shutdown = bool(data.get("shutdown"))
            on_done = (lambda _rec: rt.lifecycle.request_shutdown(REASON_USER)) if shutdown else None
            try:
                status = rt.sessions.finish(sid, on_done=on_done)
            except KeyError:
                return err(409, "session_not_active", "这个会话不是当前进行中的会话")
            if status == "empty":
                if shutdown:
                    rt.lifecycle.request_shutdown(REASON_USER)
                return {"ok": True, "session_id": sid, "review_status": "empty"}
            return JSONResponse({"ok": True, "session_id": sid, "review_status": "generating"}, status_code=202)

        @router.get("/session/{session_id}/review")
        def _session_review(session_id: str) -> Any:
            rec = rt.sessions.get(session_id)
            if rec is None:
                return err(404, "session_not_found")
            status = {"ready": "ready", "failed": "failed"}.get(rec.review_status, "generating")
            return {"ok": True, "status": status, "hub_saved": rec.hub_saved, "review": rec.review}

        @router.get("/session/{session_id}/clips/{clip_id}")
        def _session_clip(session_id: str, clip_id: str) -> Any:
            path = rt.sessions.clip_path(session_id, clip_id)
            if path is None:
                return err(404, "clip_not_found")
            return FileResponse(path, media_type="audio/mp4", headers={"Cache-Control": "private, max-age=3600"})

        # ------------------------------------------------------------- helpers
        @router.post("/translate")
        async def _translate(request: Request) -> Any:
            from oral_coach.llm_tasks import translate_to_zh

            text = str((await body_of(request)).get("text") or "").strip()
            if not text:
                return err(400, "empty_text")
            try:
                zh = await llm(lambda: translate_to_zh(rt.coordinator.coach._complete_review_text, text[:500]))
            except asyncio.TimeoutError:
                return err(503, "busy", "大模型正忙，请稍后再试")
            return {"ok": True, "zh": zh}

        @router.post("/tts")
        async def _tts(request: Request) -> Any:
            from oral_coach.media import data_url, duration_s, encode_m4a

            data = await body_of(request)
            text = str(data.get("text") or "").strip()[:300]
            if not text:
                return err(400, "empty_text")
            try:
                speed = float(min(1.2, max(0.5, float(data.get("speed") or 0.7))))
            except (TypeError, ValueError):
                speed = 0.7
            coach = rt.coordinator.coach
            voice = str(data.get("voice") or coach.voice)
            audio = await run_in_threadpool(coach.tts.synthesize, text, voice=voice, speed=speed)
            m4a = await run_in_threadpool(encode_m4a, audio)
            return {"ok": True, "audio": data_url(m4a), "duration_s": duration_s(audio)}

        @router.post("/help")
        async def _help(request: Request) -> Any:
            from oral_coach.llm_tasks import help_me_say
            from oral_coach.media import data_url, encode_m4a

            if rt.controller.mode == "duplex":
                return err(409, "not_in_duplex", "全双工模式下不能用“帮我说”")
            data = await body_of(request)
            text_zh = str(data.get("text_zh") or "").strip()
            coach = rt.coordinator.coach
            if not text_zh:
                text_zh = next((t.text for t in reversed(coach.session.turns) if t.role == "user"), "")
            if not text_zh:
                return err(400, "empty_text", "没有可以帮你说的内容")
            level = str((rt.sessions.current.params.get("level") if rt.sessions.current else None) or "B1")
            try:
                result = await llm(lambda: help_me_say(coach._complete_review_text, text_zh, level=level))
            except asyncio.TimeoutError:
                return err(503, "busy", "大模型正忙，请稍后再试")
            for opt in result["options"]:
                try:
                    audio = await run_in_threadpool(coach.tts.synthesize, opt["en"], voice=coach.voice, speed=0.9)
                    opt["audio"] = data_url(await run_in_threadpool(encode_m4a, audio))
                except Exception:
                    opt["audio"] = None
            return {"ok": True, **result}

        # ----------------------------------------------------------- assessment
        @router.get("/assessments")
        def _assessments() -> Any:
            rec = rt.sessions.current if rt.sessions else None
            return {"assessments": [rec.assessments[k] for k in sorted(rec.assessments)] if rec else []}

        @router.post("/assess")
        async def _assess(request: Request) -> Any:
            """multipart (``audio`` file + ``reference_text``) or JSON (``audio`` data URL)."""
            from oral_coach.assess.service import AssessJob

            ctype = request.headers.get("content-type", "")
            try:
                if ctype.startswith("multipart/form-data"):
                    form = await request.form()
                    upload = form.get("audio")
                    raw = await upload.read() if hasattr(upload, "read") else b""
                    ref = str(form.get("reference_text") or "")
                    transcript = str(form.get("transcript") or "")
                else:
                    payload = await body_of(request)
                    data = str(payload.get("audio", ""))
                    raw = base64.b64decode(data.split(",", 1)[1] if data.startswith("data:") else data, validate=True)
                    ref = str(payload.get("reference_text", ""))
                    transcript = str(payload.get("transcript", ""))
                audio = await run_in_threadpool(decode_audio_bytes, raw)
            except Exception:
                return err(400, "bad_audio", "音频无法解析")
            ref = ref.strip()
            assessor = getattr(rt.coordinator, "assessor", None)
            stt = getattr(rt.coordinator, "stt", None)
            words = None
            if (assessor is None or not ref) and not transcript and stt is not None and hasattr(stt, "transcribe_words"):
                transcript, words = await run_in_threadpool(stt.transcribe_words, audio)
            if assessor is None:
                result = await run_in_threadpool(_fluency_only, audio, transcript or ref, words, ref)
            else:
                job = AssessJob(audio=audio, reference_text=ref, transcript=transcript, words=words,
                                mode="read_aloud" if ref else "free")
                result = await run_in_threadpool(assessor.score_now, job)
            return {"ok": True, **compact_assessment(result)}

        return router

    # ---------------------------------------------------------------- finalize
    def finalize(self, reason: str) -> dict[str, Any]:
        """Finalize sessions (outbox first) -> stage "stopped". Idempotent."""
        with self._final_lock:
            if self._finalized.is_set():
                return self.final_result or {}
            budget = self.lifecycle.budget()
            if budget.fast and self.sessions is not None:
                self.sessions.checkpoint_pending(reason)
            self.stage("stopping", message=f"收尾中：{reason}")
            done: list[Any] = []
            if self.sessions is not None:
                try:
                    done = self.sessions.finalize_for_shutdown(reason=reason, fast=budget.fast, budget_s=budget.total_s)
                except Exception as exc:  # noqa: BLE001
                    self.log(f"[engine] session finalize error: {type(exc).__name__}: {exc}")
            recs = list(self.sessions.records.values()) if self.sessions is not None else []
            summary = [{"session_id": r.session_id, "hub_saved": r.hub_saved} for r in recs if r.review_status != "empty"
                       and (r.status in ("finalizing", "finalized") or r.user_turns)]
            self.final_result = {"reason": reason, "sessions": summary, "finalized_now": [r.session_id for r in done]}
            self.stage("stopped", message=reason, detail={"reason": reason, "sessions": summary})
            self._finalized.set()
            return self.final_result

    # -------------------------------------------------------------------- run
    def install_signal_handlers(self) -> None:
        def _term(_signum: int, _frame: Any) -> None:
            # Bound even a blocked HTTP call or SIGTERM during normal shutdown.
            timer = threading.Timer(19.0, self.exit_fn or os._exit, args=(0,))
            timer.daemon = True
            timer.start()
            if not self.lifecycle.request_shutdown(REASON_SIGTERM) and self.sessions is not None:
                threading.Thread(target=self.sessions.checkpoint_pending, args=(REASON_SIGTERM,), daemon=True).start()

        try:
            signal.signal(signal.SIGTERM, _term)
        except ValueError:  # not in the main thread (e.g. notebook helper threads)
            pass

    def register(self, share_url: str | None, local_url: str = "") -> None:
        cfg = self.cfg
        coord = self.coordinator
        info = {
            "auth_mode": cfg.auth_mode,
            "versions": {"oral_coach": _package_version(), "protocol": 1},
            "gpu": getattr(getattr(getattr(coord, "config", None), "gpu", None), "name", ""),
            "limits": {"idle_timeout_s": cfg.idle_timeout_s, "hard_limit_s": cfg.hard_limit_s,
                       "started_at": iso(cfg.started_at), "deadline": iso(cfg.deadline), "extendable": False},
            "capabilities": self.capabilities(),
            "assessment": self.assessment_info(),
        }
        if share_url:
            self.hub.register(share_url, info)
            self.log(f"[engine] registered: {share_url}")
        else:
            self.log(f"[engine] no share URL (local only): {local_url}")

    def serve_forever(self, *, poll: float = 1.0) -> int:
        """Block until shutdown is requested, then finalize and exit (code 0)."""
        self.lifecycle.run_timers()
        self.lifecycle.run_heartbeat(self.hub.heartbeat, extra=self._heartbeat_extra)
        while self.lifecycle.wait(poll) is None:
            pass
        reason = self.lifecycle.reason or REASON_ERROR
        self.log(f"[engine] shutting down: {reason}")
        try:
            self.finalize(reason)
        except Exception as exc:  # noqa: BLE001
            self.log(f"[engine] finalize error: {type(exc).__name__}: {exc}")
            self.hub.stage("error", message="finalize error")
        if not self.lifecycle.budget().fast:
            time.sleep(FINALIZE_DELAY_S)
        self._close_app()
        sys.stdout.flush()
        sys.stderr.flush()
        (self.exit_fn or os._exit)(0)
        return 0

    def _heartbeat_extra(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        coord = self.coordinator
        if coord is not None and hasattr(coord, "warmup_status"):
            w = coord.warmup_status()
            out["warmup"] = {"state": w.get("state"), "progress": w.get("progress")}
        if self.controller is not None:
            out["conversation_state"] = getattr(self.controller, "state", "")
            out["mode"] = getattr(self.controller, "mode", "")
            try:
                perf = self.controller.duplex_perf()
                out["rtf"] = perf.get("rtf") if perf else None
            except Exception:
                out["rtf"] = None
        out["active_session"] = self.sessions.active_session_id() if self.sessions is not None else None
        try:
            import torch  # type: ignore[import-not-found]

            if torch.cuda.is_available():
                free, total = torch.cuda.mem_get_info()
                out["gpu_mem_used_mb"] = round((total - free) / 2**20)
        except Exception:
            pass
        return out

    def _close_app(self) -> None:
        demo = getattr(self.launched, "demo", None)
        if demo is None:
            return
        t = threading.Thread(target=demo.close, daemon=True)
        t.start()
        t.join(1.0 if self.lifecycle.budget().fast else 10.0)


def _fluency_only(audio: Any, transcript: str, words: Any, reference_text: str) -> dict[str, Any]:
    """``ORAL_ASSESS=0``: objective fluency metrics from Whisper word timestamps only."""
    from oral_coach.assess.fluency import compute_fluency
    from oral_coach.assess.pronunciation import to_16k_mono
    from oral_coach.assess.schema import MODE_FREE, MODE_READ_ALOUD, empty_assessment

    fl = compute_fluency(words or [], audio=to_16k_mono(audio), sample_rate=16000) if words else None
    return empty_assessment(
        mode=MODE_READ_ALOUD if reference_text else MODE_FREE, reference_text=reference_text or transcript,
        reference_source="given" if reference_text else "asr", transcript=transcript, fluency=fl,
        scores={"total": None, "accuracy": None, "fluency": fl.get("score") if fl else None, "completeness": None},
        validated_fluency=False, warnings=["pronunciation_disabled"],
    )


def _package_version() -> str:
    try:
        from oral_coach import __version__

        return __version__
    except Exception:
        return "?"


def watch_warmup(runtime: Any, coordinator: Any) -> None:
    """Forward LLM warm-up progress as ``warmup`` stages; ``ready`` when done."""
    last = {"t": 0.0, "p": -1.0, "done": False}

    def _listener(status: dict[str, Any]) -> None:
        if last["done"]:
            return
        state = status.get("state")
        if state in ("ready", "error", "skipped", "idle"):
            last["done"] = True
            detail = {"llm": state}
            if state == "error":
                detail["message"] = str(status.get("message", ""))[:200]
            runtime.stage("ready", progress=1.0, message="引擎就绪，可以开始对话", detail=detail)
            return
        p = float(status.get("progress") or 0.0)
        now = time.monotonic()
        if now - last["t"] >= 2.0 or p - last["p"] >= 0.1:
            last["t"], last["p"] = now, p
            runtime.stage("warmup", progress=p, message=str(status.get("message", ""))[:120])

    # Always report a "warmup" stage before "ready" (PROTOCOL §4.2: gpu -> deps -> weights -> warmup
    # -> ready), also when the LLM finished loading while Gradio was starting (Colab job A).
    status = coordinator.warmup_status() if hasattr(coordinator, "warmup_status") else {}
    p0 = float(status.get("progress") or 0.0) if status.get("state") != "ready" else 1.0
    runtime.stage("warmup", progress=p0, message=str(status.get("message") or "Coach 大模型预热中")[:120])
    last["t"], last["p"] = time.monotonic(), p0
    if hasattr(coordinator, "add_warmup_listener"):
        coordinator.add_warmup_listener(_listener)
    else:
        runtime.stage("ready", progress=1.0, message="引擎就绪")
