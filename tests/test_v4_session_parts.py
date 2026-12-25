"""v4 building blocks: ULID, M4A encoding, LLM task parsing, review JSON builder."""

from __future__ import annotations

import json
from types import SimpleNamespace

import numpy as np
import pytest

from oral_coach.llm_tasks import help_me_say, review_extras, translate_to_zh
from oral_coach.media import data_url, encode_m4a, ffmpeg_available
from oral_coach.review_v4 import aggregate_fluency, build_review, target_used
from oral_coach.ulid import is_ulid, new_ulid


def test_ulid_unique_sortable_and_valid() -> None:
    ids = [new_ulid() for _ in range(200)]
    assert len(set(ids)) == 200 and ids == sorted(ids) and all(is_ulid(i) for i in ids)
    assert new_ulid(0).startswith("0000000000")
    assert not is_ulid("01JF9A0B1C2D3E4F5G6H7J8K9I") and not is_ulid("../x")  # I is not Crockford


@pytest.mark.skipif(not ffmpeg_available(), reason="ffmpeg not installed")
def test_encode_m4a_is_aac_mp4() -> None:
    data = encode_m4a((24000, (np.sin(np.arange(24000) / 7) * 0.3).astype(np.float32)))
    assert data[4:8] == b"ftyp" and b"mp4a" in data and 2000 < len(data) < 20000  # ~1 s at 40 kbps
    assert data_url(b"x").startswith("data:audio/mp4;base64,")


def test_llm_task_parsing_is_robust() -> None:
    assert translate_to_zh(lambda p, max_tokens: "<think>x</think>\n最棒的部分？\nextra", "Best part?") == "最棒的部分？"
    assert translate_to_zh(lambda p, max_tokens: "x", "") == ""
    h = help_me_say(lambda p, max_tokens: 'Sure! {"options":[{"level":"simple","en":"Hi."},{"level":"weird","en":"Hello."},'
                                          '{"en":""}],"keywords":[{"w":"hi","zh":"你好"},{"zh":"no word"}]}', "你好")
    assert h["options"] == [{"level": "simple", "en": "Hi."}, {"level": "natural", "en": "Hello."}]
    assert h["keywords"] == [{"w": "hi", "zh": "你好"}]
    assert help_me_say(lambda p, max_tokens: "garbage", "你好")["options"] == []
    ex = review_extras(lambda p, max_tokens: '{"prompt_zh":["我去了","english only"],"grammar":"72.4","vocab":140,"cefr":"b1+"}',
                       corrections=[{"natural": "I went."}, {"natural": "x"}], user_lines=["I go."])
    assert ex == {"prompt_zh": ["我去了", ""], "grammar": 72, "vocab": 100, "cefr": "B1+"}
    assert review_extras(lambda p, max_tokens: "nope", corrections=[], user_lines=[])["cefr"] is None


def test_target_used_matching() -> None:
    lines = [(0, "I can't wait, I'm looking forward to seeing you"), (1, "We made a decision yesterday")]
    assert target_used("look forward to doing sth", lines) == 0
    assert target_used("make a decision", lines) == 1
    assert target_used("catch up with", lines) is None
    assert target_used("", lines) is None


def _assessment(validated: bool, acc: float | None, flu_validated: bool = False) -> dict:
    return {"validated": validated, "validated_fluency": flu_validated,
            "scores": {"accuracy": acc, "fluency": 60},
            "words": [{"w": "think", "score": 40, "start": 0.1, "end": 0.4,
                       "phonemes": [{"ipa": "θ", "heard": "s", "score": 10, "status": "substituted"},
                                    {"ipa": "ɪ", "heard": "ɪ", "score": 95, "status": "ok"}]}] if acc is not None else [],
            "fluency": {"word_count": 10, "total_seconds": 5.0, "phonation_seconds": 4.0, "longest_run": 6,
                        "pauses": {"long_count": 1, "total_seconds": 1.2, "count": 2},
                        "fillers": {"items": [{"text": "um"}, {"text": "um"}, {"text": "like"}]},
                        "repetitions": [{}], "self_corrections": []}}


def _review(assessments: dict, extras: dict | None = None) -> dict:
    report = SimpleNamespace(
        overall_summary_zh="好", next_practice_tips=["a"], markdown="# md",
        corrections=[SimpleNamespace(original="I think so", natural="I think so.", category="发音", explanation_zh="x")],
    )
    transcript = [{"role": "ai", "text": "Hi", "t": 0.0},
                  {"role": "user", "text": "I sink so", "t": 2.0, "turn_index": 0, "clip_id": "C1"}]
    return build_review(session_id="S", engine_id="E", params={"character": "maple", "scenario": "free_talk",
                                                                "level": "B1", "mode": "coach"},
                        started_at="t0", ended_at="t1", duration_s=60.4, transcript=transcript, report=report,
                        corrections_turns=[0], assessments=assessments,
                        extras=extras or {"prompt_zh": ["我觉得是"], "grammar": 60, "vocab": 80, "cefr": "B1"},
                        native_clips={0: "N1"}, user_clips={0: "C1"}, targets=[{"item_id": "i", "expression": "think so"}])


def test_review_hides_unvalidated_pronunciation() -> None:
    r = _review({0: _assessment(False, 55)})
    assert r["pron_validated"] is False and r["scores"]["pron"] is None and r["sentences"][0]["words"] == []
    assert r["scores"]["overall"] == 70  # 0.5 grammar + 0.5 vocab
    s = r["sentences"][0]
    assert s["prompt_zh"] == "我觉得是" and s["categories"] == ["fluency"] and s["user_audio"] == "C1" and s["native_audio"] == "N1"
    assert r["targets"] == [{"item_id": "i", "expression": "think so", "used": False, "turn_index": None}]
    assert r["duration_s"] == 60 and r["turns"] == 1 and r["words"] == 3 and r["fluency_validated"] is False
    json.dumps(r)


def test_review_shows_validated_pronunciation() -> None:
    r = _review({0: _assessment(True, 50, flu_validated=True)})
    assert r["pron_validated"] is True and r["scores"]["pron"] == 50 and r["fluency_validated"] is True
    w = r["sentences"][0]["words"][0]
    assert w["w"] == "think" and w["phonemes"] == [{"ipa": "θ", "heard": "s", "score": 10}]
    assert r["scores"]["fluency"] == 60
    # 0.4*50 + 0.3*60 + 0.3*80 + 0.2*60, normalised by 1.2
    assert r["scores"]["overall"] == round((0.4 * 50 + 0.3 * 60 + 0.3 * 80 + 0.2 * 60) / 1.2)


def test_aggregate_fluency() -> None:
    agg = aggregate_fluency([_assessment(False, None), _assessment(False, None)])
    assert agg["wpm"] == 120.0 and agg["articulation_wpm"] == 150.0 and agg["pauses_gt1s"] == 2
    assert agg["avg_pause_s"] == 0.6 and agg["longest_run"] == 6 and agg["fillers"][0] == {"w": "um", "n": 4}
    assert aggregate_fluency([])["wpm"] is None
