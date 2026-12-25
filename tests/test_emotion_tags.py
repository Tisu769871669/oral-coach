"""Emotion tag parsing/stripping (incl. streamed chunk splits) and Coach pipeline integration."""

from __future__ import annotations

import pytest

from oral_coach.coach import CoachPipeline
from oral_coach.emotion import (
    EmotionMarker,
    EmotionTagParser,
    normalize_emotion,
    strip_emotion_tags,
)
from oral_coach.gpu_config import GPUInfo, GPUTier, select_config
from oral_coach.llm import sanitize_for_tts
from oral_coach.prompts import build_coach_system_prompt
from tests.test_coach_pipeline import FakeLLM, FakeSTT, FakeTTS


def _run(parser: EmotionTagParser, chunks: list[str]) -> tuple[str, list[str], list]:
    pieces: list = []
    for chunk in chunks:
        pieces.extend(parser.feed(chunk))
    pieces.extend(parser.flush())
    text = "".join(p for p in pieces if isinstance(p, str))
    emotions = [p.emotion for p in pieces if isinstance(p, EmotionMarker)]
    return text, emotions, pieces


def test_strip_basic_tags_and_order() -> None:
    clean, emotions = strip_emotion_tags("[happy] Oh nice! [thinking] Hmm, why that one?")
    assert clean == "Oh nice! Hmm, why that one?"
    assert emotions == ["happy", "thinking"]


@pytest.mark.parametrize(
    "chunks",
    [
        ["[hap", "py] Oh nice!"],
        ["[", "happy", "]", " Oh nice!"],
        ["Oh", " nice! [sur", "prised", "] Wow"],
    ],
)
def test_streaming_tags_split_across_chunks(chunks: list[str]) -> None:
    text, emotions, _ = _run(EmotionTagParser(), chunks)
    assert "[" not in text and "]" not in text
    assert emotions and emotions[0] in {"happy", "surprised"}


def test_char_by_char_stream_matches_one_shot() -> None:
    source = "[relaxed] Aw, that's sweet. [Excited] No way, you won?! [laughs softly] Tell me more."
    text, emotions, _ = _run(EmotionTagParser(), list(source))
    one_shot_clean, one_shot_emotions = strip_emotion_tags(source)
    assert " ".join(text.split()) == one_shot_clean
    assert emotions == one_shot_emotions == ["relaxed", "happy", "happy"]
    assert one_shot_clean == "Aw, that's sweet. No way, you won?! Tell me more."


def test_marker_position_is_preserved_in_stream() -> None:
    _, _, pieces = _run(EmotionTagParser(), ["Sure. [sad] Oh no", " that's rough."])
    assert pieces[0] == "Sure. "
    assert pieces[1] == EmotionMarker("sad")
    assert "".join(p for p in pieces[2:] if isinstance(p, str)) == " Oh no that's rough."


def test_unknown_word_tags_are_stripped_without_event() -> None:
    clean, emotions = strip_emotion_tags("[pause] Okay [whispers] let's go.")
    assert clean == "Okay let's go."
    assert emotions == []


def test_non_tag_brackets_pass_through() -> None:
    clean, emotions = strip_emotion_tags("Pick one of [1, 2] or [x+y] please.")
    assert clean == "Pick one of [1, 2] or [x+y] please."
    assert emotions == []


def test_unterminated_bracket_is_flushed_as_text() -> None:
    text, emotions, _ = _run(EmotionTagParser(), ["Well [hmm"])
    assert text == "Well [hmm"
    assert emotions == []


def test_overlong_bracket_releases_without_waiting_for_close() -> None:
    parser = EmotionTagParser()
    out = parser.feed("[" + "a" * 40)
    assert "".join(p for p in out if isinstance(p, str)).startswith("[aaa")


def test_normalize_aliases() -> None:
    assert normalize_emotion("Happy") == "happy"
    assert normalize_emotion("curious") == "thinking"
    assert normalize_emotion("shocked") == "surprised"
    assert normalize_emotion("happy smile") == "happy"
    assert normalize_emotion("banana") is None


def test_sanitize_for_tts_drops_leftover_tags() -> None:
    assert sanitize_for_tts("[happy] **Great** job!") == "Great job!"


def test_default_prompt_unchanged_and_avatar_prompt_adds_rule() -> None:
    default = build_coach_system_prompt("free_talk")
    assert default.startswith("You are Emma")
    assert "[happy]" not in default
    avatar = build_coach_system_prompt("free_talk", persona="You are Test-chan.", emotion_tags=True)
    assert avatar.startswith("You are Test-chan.")
    assert "[happy]" in avatar and "[thinking]" in avatar
    assert "NEVER interrupt the conversation to correct" in avatar


def _pipeline(deltas: list[str]) -> tuple[CoachPipeline, FakeTTS, list[tuple[str, dict]]]:
    cfg = select_config(GPUInfo(name="NVIDIA L4", vram_gb=24.0, tier=GPUTier.L4))
    tts = FakeTTS()
    pipeline = CoachPipeline(cfg, llm=FakeLLM(deltas), stt=FakeSTT(), tts=tts, enable_live_silent_notes=False)
    events: list[tuple[str, dict]] = []
    pipeline.event_sink = lambda etype, payload: events.append((etype, payload))
    pipeline.set_persona("You are Test-chan.", emotion_tags=True)
    return pipeline, tts, events


def test_coach_strips_tags_before_tts_and_transcript_and_emits_events() -> None:
    pipeline, tts, events = _pipeline(
        ["[hap", "py] Oh, that sounds really fun! ", "[thinking] Hmm, what made you ", "pick that one?"]
    )
    chunks = list(pipeline.stream_reply_for_text("I went hiking yesterday."))

    assert len(chunks) == 4
    assert tts.spoken_sentences == ["Oh, that sounds really fun!", "Hmm, what made you pick that one?"]
    assistant = pipeline.session.turns[-1]
    assert assistant.role == "assistant" and "[" not in assistant.text

    types = [e[0] for e in events]
    assert types[:2] == ["user_text", "reply_start"]
    assert types[-1] == "reply_end"
    emotions = [(p["emotion"], p["t_audio"]) for t, p in events if t == "emotion"]
    assert emotions == [("happy", 0.0), ("thinking", 0.1)]  # FakeTTS: 2400 samples @ 24 kHz
    sentences = [p["text"] for t, p in events if t == "assistant_sentence"]
    assert sentences == tts.spoken_sentences
    assert all("[" not in s for s in sentences)
    assert events[-1][1]["interrupted"] is False


def test_coach_tag_inside_merged_sentence_is_scheduled_mid_sentence() -> None:
    pipeline, _tts, events = _pipeline(["[happy] Oh! [surprised] Really, you did that? ", "Wow."])
    list(pipeline.stream_reply_for_text("I won a prize."))
    emotions = [(p["emotion"], p["t_audio"]) for t, p in events if t == "emotion"]
    assert emotions[0] == ("happy", 0.0)
    assert emotions[1][0] == "surprised" and 0.0 < emotions[1][1] < 0.1


def test_coach_barge_in_emits_interrupted_reply_end() -> None:
    pipeline, _tts, events = _pipeline(
        ["[happy] That sounds super relaxing and refreshing! ", "Which park did you visit today? "]
    )
    stream = pipeline.stream_reply_for_text("I went to the park.")
    next(stream)
    pipeline.interrupt()
    assert list(stream) == []
    assert events[-1][0] == "reply_end" and events[-1][1]["interrupted"] is True


def test_coach_generator_close_emits_reply_end() -> None:
    pipeline, _tts, events = _pipeline(["[happy] That sounds super relaxing and refreshing! ", "More? "])
    stream = pipeline.stream_reply_for_text("I went to the park.")
    next(stream)
    stream.close()  # what FastRTC does on barge-in
    assert events[-1][0] == "reply_end" and events[-1][1]["interrupted"] is True


def test_opener_uses_character_opener_and_strips_tag() -> None:
    pipeline, tts, events = _pipeline([])
    pipeline.set_persona("You are Test-chan.", openers={"free_talk": "[relaxed] Hi there, nice to meet you!"})
    text, _audio = pipeline.opener_audio()
    assert text == "Hi there, nice to meet you!"
    assert tts.spoken_sentences == [text]
    assert ("emotion", "relaxed") in [(t, p.get("emotion")) for t, p in events]


def test_no_sink_keeps_v1_behaviour() -> None:
    cfg = select_config(GPUInfo(name="NVIDIA L4", vram_gb=24.0, tier=GPUTier.L4))
    tts = FakeTTS()
    pipeline = CoachPipeline(cfg, llm=FakeLLM(["Nice one, that is great to hear! "]), stt=FakeSTT(), tts=tts)
    assert len(list(pipeline.stream_reply_for_text("hello there friend"))) == 2
