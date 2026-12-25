"""Anime VRM avatar video-practice frontend (v2) served next to the classic Gradio UI.

Exposure strategy (no ngrok / cloudflared / SSH / third-party tunnels):

1. The classic Gradio Blocks UI is launched with Gradio's own ``share=True`` and
   ``prevent_thread_lock=True``. Gradio's share link is a reverse proxy to the *whole*
   local Gradio FastAPI server, not just the Blocks page.
2. Right after launch we attach extra routes to that same FastAPI app
   (``demo.app``): ``/avatar/`` (our three.js + three-vrm page), ``/avatar/static``,
   ``/avatar/api/*`` (REST + SSE) and the two FastRTC streams mounted the official
   way with ``Stream.mount(app, path="/avatar/coach" | "/avatar/duplex")``. Gradio 5
   has no catch-all route at ``/``, so these paths are reachable through
   ``https://xxxx.gradio.live/avatar/`` as well as locally / via the Colab proxy.
3. The Gradio root page stays as the fallback entry and shows a link to ``/avatar/``.

Heavy dependencies (fastapi, fastrtc, gradio) are imported lazily inside functions so
this module imports fine in the bare test environment.
"""


# NOTE: no `from __future__ import annotations` here: FastAPI must see the real `Request`
# class on route handlers whose imports are local to build_avatar_router().
import base64
import io
import threading
import time
import wave
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

import numpy as np

from oral_coach.characters import (
    LIVE2D_MOBILE_TEXTURE_DIR,
    RENDERERS,
    WEB_DIR,
    Character,
    get_character,
    load_characters,
    resolve_live2d_model,
    resolve_vrm_path,
)
from oral_coach.coordinator import ModelCoordinator
from oral_coach.emotion import EMOTIONS
from oral_coach.events import EventBus
from oral_coach.live2d_assets import (
    CUBISM_CORE_FILENAME,
    GZIP_SUFFIXES,
    find_cubism_core,
    gzip_sidecar,
    mobile_textures_ready,
)
from oral_coach.sprite2d import SPRITE_MEDIA_TYPES, attribution_text, public_manifest, resolve_sprite2d_pack
from oral_coach.prompts import DEFAULT_SCENARIO_KEY, SCENARIOS
from oral_coach.session import list_saved_sessions

AVATAR_PREFIX = "/avatar"
Mode = str  # "coach" | "duplex"
CUBISM_CORE_STATIC = f"static/vendor/{CUBISM_CORE_FILENAME}"
# Files a Live2D model directory may serve (no scripts, nothing outside the model dir).
LIVE2D_MEDIA_TYPES: dict[str, str] = {
    ".json": "application/json",
    ".moc3": "application/octet-stream",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".webp": "image/webp",
}


def encode_wav_data_url(audio: tuple[int, np.ndarray] | None) -> str | None:
    """Encode float/int PCM as a base64 ``data:audio/wav`` URL (16-bit mono)."""
    if audio is None:
        return None
    sample_rate, pcm = audio
    arr = np.asarray(pcm)
    if arr.size == 0:
        return None
    if arr.ndim > 1:
        arr = arr.reshape(-1) if 1 in arr.shape else arr.mean(axis=-1)
    if np.issubdtype(arr.dtype, np.integer):
        arr = arr.astype(np.float32) / float(np.iinfo(arr.dtype).max)
    arr = np.clip(arr.astype(np.float32), -1.0, 1.0)
    int16 = (arr * 32767.0).astype("<i2")
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(int(sample_rate))
        wav.writeframes(int16.tobytes())
    return "data:audio/wav;base64," + base64.b64encode(buf.getvalue()).decode("ascii")


class AvatarController:
    """Server-side state of the avatar page (single user, like the rest of oral-coach)."""

    def __init__(
        self,
        coordinator: ModelCoordinator,
        *,
        bus: EventBus | None = None,
        characters: dict[str, Character] | None = None,
        character_id: str | None = None,
        scenario_key: str | None = None,
    ) -> None:
        self.coordinator = coordinator
        self.paths = coordinator.paths
        self.bus = bus or EventBus()
        self.config_warnings: list[str] = []
        self.characters = characters or load_characters(
            override_dir=self.paths.root_dir / "characters",
            warnings=self.config_warnings,
        )
        self._lock = threading.RLock()
        self.scenario_key = scenario_key or coordinator.coach.session.scenario_key or DEFAULT_SCENARIO_KEY
        self.mode: Mode = "coach"
        self.state = "idle"
        self._last_perf_publish = 0.0
        # v4 engine hooks: idle-timer activity ("audio" / "api") and assessment results.
        self.activity_hook: Callable[[str], None] | None = None
        self.coach_event_hooks: list[Callable[[str, dict[str, Any]], bool]] = []  # True = consumed
        self._duplex_voiced_s = 0.0
        self.config_extras: Callable[[], dict[str, Any]] | None = None  # v4 engine: engine_id, limits...
        self.character = get_character(self.characters, character_id)
        coordinator.coach.event_sink = self._on_coach_event
        self.select_character(self.character.id, announce=False)
        if hasattr(coordinator, "add_warmup_listener"):
            coordinator.add_warmup_listener(self._on_warmup)

    def _on_warmup(self, status: dict[str, Any]) -> None:
        self.bus.publish("warmup", warmup=status)

    # ------------------------------------------------------------------ events
    def _on_coach_event(self, event_type: str, payload: dict[str, Any]) -> None:
        consumed = False
        for hook in list(self.coach_event_hooks):
            try:
                consumed = bool(hook(event_type, payload)) or consumed
            except Exception:
                pass
        if not consumed:
            self.bus.publish(event_type, mode="coach", **payload)
        if event_type == "user_text":
            self.set_state("thinking")
        elif event_type == "assistant_sentence" and self.state != "speaking":
            self.set_state("speaking")
        elif event_type == "reply_end":
            self.set_state("listening")

    def set_state(self, state: str, **extra: Any) -> None:
        self.state = state
        self.bus.publish("state", state=state, mode=self.mode, **extra)

    def publish_error(self, message: str, *, where: str = "") -> None:
        self.bus.publish("error", message=message, where=where, mode=self.mode)

    # --------------------------------------------------------------- settings
    def vrm_info(self, character: Character) -> dict[str, Any]:
        resolution = resolve_vrm_path(character, storage_root=self.paths.root_dir)
        return {
            "url": f"api/vrm/{character.id}",
            "source": resolution.source,
            "is_placeholder": resolution.is_placeholder,
        }

    def cubism_core_path(self) -> Path | None:
        return find_cubism_core(self.paths.root_dir)

    def live2d_info(self, character: Character) -> dict[str, Any] | None:
        """Browser-side Live2D settings, or ``None`` if the character has no Live2D config."""
        if character.live2d is None:
            return None
        resolution = resolve_live2d_model(character, storage_root=self.paths.root_dir)
        core_ok = self.cubism_core_path() is not None
        reason = ""
        if not resolution.available:
            reason = resolution.reason + "；请运行笔记本第 3 格下载，或把模型目录放到 Drive 的 oral-coach/avatars/"
        elif not core_ok:
            reason = "缺少 Live2D Cubism Core（live2dcubismcore.min.js），请运行笔记本第 3 格下载"
        info: dict[str, Any] = {
            "available": bool(resolution.available and core_ok),
            "reason": reason,
            "source": resolution.source,
            "core_url": CUBISM_CORE_STATIC,
            "model_url": "",
            "mobile_textures": "",
            **character.live2d.to_public_dict(),
        }
        if resolution.model_json is not None:
            from urllib.parse import quote

            info["model_url"] = f"api/live2d/{character.id}/{quote(resolution.model_json.name)}"
            if mobile_textures_ready(resolution.model_json):
                info["mobile_textures"] = LIVE2D_MOBILE_TEXTURE_DIR
        return info

    def sprite2d_resolution(self, character: Character):
        cfg = character.sprite2d
        return resolve_sprite2d_pack(
            character.id,
            cfg.pack_dir if cfg else "",
            storage_root=self.paths.root_dir,
            web_dir=WEB_DIR,
        )

    def sprite2d_info(self, character: Character) -> dict[str, Any] | None:
        """Validated 2D sprite pack (URLs + expression mapping), or ``None`` if not configured."""
        if character.sprite2d is None:
            return None
        res = self.sprite2d_resolution(character)
        info: dict[str, Any] = {
            "available": res.available,
            "reason": res.reason,
            "source": res.source,
            "warnings": list(res.check.warnings) if res.check else [],
            "manifest": {},
            "credit": "",
            **character.sprite2d.to_public_dict(),
        }
        if res.available and res.check is not None:
            info["manifest"] = public_manifest(res.check, f"api/sprite2d/{character.id}")
            info["credit"] = attribution_text(res.check.manifest.get("attribution"))
        return info

    def renderer_info(
        self,
        character: Character,
        live2d: dict[str, Any] | None,
        sprite2d: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Which renderers the page offers for ``character`` and which one to start with.

        Only renderers the character config enables are offered; VRM (the legacy 3D path)
        only when the config explicitly picks ``"renderer": "vrm"``. Nothing usable ->
        ``"none"``: the page shows the character card and runs voice-only.
        """
        labels = character.renderer_labels
        options: list[dict[str, Any]] = []
        if live2d is not None:
            options.append({"id": "live2d", "label": labels.get("live2d", "Live2D"),
                            "available": bool(live2d["available"]), "reason": live2d.get("reason", "")})
        if sprite2d is not None:
            options.append({"id": "sprite2d", "label": labels.get("sprite2d", "2D"),
                            "available": bool(sprite2d["available"]), "reason": sprite2d.get("reason", "")})
        if character.renderer == "vrm":
            options.append({"id": "vrm", "label": labels.get("vrm", "3D"), "available": True, "reason": ""})
        configured = character.renderer if character.renderer in RENDERERS else "vrm"
        by_id = {o["id"]: o for o in options}
        effective = "none"
        fallback_reason = ""
        if configured in by_id and by_id[configured]["available"]:
            effective = configured
        else:
            fallback_reason = (by_id.get(configured) or {}).get("reason", "") or "形象资源不可用"
            effective = next((o["id"] for o in options if o["available"]), "none")
        return {
            "default": configured,
            "effective": effective,
            "fallback_reason": fallback_reason,
            "options": options,
        }

    def character_payload(self, character: Character) -> dict[str, Any]:
        data = character.to_public_dict()
        data["vrm"] = self.vrm_info(character)
        live2d = self.live2d_info(character)
        sprite2d = self.sprite2d_info(character)
        data["live2d"] = live2d
        data["sprite2d"] = sprite2d
        data["renderer"] = self.renderer_info(character, live2d, sprite2d)
        return data

    def select_character(self, character_id: str, *, announce: bool = True) -> dict[str, Any]:
        with self._lock:
            character = get_character(self.characters, character_id)
            self.character = character
            coach = self.coordinator.coach
            coach.set_voice(character.kokoro_voice, speed=character.kokoro_speed)
            coach.set_persona(character.persona, emotion_tags=True, openers=dict(character.openers))
            payload = self.character_payload(character)
        if announce:
            self.bus.publish("character", character=payload)
        return payload

    def select_scenario(self, scenario_key: str) -> dict[str, Any]:
        key = scenario_key if scenario_key in SCENARIOS else DEFAULT_SCENARIO_KEY
        with self._lock:
            self.scenario_key = key
            coach = self.coordinator.coach
            applied_now = not coach.session.turns
            if applied_now:
                coach.reset_session(key)
        self.bus.publish("scenario", scenario=key, applied_now=applied_now)
        return {"scenario": key, "applied_now": applied_now}

    def select_mode(self, mode: str) -> dict[str, Any]:
        mode = "duplex" if mode == "duplex" else "coach"
        if mode == "duplex" and not self.coordinator.config.duplex.enabled:
            return {
                "mode": self.mode,
                "ok": False,
                "error": self.coordinator.config.duplex.disabled_reason or "Duplex 已禁用",
            }
        self.mode = mode
        self.bus.publish("mode", mode=mode)
        return {"mode": mode, "ok": True}

    def public_config(self) -> dict[str, Any]:
        cfg = self.coordinator.config
        return {
            "characters": [self.character_payload(c) for c in self.characters.values()],
            "current_character": self.character.id,
            "scenarios": [
                {"key": s.key, "label": s.label_zh} for s in SCENARIOS.values()
            ],
            "current_scenario": self.scenario_key,
            "mode": self.mode,
            "state": self.state,
            "emotions": list(EMOTIONS),
            "duplex": {
                "enabled": bool(cfg.duplex.enabled),
                "reason": cfg.duplex.disabled_reason or "",
                "model": cfg.duplex.repo_id or "",
                "quantization": cfg.duplex.quantization,
                "realtime_note": cfg.duplex.realtime_note or "",
            },
            "gpu": f"{cfg.gpu.name} ({cfg.gpu.vram_gb:.1f} GB)",
            "llm": f"{cfg.llm.repo_id}",
            "warnings": list(self.config_warnings),
            "warmup": self.coordinator.warmup_status() if hasattr(self.coordinator, "warmup_status") else None,
            "last_event_id": self.bus.last_id,
            **(self.config_extras() if self.config_extras is not None else {}),
        }

    def transcript(self) -> list[dict[str, Any]]:
        return [
            {"role": t.role, "text": t.text, "time": t.timestamp.strftime("%H:%M:%S")}
            for t in self.coordinator.coach.session.turns
        ]

    # ------------------------------------------------------------ coach turns
    def opener(self) -> dict[str, Any]:
        coord = self.coordinator
        coord.ensure_coach_ready()
        with self._lock:
            if not coord.coach.session.turns:
                coord.coach.reset_session(self.scenario_key)
        text, audio = coord.coach.opener_audio()
        return {"text": text, "audio": encode_wav_data_url(audio)}

    def text_turn(self, text: str) -> dict[str, Any]:
        if not (text or "").strip():
            return {"reply": "", "audio": None}
        coord = self.coordinator
        coord.ensure_coach_ready()
        reply, audio = coord.coach.respond_text_blocking(text)
        return {"reply": reply, "audio": encode_wav_data_url(audio)}

    def coach_audio_reply(self, audio: tuple[int, np.ndarray]):
        """FastRTC ``ReplyOnPause`` generator: STT -> LLM -> TTS with live events."""
        self.mode = "coach"
        self.set_state("transcribing")
        try:
            self.coordinator.ensure_coach_ready()
            for sample_rate, chunk in self.coordinator.coach.stream_reply_for_audio(audio):
                yield (sample_rate, np.asarray(chunk, dtype=np.float32).reshape(1, -1))
        except GeneratorExit:
            raise
        except Exception as exc:  # keep the WebRTC call alive, tell the page why
            self.publish_error(f"Coach 回复失败：{exc}", where="coach")
        finally:
            if self.state != "listening":
                self.set_state("listening")

    # ---------------------------------------------------------------- duplex
    def on_duplex_text(self, piece: str) -> None:
        self.bus.publish("duplex_text", mode="duplex", text=piece)

    def duplex_perf(self) -> dict[str, Any] | None:
        timing = getattr(self.coordinator.duplex, "timing", None)
        if timing is None:
            return None
        snap = dict(timing.snapshot())
        snap["summary"] = timing.summary_zh()
        return snap

    def on_duplex_step(self) -> None:
        """Publish the real-time indicator at most every ~1.5 s while Duplex runs."""
        now = time.monotonic()
        if now - self._last_perf_publish < 1.5:
            return
        self._last_perf_publish = now
        snap = self.duplex_perf()
        if snap is not None:
            self.bus.publish("duplex_perf", mode="duplex", perf=snap)

    def on_duplex_input(self, rms: float, seconds: float = 0.02, *, threshold: float = 0.025,
                        min_speech_s: float = 0.4) -> None:
        """Duplex mic frames: only sustained speech counts as activity (fans / room noise do not).

        Activity = at least ``min_speech_s`` of consecutive frames with RMS >= ``threshold``
        (about -32 dBFS); one quiet frame resets the run.
        """
        if rms >= threshold:
            self._duplex_voiced_s += max(0.0, seconds)
        else:
            self._duplex_voiced_s = 0.0
            return
        if self._duplex_voiced_s >= min_speech_s and self.activity_hook is not None:
            self._duplex_voiced_s = 0.0
            try:
                self.activity_hook("audio")
            except Exception:
                pass

    def on_assessment(self, result: dict[str, Any], context: dict[str, Any]) -> None:
        """Background assessment finished: keep it in the session and push it to the page."""
        session = context.get("session")
        if session is not None and hasattr(session, "assessments"):
            session.assessments.append(result)
        self.bus.publish(
            "assessment",
            mode=self.mode,
            turn_index=context.get("turn_index"),
            assessment=result,
        )

    def on_duplex_started(self) -> None:
        self.mode = "duplex"
        self.set_state("duplex_live")

    # --------------------------------------------------------------- reviews
    def finish_coach(self) -> dict[str, Any]:
        self.set_state("reviewing")
        try:
            report = self.coordinator.finish_coach_and_review(save=True)
        finally:
            self.set_state("idle")
        return self._report_payload(report)

    def reset_coach(self) -> dict[str, Any]:
        with self._lock:
            self.coordinator.coach.reset_session(self.scenario_key)
        self.bus.publish("session_reset", mode="coach")
        return {"ok": True}

    def finish_duplex(self) -> dict[str, Any]:
        coord = self.coordinator
        if not coord.duplex.recorder.has_audio():
            return {"ok": False, "error": "还没有录到全双工对话音频，请先开始对话再生成复盘。"}
        self.set_state("reviewing")
        try:
            report = coord.finish_duplex_and_review(scenario_key=self.scenario_key, save=True)
        finally:
            self.set_state("idle")
        return self._report_payload(report)

    def reset_duplex(self) -> dict[str, Any]:
        self.coordinator.duplex.reset_stream(scenario_key=self.scenario_key)
        self.bus.publish("session_reset", mode="duplex")
        return {"ok": True}

    def _report_payload(self, report: Any) -> dict[str, Any]:
        saved = getattr(report, "saved_path", None)
        payload = {
            "ok": True,
            "markdown": report.markdown,
            "saved_path": str(saved) if saved else "",
            "name": Path(saved).name if saved else "",
        }
        self.bus.publish("review_ready", name=payload["name"], saved_path=payload["saved_path"])
        return payload

    def list_sessions(self) -> list[dict[str, Any]]:
        items = []
        for path in list_saved_sessions(self.paths):
            stem = path.stem
            items.append(
                {
                    "name": path.name,
                    "mode": "duplex" if "_duplex" in stem else "coach",
                    "label": stem.replace("_", " "),
                }
            )
        return items

    def read_session(self, name: str) -> str | None:
        """Read a saved review by bare file name (no path traversal)."""
        if not name or "/" in name or "\\" in name or name.startswith(".") or not name.endswith(".md"):
            return None
        sessions_dir = self.paths.sessions_dir.resolve()
        target = (sessions_dir / name).resolve()
        if target.parent != sessions_dir or not target.is_file():
            return None
        return target.read_text(encoding="utf-8")

    def live2d_file(self, character_id: str, rel_path: str) -> Path | None:
        """A file inside the character's Live2D model dir (no traversal, allow-listed types)."""
        character = self.characters.get(character_id)
        if character is None or character.live2d is None:
            return None
        resolution = resolve_live2d_model(character, storage_root=self.paths.root_dir)
        if resolution.base_dir is None or not rel_path or "\\" in rel_path or rel_path.startswith("/"):
            return None
        base = resolution.base_dir.resolve()
        target = (base / rel_path).resolve()
        if base not in target.parents or target.suffix.lower() not in LIVE2D_MEDIA_TYPES:
            return None
        return target if target.is_file() else None

    def sprite2d_file(self, character_id: str, rel_path: str) -> Path | None:
        """A file inside the character's validated sprite pack (allow-listed types only)."""
        character = self.characters.get(character_id)
        if character is None or character.sprite2d is None:
            return None
        res = self.sprite2d_resolution(character)
        if not res.available or res.pack_dir is None or not rel_path or "\\" in rel_path:
            return None
        base = res.pack_dir.resolve()
        target = (base / rel_path).resolve()
        if base not in target.parents or target.suffix.lower() not in SPRITE_MEDIA_TYPES:
            return None
        return target if target.is_file() else None

    def vrm_file(self, character_id: str) -> Path | None:
        if character_id not in self.characters:
            return None
        resolution = resolve_vrm_path(self.characters[character_id], storage_root=self.paths.root_dir)
        return resolution.path if resolution.path.is_file() else None


# ======================================================================= web


def build_avatar_router(
    controller: AvatarController,
    *,
    prefix: str = AVATAR_PREFIX,
    rtc_config_fn: Callable[[], Any] | None = None,
) -> Any:
    """FastAPI router with the page, REST endpoints and the SSE event stream."""
    from fastapi import APIRouter, Body, HTTPException, Request
    from fastapi.responses import (
        FileResponse,
        HTMLResponse,
        JSONResponse,
        PlainTextResponse,
        RedirectResponse,
        StreamingResponse,
    )

    router = APIRouter(prefix=prefix)
    index_path = WEB_DIR / "index.html"

    @router.get("", include_in_schema=False)
    def _avatar_no_slash() -> Any:
        # Relative redirect keeps the share-link host + https scheme intact.
        return RedirectResponse(url=f"{prefix.rsplit('/', 1)[-1]}/", status_code=307)

    @router.get("/", response_class=HTMLResponse, include_in_schema=False)
    def _avatar_index() -> Any:
        return HTMLResponse(index_path.read_text(encoding="utf-8"), headers={"Cache-Control": "no-cache"})

    @router.get("/api/config")
    def _config() -> Any:
        return controller.public_config()

    @router.get("/api/rtc-config")
    def _rtc_config() -> Any:
        cfg = rtc_config_fn() if rtc_config_fn else None
        return cfg or {"iceServers": [{"urls": ["stun:stun.l.google.com:19302"]}]}

    @router.get("/api/transcript")
    def _transcript() -> Any:
        return {"turns": controller.transcript(), "state": controller.state, "mode": controller.mode}

    @router.post("/api/character")
    def _character(payload: dict = Body(...)) -> Any:
        return controller.select_character(str(payload.get("id", "")))

    @router.post("/api/scenario")
    def _scenario(payload: dict = Body(...)) -> Any:
        return controller.select_scenario(str(payload.get("key", "")))

    @router.post("/api/mode")
    def _mode(payload: dict = Body(...)) -> Any:
        return controller.select_mode(str(payload.get("mode", "coach")))

    def _guard(fn: Callable[[], Any], where: str) -> Any:
        try:
            return fn()
        except Exception as exc:
            controller.publish_error(f"{exc}", where=where)
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=500)

    @router.post("/api/coach/opener")
    def _opener() -> Any:
        return _guard(controller.opener, "opener")

    @router.post("/api/coach/text")
    def _text(payload: dict = Body(...)) -> Any:
        return _guard(lambda: controller.text_turn(str(payload.get("text", ""))), "text")

    @router.post("/api/coach/finish")
    def _finish_coach() -> Any:
        return _guard(controller.finish_coach, "coach_review")

    @router.post("/api/coach/reset")
    def _reset_coach() -> Any:
        return controller.reset_coach()

    @router.post("/api/duplex/finish")
    def _finish_duplex() -> Any:
        return _guard(controller.finish_duplex, "duplex_review")

    @router.post("/api/duplex/reset")
    def _reset_duplex() -> Any:
        return _guard(controller.reset_duplex, "duplex_reset")

    @router.get("/api/duplex/perf")
    def _duplex_perf() -> Any:
        return controller.duplex_perf() or {"status": "unavailable"}

    @router.get("/api/sessions")
    def _sessions() -> Any:
        return {"sessions": controller.list_sessions()}

    @router.get("/api/sessions/{name}")
    def _session(name: str) -> Any:
        text = controller.read_session(name)
        if text is None:
            raise HTTPException(status_code=404, detail="report not found")
        return PlainTextResponse(text, media_type="text/markdown; charset=utf-8")

    @router.get("/api/vrm/{character_id}")
    def _vrm(character_id: str) -> Any:
        path = controller.vrm_file(character_id)
        if path is None:
            raise HTTPException(status_code=404, detail="vrm not found")
        return FileResponse(path, media_type="model/gltf-binary", headers={"Cache-Control": "no-cache"})

    @router.get("/api/live2d/{character_id}/{file_path:path}")
    def _live2d(character_id: str, file_path: str, request: Request) -> Any:
        path = controller.live2d_file(character_id, file_path)
        if path is None:
            raise HTTPException(status_code=404, detail="live2d file not found")
        media_type = LIVE2D_MEDIA_TYPES[path.suffix.lower()]
        # Models are big (a moc3 alone can be 16 MB): let the browser cache them for a
        # day (a second visit loads from disk cache) and gzip the compressible files.
        headers = {"Cache-Control": "private, max-age=86400", "Vary": "Accept-Encoding"}
        accepts_gzip = "gzip" in (request.headers.get("accept-encoding") or "").lower()
        if accepts_gzip and path.suffix.lower() in GZIP_SUFFIXES and path.stat().st_size > 4096:
            try:
                gz = gzip_sidecar(path, controller.paths.root_dir / "cache" / "live2d_gzip")
            except OSError:
                gz = None
            if gz is not None:
                headers["Content-Encoding"] = "gzip"
                headers["X-Uncompressed-Length"] = str(path.stat().st_size)  # for the progress bar
                return FileResponse(gz, media_type=media_type, headers=headers)
        return FileResponse(path, media_type=media_type, headers=headers)

    @router.get("/api/sprite2d/{character_id}/{file_path:path}")
    def _sprite2d(character_id: str, file_path: str) -> Any:
        path = controller.sprite2d_file(character_id, file_path)
        if path is None:
            raise HTTPException(status_code=404, detail="sprite2d file not found")
        return FileResponse(
            path,
            media_type=SPRITE_MEDIA_TYPES[path.suffix.lower()],
            headers={"Cache-Control": "private, max-age=3600"},
        )

    # Live2D Cubism Core is proprietary and not in the repo: serve the copy the notebook
    # cached on Drive under the same /static/vendor/ prefix as the bundled libraries.
    # (Registered on the router, which is included before the StaticFiles mount, so it wins.)
    @router.get(f"/{CUBISM_CORE_STATIC}", include_in_schema=False)
    def _cubism_core() -> Any:
        path = controller.cubism_core_path()
        if path is None:
            raise HTTPException(status_code=404, detail="Live2D Cubism Core not downloaded")
        return FileResponse(
            path,
            media_type="text/javascript; charset=utf-8",
            headers={"Cache-Control": "private, max-age=86400"},
        )

    @router.get("/api/events")
    async def _events(request: Request) -> Any:
        raw_last = request.headers.get("last-event-id") or request.query_params.get("last_event_id")
        try:
            last_id = int(raw_last) if raw_last else None
        except ValueError:
            last_id = None

        async def _gen():
            async for frame in controller.bus.sse_stream(last_event_id=last_id):
                if await request.is_disconnected():
                    break
                yield frame

        return StreamingResponse(
            _gen(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache, no-transform", "X-Accel-Buffering": "no"},
        )

    return router


def attach_avatar_frontend(
    app: Any,
    controller: AvatarController,
    *,
    hf_token: str | None = None,
    prefix: str = AVATAR_PREFIX,
    with_streams: bool = True,
    rtc_config_fn: Callable[[], Any] | None = None,
) -> dict[str, Any]:
    """Attach page + API + FastRTC streams to an existing FastAPI app (e.g. ``demo.app``)."""
    from fastapi.staticfiles import StaticFiles

    if rtc_config_fn is None:

        def rtc_config_fn() -> Any:  # noqa: F811 - default resolver
            from oral_coach.ui import build_rtc_configuration

            return build_rtc_configuration(hf_token=hf_token)

    app.include_router(build_avatar_router(controller, prefix=prefix, rtc_config_fn=rtc_config_fn))
    app.mount(f"{prefix}/static", StaticFiles(directory=str(WEB_DIR)), name="avatar_static")

    streams: dict[str, Any] = {}
    if with_streams:
        streams = mount_rtc_streams(app, controller, prefix=prefix, rtc_config_fn=rtc_config_fn)
    return streams


def mount_rtc_streams(
    app: Any,
    controller: AvatarController,
    *,
    prefix: str = AVATAR_PREFIX,
    rtc_config_fn: Callable[[], Any] | None = None,
) -> dict[str, Any]:
    """Mount FastRTC streams the official way: ``Stream(...).mount(app, path=...)``.

    Browser endpoints: ``POST {prefix}/coach/webrtc/offer`` and
    ``POST {prefix}/duplex/webrtc/offer`` (Duplex only when the GPU supports it).
    """
    from fastrtc import ReplyOnPause, Stream  # type: ignore[import-not-found]

    from oral_coach.ui import _make_duplex_stream_handler

    streams: dict[str, Any] = {}
    coach_stream = Stream(
        ReplyOnPause(controller.coach_audio_reply, can_interrupt=True),
        modality="audio",
        mode="send-receive",
        rtc_configuration=rtc_config_fn,
        concurrency_limit=2,
        time_limit=7200,
        verbose=False,
    )
    coach_stream.mount(app, path=f"{prefix}/coach")
    streams["coach"] = coach_stream

    if controller.coordinator.config.duplex.enabled:
        duplex_stream = Stream(
            _make_duplex_stream_handler(
                controller.coordinator,
                on_text=controller.on_duplex_text,
                on_start=controller.on_duplex_started,
                on_step=controller.on_duplex_step,
                on_input=controller.on_duplex_input,
                on_error=lambda message: controller.publish_error(message, where="duplex"),
            ),
            modality="audio",
            mode="send-receive",
            rtc_configuration=rtc_config_fn,
            concurrency_limit=1,
            time_limit=7200,
            verbose=False,
        )
        duplex_stream.mount(app, path=f"{prefix}/duplex")
        streams["duplex"] = duplex_stream
    return streams


def launcher_banner_html(prefix: str = AVATAR_PREFIX) -> str:
    rel = prefix.strip("/") + "/"
    return (
        "<div style='padding:14px 18px;border-radius:14px;"
        "background:linear-gradient(90deg,#C4633F,#8A63D2,#2F7FB8);color:white;'>"
        "<div style='font-size:18px;font-weight:700'>✨ 新版：AI 搭档视频对练（Live2D / 2D 立绘）</div>"
        f"<div style='margin-top:6px'><a href='{rel}' target='_blank' "
        "style='color:white;font-weight:700;text-decoration:underline'>"
        "👉 点这里在新标签页打开 /avatar/</a>（手机竖屏可用；下面是经典 Gradio 界面，作为备用入口）</div>"
        "</div>"
    )


@dataclass
class AvatarLaunch:
    demo: Any
    app: Any
    controller: AvatarController
    local_url: str
    share_url: str | None
    avatar_url: str
    streams: dict[str, Any]


def _join_url(base: str | None, prefix: str) -> str:
    if not base:
        return ""
    return base.rstrip("/") + prefix + "/"


def launch_app(
    coordinator: ModelCoordinator,
    *,
    frontend: str = "avatar",
    share: bool = True,
    hf_token: str | None = None,
    server_port: int | None = None,
    debug: bool = False,
    character_id: str | None = None,
    block: bool | None = None,
    warmup: bool = True,
    guard: dict[str, Any] | None = None,
    on_app_ready: Callable[[Any, "AvatarController"], None] | None = None,
    quiet_links: bool = False,
) -> Any:
    """Start oral-coach. ``frontend="avatar"`` (default) = VRM page + classic UI fallback;
    ``frontend="gradio"`` = exactly the v1 Gradio UI via :func:`oral_coach.ui.launch_ui`.

    v4 engine: ``guard`` = :class:`oral_coach.engine.auth.EngineGuard` options. The guard is
    passed to Gradio's FastAPI constructor (protects from the very first request) and
    re-installed as the outermost middleware after launch (so its CORS headers win over
    Gradio's permissive ones). ``on_app_ready(app, controller)`` runs after the avatar
    routes are attached (the engine adds ``/engine/*`` there).
    """
    from oral_coach.share_link import prepare_share_binary, require_share_url
    from oral_coach.ui import build_gradio_app, launch_ui

    if frontend == "gradio":
        return launch_ui(coordinator, share=share, hf_token=hf_token, server_port=server_port, debug=debug)

    controller = AvatarController(coordinator, character_id=character_id)
    if warmup and hasattr(coordinator, "start_coach_warmup"):
        # Read the 9 GB GGUF from Drive + load it now, not on the first "start talking".
        coordinator.start_coach_warmup()
    demo = build_gradio_app(coordinator, hf_token=hf_token, header_html=launcher_banner_html())
    demo.queue()
    launch_kwargs: dict[str, Any] = {
        "share": share,
        "server_port": server_port,
        "show_error": True,
        "prevent_thread_lock": True,
        "ssr_mode": False,
    }
    if guard is not None:
        from starlette.middleware import Middleware

        from oral_coach.engine.auth import EngineGuard

        launch_kwargs["app_kwargs"] = {"middleware": [Middleware(EngineGuard, **dict(guard, on_activity=None))]}
    if share:
        prepare_share_binary()
    try:
        result = demo.launch(**launch_kwargs)
    except TypeError:
        launch_kwargs.pop("ssr_mode", None)
        result = demo.launch(**launch_kwargs)
    app = getattr(demo, "server_app", None) or getattr(demo, "app", None) or result[0]
    local_url = getattr(demo, "local_url", "") or (result[1] if len(result) > 1 else "")
    share_url = getattr(demo, "share_url", None) or (result[2] if len(result) > 2 else None)
    if guard is not None:
        from oral_coach.engine.auth import EngineGuard, install_outermost_middleware

        install_outermost_middleware(app, EngineGuard, **guard)

    streams = attach_avatar_frontend(app, controller, hf_token=hf_token)
    if on_app_ready is not None:
        on_app_ready(app, controller)
    # Fail loudly (after the local server + /avatar routes are up) if no public link.
    require_share_url(demo, share)
    avatar_url = _join_url(share_url, AVATAR_PREFIX) or _join_url(local_url, AVATAR_PREFIX)

    print("=" * 72)
    print(f"🎀 AI 搭档视频对练（新前端）: {avatar_url}")
    if share_url:
        print(f"🧰 经典 Gradio 界面（备用入口）  : {share_url}")
    print(f"🏠 本地地址                       : {_join_url(local_url, AVATAR_PREFIX)}")
    print("=" * 72)
    for note in controller.config_warnings:
        print("⚠️", note)
    try:
        if quiet_links:
            raise ImportError  # headless engine: no notebook output
        from IPython.display import HTML, display  # type: ignore[import-not-found]

        display(
            HTML(
                f"<p style='font-size:16px'>👉 <a href='{avatar_url}' target='_blank'>"
                f"打开AI 搭档视频对练：{avatar_url}</a></p>"
            )
        )
    except Exception:
        pass

    if block is None:
        # Notebooks (Colab/Jupyter) keep serving in the background; plain scripts must block.
        try:
            import sys

            from gradio.utils import ipython_check  # type: ignore[import-not-found]

            block = not (ipython_check() or bool(getattr(sys, "ps1", sys.flags.interactive)))
        except Exception:
            block = False
    launched = AvatarLaunch(
        demo=demo,
        app=app,
        controller=controller,
        local_url=local_url,
        share_url=share_url,
        avatar_url=avatar_url,
        streams=streams,
    )
    if block or debug:
        demo.block_thread()
    return launched
