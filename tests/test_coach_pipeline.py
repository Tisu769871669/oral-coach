"""Unit tests for Coach pipeline, streaming sentence splitting, <think> filtering, and barge-in."""

from __future__ import annotations

import json
from typing import Iterator

import numpy as np

from oral_coach.coach import CoachPipeline
from oral_coach.gpu_config import GPUInfo, GPUTier, select_config
from oral_coach.llm import SentenceChunker, ThinkTagFilter
from oral_coach.stt import TranscriptSegment, normalize_audio_for_whisper


class FakeSTT:
    def __init__(self, transcript: str = "Yesterday I go to the gym.") -> None:
        self.transcript = transcript
        self.is_loaded = False

    def load(self) -> None:
        self.is_loaded = True

    def unload(self) -> None:
        self.is_loaded = False

    def transcribe(self, audio: tuple[int, np.ndarray], *, language: str = "en") -> str:
        self.load()
        return self.transcript

    def transcribe_segments(self, audio: tuple[int, np.ndarray], *, language: str = "en") -> list[TranscriptSegment]:
        self.load()
        return [TranscriptSegment(start=0.0, end=2.0, text=self.transcript)]


class FakeLLM:
    def __init__(self, deltas: list[str], silent_note_json: str = "") -> None:
        self.deltas = deltas
        self.silent_note_json = silent_note_json
        self.is_loaded = False

    def load(self) -> None:
        self.is_loaded = True

    def unload(self) -> None:
        self.is_loaded = False

    def stream_chat(
        self,
        messages: list[dict[str, str]],
        *,
        max_tokens: int = 160,
        temperature: float = 0.7,
    ) -> Iterator[str]:
        self.load()
        yield from self.deltas

    def complete(
        self,
        prompt: str,
        *,
        system_prompt: str | None = None,
        max_tokens: int = 1024,
        temperature: float = 0.2,
    ) -> str:
        self.load()
        return self.silent_note_json


class FakeTTS:
    def __init__(self) -> None:
        self.is_loaded = False
        self.spoken_sentences: list[str] = []

    def load(self) -> None:
        self.is_loaded = True

    def unload(self) -> None:
        self.is_loaded = False

    def synthesize(self, text: str, *, voice: str = "af_heart", speed: float = 1.0) -> tuple[int, np.ndarray]:
        self.load()
        self.spoken_sentences.append(text)
        return 24000, np.ones(2400, dtype=np.float32) * 0.1

    def stream_synthesize(
        self,
        text: str,
        *,
        voice: str = "af_heart",
        speed: float = 1.0,
        chunk_samples: int = 4800,
    ) -> Iterator[tuple[int, np.ndarray]]:
        sr, pcm = self.synthesize(text, voice=voice, speed=speed)
        yield sr, pcm[:1200]
        yield sr, pcm[1200:]


def test_think_tag_filter_handles_split_boundaries() -> None:
    filt = ThinkTagFilter()
    text = "<think>internal plan\nstep 1</think>Nice job! How was your workout?"
    # Feed character-by-character to stress-test partial tag prefixes.
    out = "".join(filt.feed(ch) for ch in text) + filt.flush()
    assert out == "Nice job! How was your workout?"


def test_sentence_chunker_respects_abbreviations_and_streams_early() -> None:
    chunker = SentenceChunker(min_chars=15)
    deltas = [
        "Dr. Smith went ",
        "to the U.S. last week! ",
        "Did you hear ",
        "about it?",
    ]
    emitted: list[str] = []
    for d in deltas:
        emitted.extend(chunker.feed(d))
    emitted.extend(chunker.flush())

    assert emitted == [
        "Dr. Smith went to the U.S. last week!",
        "Did you hear about it?",
    ]


def test_normalize_audio_for_whisper_resamples_stereo_int16() -> None:
    # 1 second of 48kHz stereo int16 sine wave
    t = np.linspace(0, 1.0, 48000, endpoint=False)
    mono = (np.sin(2 * np.pi * 440 * t) * 16000).astype(np.int16)
    stereo = np.stack([mono, mono], axis=1)

    wav = normalize_audio_for_whisper((48000, stereo), target_sr=16000)
    assert wav.dtype == np.float32
    assert wav.ndim == 1
    assert abs(wav.size - 16000) <= 2
    assert float(np.max(np.abs(wav))) <= 1.0


def test_coach_pipeline_streams_sentences_and_logs_silent_notes() -> None:
    cfg = select_config(GPUInfo(name="NVIDIA L4", vram_gb=24.0, tier=GPUTier.L4))
    silent_json = json.dumps(
        {
            "has_error": True,
            "items": [
                {
                    "original": "Yesterday I go to the gym.",
                    "natural": "Yesterday I went to the gym.",
                    "category": "tense",
                    "explanation_zh": "昨天发生的动作要用过去式 went。",
                }
            ],
        }
    )
    stt = FakeSTT("Yesterday I go to the gym.")
    llm = FakeLLM(["Oh nice, hitting the gym always feels great! ", "What did you train?"], silent_note_json=silent_json)
    tts = FakeTTS()

    pipeline = CoachPipeline(cfg, llm=llm, stt=stt, tts=tts)
    dummy_audio = (16000, np.zeros(16000, dtype=np.float32))
    chunks = list(pipeline.stream_reply_for_audio(dummy_audio))

    assert len(chunks) == 4  # 2 sentences * 2 chunks each
    assert len(tts.spoken_sentences) == 2
    assert pipeline.session.user_turn_count() == 1
    assert len(pipeline.session.turns) == 2
    assert len(pipeline.session.silent_notes) == 1
    assert pipeline.session.silent_notes[0].category == "tense"


def test_coach_pipeline_barge_in_interrupt_stops_mid_stream() -> None:
    cfg = select_config(GPUInfo(name="NVIDIA L4", vram_gb=24.0, tier=GPUTier.L4))
    stt = FakeSTT("I went to the park.")
    llm = FakeLLM(
        [
            "That sounds super relaxing and refreshing! ",
            "Which park did you end up visiting today? ",
            "Was it crowded?",
        ]
    )
    tts = FakeTTS()
    pipeline = CoachPipeline(cfg, llm=llm, stt=stt, tts=tts)

    stream = pipeline.stream_reply_for_text("I went to the park.")
    first_chunk = next(stream)
    assert first_chunk[0] == 24000

    # Simulate user interrupting mid-sentence (barge-in).
    pipeline.interrupt()
    remaining = list(stream)
    assert len(remaining) == 0
    # Only the first sentence was synthesized; silent note pass skipped during interrupt.
    assert len(tts.spoken_sentences) == 1
    assert len(pipeline.session.turns) == 2
