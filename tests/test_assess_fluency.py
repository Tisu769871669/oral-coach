"""Fluency metrics from word timestamps (pure CPU)."""

from __future__ import annotations

import numpy as np

from oral_coach.assess.fluency import (
    FluencyConfig,
    TimedWord,
    compute_fluency,
    estimate_syllables,
    normalize_token,
    silence_mask,
)

SR = 16000


def words(spec: list[tuple[str, float, float]]) -> list[TimedWord]:
    return [TimedWord(t, s, e, 0.9) for t, s, e in spec]


def tone_with_gaps(total: float, voiced: list[tuple[float, float]], *, hum: list[tuple[float, float]] = ()) -> np.ndarray:
    """Noise floor + loud 220 Hz tone in ``voiced`` spans, quieter hum (filled pause) in ``hum``."""
    rng = np.random.default_rng(0)
    n = int(total * SR)
    x = rng.normal(0, 0.001, n).astype(np.float32)
    t = np.arange(n) / SR
    for a, b in voiced:
        sl = slice(int(a * SR), int(b * SR))
        x[sl] += 0.3 * np.sin(2 * np.pi * 220 * t[sl])
    for a, b in hum:
        sl = slice(int(a * SR), int(b * SR))
        x[sl] += 0.15 * np.sin(2 * np.pi * 150 * t[sl])
    return x


def test_rates_and_pauses_from_timestamps_only() -> None:
    ws = words([("I", 0.0, 0.2), ("went", 0.25, 0.5), ("to", 0.55, 0.65), ("the", 0.7, 0.8),
                ("park.", 0.85, 1.2), ("It", 2.4, 2.5), ("was", 2.55, 2.8), ("nice.", 2.85, 3.2)])
    m = compute_fluency(ws)
    assert m["word_count"] == 8
    assert m["total_seconds"] == 3.2
    assert m["wpm"] == round(8 * 60 / 3.2, 3)
    p = m["pauses"]
    assert p["count"] == 1 and p["long_count"] == 1 and p["mid_clause_count"] == 0  # after "park."
    assert p["items"][0]["after_word"] == "park" and p["items"][0]["seconds"] == 1.2
    assert m["articulation_wpm"] > m["wpm"]
    assert m["mean_length_of_run"] == 4.0
    assert m["pause_source"] == "timestamps"
    assert 0 <= m["score"] <= 100


def test_mid_clause_pause_and_short_utterance_score_none() -> None:
    m = compute_fluency(words([("I", 0.0, 0.2), ("want", 0.9, 1.1), ("tea", 1.15, 1.4)]))
    assert m["pauses"]["mid_clause_count"] == 1 and m["pauses"]["medium_count"] == 1
    assert compute_fluency(words([("hi", 0, 0.3)]))["score"] is None


def test_fillers_markers_and_like_rule() -> None:
    ws = words([("Um,", 0.0, 0.3), ("I", 0.4, 0.5), ("like", 0.55, 0.8), ("it,", 0.85, 1.0),
                ("you", 1.05, 1.15), ("know,", 1.2, 1.4), ("it", 1.5, 1.6), ("was,", 1.65, 1.8),
                ("like,", 1.85, 2.0), ("huge.", 2.05, 2.4)])
    m = compute_fluency(ws)
    texts = [f["text"] for f in m["fillers"]["items"]]
    assert texts == ["um", "you know", "like"]  # "I like it" is not a filler
    assert m["fillers"]["count"] == 3
    assert m["word_count"] == 6  # fillers excluded from content words


def test_repetitions_and_self_corrections() -> None:
    ws = words([("I", 0.0, 0.1), ("I", 0.15, 0.25), ("went", 0.3, 0.5), ("to", 0.55, 0.6),
                ("the,", 0.65, 0.8), ("to", 1.2, 1.3), ("a", 1.35, 1.4), ("sh-", 1.45, 1.5),
                ("shop", 1.55, 1.9), ("very", 2.0, 2.2), ("very", 2.25, 2.5), ("fast.", 2.55, 2.9)])
    m = compute_fluency(ws)
    assert [r["text"] for r in m["repetitions"]] == ["i"]  # "very very" is emphatic, not counted
    kinds = sorted(r["kind"] for r in m["self_corrections"])
    assert kinds == ["fragment", "retrace"]
    retrace = next(r for r in m["self_corrections"] if r["kind"] == "retrace")
    assert retrace["text"].startswith("to the") and "to a" in retrace["text"]


def test_multiword_repetition() -> None:
    ws = words([("in", 0, 0.1), ("the", 0.15, 0.25), ("in", 0.3, 0.4), ("the", 0.45, 0.5), ("morning", 0.55, 0.9)])
    m = compute_fluency(ws)
    assert m["repetitions"] == [{"text": "in the", "start": 0.0, "words": 2}]


def test_audio_refines_pauses_and_detects_untranscribed_hesitation() -> None:
    # Words at 0-0.5 and 1.5-2.0; the gap 0.5-1.5 contains a 0.6 s hum ("ummm" not in transcript)
    audio = tone_with_gaps(2.2, [(0.0, 0.5), (1.5, 2.0)], hum=[(0.7, 1.3)])
    ws = words([("hello", 0.0, 0.5), ("there", 1.5, 2.0), ("friend", 2.0, 2.2)])
    m = compute_fluency(ws, audio=audio, sample_rate=SR)
    assert m["pause_source"] == "audio+timestamps"
    assert m["untranscribed_hesitations"]["count"] == 1
    # Silent stretches inside the gap are only ~0.2 s each -> no 0.25 s silent pause
    assert m["pauses"]["count"] == 0

    silent_gap = tone_with_gaps(2.2, [(0.0, 0.5), (1.5, 2.2)])
    m2 = compute_fluency(ws, audio=silent_gap, sample_rate=SR)
    assert m2["pauses"]["count"] == 1 and abs(m2["pauses"]["items"][0]["seconds"] - 1.0) < 0.06
    assert m2["untranscribed_hesitations"]["count"] == 0


def test_gap_with_speech_is_not_a_pause_with_audio() -> None:
    # Timestamps claim a 0.4 s gap but the audio is voiced throughout (coarse ASR boundaries)
    audio = tone_with_gaps(1.6, [(0.0, 1.6)])
    ws = words([("good", 0.0, 0.4), ("morning", 0.8, 1.2), ("all", 1.25, 1.6)])
    assert compute_fluency(ws)["pauses"]["count"] == 1
    assert compute_fluency(ws, audio=audio, sample_rate=SR)["pauses"]["count"] == 0


def test_silence_mask_and_helpers() -> None:
    audio = tone_with_gaps(1.0, [(0.5, 1.0)])
    mask = silence_mask(audio, SR)
    assert mask[:20].all() and not mask[30:].any()
    assert silence_mask(np.zeros(0, np.float32), SR).size == 0
    assert normalize_token("Hello,") == ("hello", ",", False)
    assert normalize_token("wen-") == ("wen", "", True)
    assert normalize_token("don't!") == ("don't", "!", False)
    assert estimate_syllables("elephant") == 3 and estimate_syllables("make") == 1 and estimate_syllables("") == 0


def test_score_orders_fluent_above_choppy() -> None:
    fluent = words([(w, i * 0.32, i * 0.32 + 0.28) for i, w in enumerate("I really enjoyed the trip to the mountains last summer".split())])
    choppy_spec = []
    t = 0.0
    for w in "I um really uh enjoyed the the trip".split():
        choppy_spec.append((w, t, t + 0.3))
        t += 1.3
    m_f = compute_fluency(fluent)
    m_c = compute_fluency(words(choppy_spec), config=FluencyConfig())
    assert m_f["score"] > 80 and m_c["score"] < 50
