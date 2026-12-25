"""Coach mode segmented pipeline: STT -> streaming LLM -> sentence-streaming TTS + silent review."""

from __future__ import annotations

import itertools
import threading
from datetime import datetime
from typing import Any, Callable, Iterator

import numpy as np

from oral_coach.emotion import EmotionMarker, EmotionTagParser, strip_emotion_tags
from oral_coach.gpu_config import RuntimeConfig
from oral_coach.llm import LLMBackend, SentenceChunker, sanitize_for_tts
from oral_coach.paths import StoragePaths
from oral_coach.prompts import (
    DEFAULT_SCENARIO_KEY,
    SCENARIOS,
    build_coach_system_prompt,
)
from oral_coach.review import ReviewGenerator
from oral_coach.session import PracticeSession, ReviewReport
from oral_coach.stt import STTBackend
from oral_coach.tts import TTSBackend


CoachEventSink = Callable[[str, dict[str, Any]], None]


class CoachPipeline:
    """Segmented oral English coach with barge-in support and background mistake logging.

    Optional avatar hooks (all default off, so the v1 Gradio UI behaves exactly as before):

    * ``event_sink(event_type, payload)`` receives live ``user_text`` / ``reply_start`` /
      ``emotion`` / ``assistant_sentence`` / ``reply_end`` events for subtitles + expressions.
    * ``set_persona()`` swaps the Emma identity for an avatar character persona and enables
      ``[emotion]`` tags, which are always stripped before TTS, subtitles and the transcript.
    """

    def __init__(
        self,
        config: RuntimeConfig,
        *,
        llm: LLMBackend,
        stt: STTBackend,
        tts: TTSBackend,
        scenario_key: str = DEFAULT_SCENARIO_KEY,
        voice: str | None = None,
        speed: float = 1.0,
        enable_live_silent_notes: bool = True,
    ) -> None:
        self.config = config
        self.llm = llm
        self.stt = stt
        self.tts = tts
        self.voice = voice or config.tts.default_voice
        self.speed = speed
        self.enable_live_silent_notes = enable_live_silent_notes

        # Avatar frontend hooks (see oral_coach/avatar_app.py).
        self.event_sink: CoachEventSink | None = None
        self.persona_prompt: str | None = None
        self.emotion_tags: bool = False
        self.openers: dict[str, str] = {}
        self._reply_ids = itertools.count(1)
        # v4: background pronunciation/fluency assessment (oral_coach.assess.service).
        self.assessor: Any | None = None
        self.activity_hook: Callable[[str], None] | None = None
        # v4 engine hooks (oral_coach.session_v4): extra system-prompt lines (level, custom
        # scenario, review targets), finished-turn hook, AI-only lines (opener).
        self.extra_system: str | None = None
        self.turn_hook: Callable[..., Any] | None = None
        self.ai_line_hook: Callable[[str], Any] | None = None

        self._llm_lock = threading.Lock()
        self._cancel_event = threading.Event()
        self._review_generator = ReviewGenerator(self._complete_review_text)

        self.session = self._new_session(scenario_key)

    def _new_session(self, scenario_key: str) -> PracticeSession:
        scenario = SCENARIOS.get(scenario_key, SCENARIOS[DEFAULT_SCENARIO_KEY])
        return PracticeSession(
            mode="coach",
            scenario_key=scenario.key,
            scenario_label=scenario.label_zh,
            gpu_summary=f"{self.config.gpu.name} ({self.config.gpu.vram_gb:.1f} GB, {self.config.gpu.tier.value})",
            model_summary=(
                f"LLM={self.config.llm.repo_id}/{self.config.llm.filename}; "
                f"STT={self.config.stt.model_id}; TTS={self.config.tts.model_repo} ({self.voice})"
            ),
        )

    def reset_session(self, scenario_key: str | None = None) -> PracticeSession:
        """Start a fresh Coach practice session."""
        self.interrupt()
        key = scenario_key or self.session.scenario_key
        self.session = self._new_session(key)
        return self.session

    def set_voice(self, voice: str, speed: float | None = None) -> None:
        self.voice = voice
        if speed is not None:
            self.speed = float(speed)

    def set_persona(
        self,
        persona_prompt: str | None,
        *,
        emotion_tags: bool = True,
        openers: dict[str, str] | None = None,
    ) -> None:
        """Use an avatar character persona (None restores the default Emma prompt)."""
        self.persona_prompt = persona_prompt or None
        self.emotion_tags = bool(emotion_tags) if persona_prompt else False
        self.openers = dict(openers or {})

    def _emit(self, event_type: str, **payload: Any) -> None:
        sink = self.event_sink
        if sink is None:
            return
        try:
            sink(event_type, payload)
        except Exception:
            # The live UI must never break the audio pipeline.
            pass

    def interrupt(self) -> None:
        """Signal cooperative barge-in cancellation for any active streaming turn."""
        self._cancel_event.set()

    def _complete_review_text(self, prompt: str, max_tokens: int = 1024) -> str:
        # Silent notes keep the 1024 default; the end-of-session review asks for more
        # (see review.estimate_review_max_tokens) so long sessions don't truncate JSON.
        with self._llm_lock:
            return self.llm.complete(prompt, max_tokens=max_tokens, temperature=0.2)

    def _run_silent_note_pass(self, user_text: str, prev_assistant: str, turn_index: int) -> None:
        """Quietly record mistakes after the reply without disrupting live conversation."""
        if not self.enable_live_silent_notes or self._cancel_event.is_set():
            return
        if len(user_text.split()) < 3:
            return
        notes = self._review_generator.analyze_turn_silently(
            user_text,
            assistant_context=prev_assistant,
            turn_index=turn_index,
        )
        for item in notes:
            self.session.add_silent_note(item)
        if notes:
            ordinal = sum(1 for t in self.session.turns[: turn_index + 1] if t.role == "user") - 1
            self._emit("silent_note", user_turn=ordinal, count=len(notes))

    def opener_audio(self) -> tuple[str, tuple[int, np.ndarray]]:
        """Return and record the opening line for the current scenario."""
        scenario = SCENARIOS.get(self.session.scenario_key, SCENARIOS[DEFAULT_SCENARIO_KEY])
        raw_opener = self.openers.get(scenario.key) or scenario.opener_en
        opener, emotions = strip_emotion_tags(raw_opener)
        if not self.session.turns:
            self.session.add_turn("assistant", opener)
            if self.ai_line_hook is not None:
                try:
                    self.ai_line_hook(opener)
                except Exception:
                    pass
        audio = self.tts.synthesize(opener, voice=self.voice, speed=self.speed)
        reply_id = next(self._reply_ids)
        self._emit("reply_start", reply_id=reply_id, source="opener")
        self._emit("emotion", reply_id=reply_id, emotion=emotions[0] if emotions else "happy", t_audio=0.0)
        self._emit("assistant_sentence", reply_id=reply_id, text=opener, t_audio=0.0)
        self._emit("reply_end", reply_id=reply_id, text=opener, interrupted=False)
        return opener, audio

    def stream_reply_for_text(
        self,
        user_text: str,
        *,
        audio_seconds: float | None = None,
        audio: tuple[int, np.ndarray] | None = None,
        words: Any = None,
    ) -> Iterator[tuple[int, np.ndarray]]:
        """Record user text, stream LLM reply sentence-by-sentence to TTS, and log errors silently."""
        import time as _time

        user_ts = _time.time()
        cleaned_user = " ".join((user_text or "").strip().split())
        if not cleaned_user:
            return

        self._cancel_event.clear()
        prev_assistant = next(
            (t.text for t in reversed(self.session.turns) if t.role == "assistant"),
            "",
        )
        self.session.add_turn("user", cleaned_user, audio_seconds=audio_seconds)
        user_turn_idx = len(self.session.turns) - 1

        system_prompt = build_coach_system_prompt(
            self.session.scenario_key,
            persona=self.persona_prompt,
            emotion_tags=self.emotion_tags,
        )
        if self.extra_system:
            system_prompt = system_prompt + "\n" + self.extra_system
        messages = self.session.to_chat_messages(system_prompt=system_prompt)

        reply_id = next(self._reply_ids)
        self._emit("user_text", reply_id=reply_id, text=cleaned_user)
        self._emit("reply_start", reply_id=reply_id, source="coach")

        chunker = SentenceChunker(min_chars=18)
        tag_parser = EmotionTagParser()
        spoken_parts: list[str] = []
        interrupted = False
        # Seconds of reply audio already yielded; lets the browser align subtitles/expressions.
        audio_clock = [0.0]
        pending_emotions: list[str] = []

        def _sentences_from(pieces: list) -> list[str]:
            # An emotion tag applies to the next sentence handed to TTS.
            sentences: list[str] = []
            for piece in pieces:
                if isinstance(piece, EmotionMarker):
                    pending_emotions.append(piece.emotion)
                else:
                    sentences.extend(chunker.feed(piece))
            return sentences

        def _speak(sentence: str) -> Iterator[tuple[int, np.ndarray]]:
            nonlocal interrupted
            spoken_parts.append(sentence)
            start_t = audio_clock[0]
            # The first queued tag opens this sentence; later ones (tags that sat inside the
            # merged sentence) are scheduled at its midpoint once its duration is known.
            later_emotions: list[str] = []
            if pending_emotions:
                self._emit(
                    "emotion",
                    reply_id=reply_id,
                    emotion=pending_emotions[0],
                    t_audio=round(start_t, 3),
                )
                later_emotions = pending_emotions[1:]
                pending_emotions.clear()
            self._emit(
                "assistant_sentence",
                reply_id=reply_id,
                text=sentence,
                t_audio=round(audio_clock[0], 3),
            )
            for audio_chunk in self.tts.stream_synthesize(
                sentence, voice=self.voice, speed=self.speed
            ):
                if self._cancel_event.is_set():
                    interrupted = True
                    break
                sr, pcm = audio_chunk
                if sr:
                    audio_clock[0] += float(np.asarray(pcm).shape[-1]) / float(sr)
                yield audio_chunk
            for emotion in later_emotions:
                self._emit(
                    "emotion",
                    reply_id=reply_id,
                    emotion=emotion,
                    t_audio=round((start_t + audio_clock[0]) / 2.0, 3),
                )

        try:
            with self._llm_lock:
                for delta in self.llm.stream_chat(messages, max_tokens=160, temperature=0.7):
                    if self._cancel_event.is_set():
                        interrupted = True
                        break
                    for sentence in _sentences_from(tag_parser.feed(delta)):
                        if self._cancel_event.is_set():
                            interrupted = True
                            break
                        yield from _speak(sentence)
                        if interrupted:
                            break
                    if interrupted:
                        break

                if not interrupted:
                    tail_sentences = _sentences_from(tag_parser.flush()) + chunker.flush()
                    for tail_sentence in tail_sentences:
                        if self._cancel_event.is_set():
                            interrupted = True
                            break
                        yield from _speak(tail_sentence)
                        if interrupted:
                            break
        except GeneratorExit:
            # FastRTC closes the generator immediately when barge-in occurs.
            interrupted = True
            raise
        finally:
            reply_text = sanitize_for_tts(" ".join(spoken_parts))
            if reply_text:
                self.session.add_turn("assistant", reply_text)
            self._emit(
                "reply_end",
                reply_id=reply_id,
                text=reply_text,
                interrupted=interrupted,
                t_audio=round(audio_clock[0], 3),
            )
            if self.turn_hook is not None:
                try:  # v4: WAL + incremental ingest (never breaks the audio pipeline)
                    self.turn_hook(user_text=cleaned_user, reply_text=reply_text, audio=audio, words=words,
                                   interrupted=interrupted, user_ts=user_ts, reply_id=reply_id)
                except Exception:
                    pass

        if not interrupted:
            self._run_silent_note_pass(cleaned_user, prev_assistant, user_turn_idx)

    def stream_reply_for_audio(
        self,
        audio: tuple[int, np.ndarray],
    ) -> Iterator[tuple[int, np.ndarray]]:
        """Full Coach voice turn: audio -> faster-whisper STT -> streaming LLM -> Kokoro TTS."""
        sample_rate, pcm = audio
        arr = np.asarray(pcm)
        duration = float(arr.shape[-1]) / float(sample_rate) if sample_rate > 0 and arr.size > 0 else None
        if self.activity_hook is not None:
            try:
                self.activity_hook("audio")
            except Exception:
                pass
        words = None
        if (self.assessor is not None or self.turn_hook is not None) and hasattr(self.stt, "transcribe_words"):
            user_text, words = self.stt.transcribe_words(audio, language="en")  # type: ignore[attr-defined]
        else:
            user_text = self.stt.transcribe(audio, language="en")
        if not user_text.strip():
            return
        self._submit_assessment(audio, user_text, words)
        yield from self.stream_reply_for_text(user_text, audio_seconds=duration, audio=audio, words=words)

    def _submit_assessment(self, audio: tuple[int, np.ndarray], user_text: str, words: Any) -> None:
        """Queue the sentence for background scoring (never blocks the reply)."""
        if self.assessor is None:
            return
        session = self.session
        turn_index = len(session.turns)  # index the user turn is about to get
        try:
            self.assessor.submit(
                audio,
                transcript=user_text,
                words=words,
                utterance_id=f"{session.session_id}#{turn_index}",
                context={"session": session, "turn_index": turn_index},
            )
        except Exception:
            pass

    def respond_audio_blocking(
        self,
        audio: tuple[int, np.ndarray],
    ) -> tuple[str, str, tuple[int, np.ndarray] | None]:
        """Non-WebRTC fallback turn: returns (user_text, reply_text, concatenated_audio)."""
        chunks: list[np.ndarray] = []
        out_sr = self.config.tts.sample_rate
        before_turns = len(self.session.turns)

        for sr, chunk in self.stream_reply_for_audio(audio):
            out_sr = sr
            chunks.append(np.asarray(chunk, dtype=np.float32).reshape(-1))

        new_turns = self.session.turns[before_turns:]
        user_text = next((t.text for t in new_turns if t.role == "user"), "")
        reply_text = next((t.text for t in new_turns if t.role == "assistant"), "")
        if not chunks:
            return user_text, reply_text, None
        return user_text, reply_text, (out_sr, np.concatenate(chunks))

    def respond_text_blocking(
        self,
        user_text: str,
    ) -> tuple[str, tuple[int, np.ndarray] | None]:
        """Text-input turn returning (reply_text, synthesized_audio)."""
        chunks: list[np.ndarray] = []
        out_sr = self.config.tts.sample_rate
        before_turns = len(self.session.turns)

        for sr, chunk in self.stream_reply_for_text(user_text):
            out_sr = sr
            chunks.append(np.asarray(chunk, dtype=np.float32).reshape(-1))

        new_turns = self.session.turns[before_turns:]
        reply_text = next((t.text for t in new_turns if t.role == "assistant"), "")
        if not chunks:
            return reply_text, None
        return reply_text, (out_sr, np.concatenate(chunks))

    def generate_review(
        self,
        paths: StoragePaths | None = None,
        *,
        created_at: datetime | None = None,
        save: bool = True,
    ) -> ReviewReport:
        """Generate and optionally save the post-session Markdown review report."""
        return self._review_generator.generate(
            self.session,
            paths=paths,
            created_at=created_at,
            save=save,
        )
