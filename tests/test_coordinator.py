"""Unit tests for dual-mode ModelCoordinator VRAM switching and Duplex post-session review."""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path
from typing import Iterator

import numpy as np
import pytest

from oral_coach.coordinator import ModelCoordinator
from oral_coach.duplex import MOSHI_SAMPLE_RATE, DuplexAudioRecorder
from oral_coach.gpu_config import GPUInfo, GPUTier, select_config
from oral_coach.paths import resolve_storage_paths
from oral_coach.stt import TranscriptSegment


class MockLLM:
    def __init__(self, review_json: str = "{}") -> None:
        self.is_loaded = False
        self.unload_count = 0
        self.review_json = review_json

    def load(self) -> None:
        self.is_loaded = True

    def unload(self) -> None:
        self.is_loaded = False
        self.unload_count += 1

    def stream_chat(self, messages: list[dict[str, str]], **kwargs) -> Iterator[str]:
        self.load()
        yield "Sounds great! Tell me more."

    def complete(self, prompt: str, **kwargs) -> str:
        self.load()
        return self.review_json


class MockSTT:
    def __init__(self) -> None:
        self.is_loaded = False
        self.unload_count = 0
        self._call = 0

    def load(self) -> None:
        self.is_loaded = True

    def unload(self) -> None:
        self.is_loaded = False
        self.unload_count += 1

    def transcribe(self, audio: tuple[int, np.ndarray], *, language: str = "en") -> str:
        self.load()
        return "I am very enjoy talking with you."

    def transcribe_segments(self, audio: tuple[int, np.ndarray], *, language: str = "en") -> list[TranscriptSegment]:
        self.load()
        self._call += 1
        if self._call == 1:
            return [
                TranscriptSegment(start=1.0, end=3.5, text="I am very enjoy talking with you."),
                TranscriptSegment(start=7.0, end=9.5, text="Last weekend I go to Beijing."),
            ]
        return [
            TranscriptSegment(start=4.0, end=6.0, text="Me too! What did you do last weekend?"),
        ]


class MockTTS:
    def __init__(self) -> None:
        self.is_loaded = False

    def load(self) -> None:
        self.is_loaded = True

    def unload(self) -> None:
        self.is_loaded = False

    def synthesize(self, text: str, **kwargs) -> tuple[int, np.ndarray]:
        self.load()
        return 24000, np.zeros(2400, dtype=np.float32)

    def stream_synthesize(self, text: str, **kwargs) -> Iterator[tuple[int, np.ndarray]]:
        yield self.synthesize(text, **kwargs)


class MockDuplex:
    def __init__(self) -> None:
        self.is_loaded = False
        self.unload_count = 0
        self._recorder = DuplexAudioRecorder()

    @property
    def recorder(self) -> DuplexAudioRecorder:
        return self._recorder

    def load(self) -> None:
        self.is_loaded = True

    def unload(self) -> None:
        self.is_loaded = False
        self.unload_count += 1

    def reset_stream(self, scenario_key: str = "free_talk") -> None:
        self._recorder.reset()

    def step_audio(self, audio_frame: tuple[int, np.ndarray]) -> tuple[list[tuple[int, np.ndarray]], str]:
        self.load()
        self._recorder.append_user(np.ones(1920, dtype=np.float32) * 0.1)
        out = np.ones(1920, dtype=np.float32) * 0.05
        self._recorder.append_assistant(out)
        self._recorder.append_assistant_text("Hey ")
        return [(MOSHI_SAMPLE_RATE, out)], "Hey "


def test_l4_coordinator_unloads_inactive_mode_on_switch(tmp_path: Path) -> None:
    cfg = select_config(GPUInfo(name="NVIDIA L4", vram_gb=24.0, tier=GPUTier.L4))
    paths = resolve_storage_paths(root_override=tmp_path / "oral-coach", create=True)
    llm, stt, tts, duplex = MockLLM(), MockSTT(), MockTTS(), MockDuplex()

    coord = ModelCoordinator(cfg, paths, llm=llm, stt=stt, tts=tts, duplex=duplex)
    llm.load()
    stt.load()
    assert llm.is_loaded and stt.is_loaded

    # Switching to Duplex on L4 must unload Coach LLM & STT first.
    coord.ensure_duplex_ready()
    assert not llm.is_loaded
    assert not stt.is_loaded
    assert llm.unload_count == 1
    assert stt.unload_count == 1

    # Load Duplex, then switch back to Coach -> Duplex must unload.
    duplex.load()
    assert duplex.is_loaded
    coord.ensure_coach_ready()
    assert not duplex.is_loaded
    assert duplex.unload_count == 1


def test_h100_coordinator_keeps_both_modes_resident(tmp_path: Path) -> None:
    cfg = select_config(GPUInfo(name="NVIDIA H100 80GB HBM3", vram_gb=80.0, tier=GPUTier.H100))
    paths = resolve_storage_paths(root_override=tmp_path / "oral-coach", create=True)
    llm, stt, tts, duplex = MockLLM(), MockSTT(), MockTTS(), MockDuplex()

    coord = ModelCoordinator(cfg, paths, llm=llm, stt=stt, tts=tts, duplex=duplex)
    llm.load()
    stt.load()
    coord.ensure_duplex_ready()
    assert llm.is_loaded and stt.is_loaded  # 80GB keeps models resident


def test_t4_coordinator_rejects_duplex_cleanly(tmp_path: Path) -> None:
    cfg = select_config(GPUInfo(name="Tesla T4", vram_gb=15.0, tier=GPUTier.T4))
    paths = resolve_storage_paths(root_override=tmp_path / "oral-coach", create=True)
    coord = ModelCoordinator(cfg, paths, llm=MockLLM(), stt=MockSTT(), tts=MockTTS(), duplex=MockDuplex())

    with pytest.raises(RuntimeError, match="T4"):
        coord.ensure_duplex_ready()


def test_duplex_finish_unloads_moshi_transcribes_and_saves_review(tmp_path: Path) -> None:
    review_json = json.dumps(
        {
            "overall_summary_zh": "全双工反应很快，主要注意时态和 enjoy 用法。",
            "corrections": [
                {
                    "original": "I am very enjoy talking with you.",
                    "natural": "I really enjoy talking with you.",
                    "category": "chinglish",
                    "explanation_zh": "enjoy 是实义动词，不能和 am 连用，且修饰动词用 really。",
                },
                {
                    "original": "Last weekend I go to Beijing.",
                    "natural": "Last weekend I went to Beijing.",
                    "category": "tense",
                    "explanation_zh": "Last weekend 需用过去式 went。",
                },
            ],
            "next_practice_tips": [
                "注意实义动词前不要多余加 am/is/are。",
                "提到 last weekend 时立刻切换过去式动词。",
                "继续在 Duplex 模式下练习自然接话和追问。",
            ],
        },
        ensure_ascii=False,
    )
    cfg = select_config(GPUInfo(name="NVIDIA L4", vram_gb=24.0, tier=GPUTier.L4))
    paths = resolve_storage_paths(root_override=tmp_path / "oral-coach", create=True)
    llm, stt, tts, duplex = MockLLM(review_json), MockSTT(), MockTTS(), MockDuplex()
    coord = ModelCoordinator(cfg, paths, llm=llm, stt=stt, tts=tts, duplex=duplex)

    coord.ensure_duplex_ready()
    duplex.step_audio((MOSHI_SAMPLE_RATE, np.zeros(1920, dtype=np.float32)))
    assert duplex.is_loaded

    ts = datetime(2026, 12, 10, 16, 0, 0)
    report = coord.finish_duplex_and_review(created_at=ts, save=True)

    # Duplex unloaded before Whisper + LLM ran on L4
    assert not duplex.is_loaded
    assert duplex.unload_count == 1
    assert report.mode == "duplex"
    assert len(report.turns) == 3
    # Chronological merge check: user(1.0s) -> assistant(4.0s) -> user(7.0s)
    assert [t.role for t in report.turns] == ["user", "assistant", "user"]
    assert report.category_counts == {"chinglish": 1, "tense": 1}
    assert report.saved_path is not None
    assert report.saved_path.name == "2026-12-10_16-00-00_duplex.md"
    assert report.saved_path.exists()
