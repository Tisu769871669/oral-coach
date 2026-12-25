"""PronunciationScorer JSON, background service, Coach wiring (fake model, CPU only).

Optional real-model check: set ORAL_TEST_PHONEME_MODEL_DIR to a downloaded
``facebook/wav2vec2-lv-60-espeak-cv-ft`` snapshot (needs torch + transformers + phonemizer).
"""

from __future__ import annotations

import json
import os
import threading
import time
from pathlib import Path

import numpy as np
import pytest

from oral_coach.assess.calibration import Calibration, load_calibration
from oral_coach.assess.fluency import TimedWord
from oral_coach.assess.phonemes import EspeakG2P, accepted_variants, split_words
from oral_coach.assess.pronunciation import PronunciationScorer
from oral_coach.assess.schema import ASSESSMENT_SCHEMA, PHONE_STATUSES
from oral_coach.assess.service import AssessJob, AssessmentService

PHONES = ["<pad>", "h", "ə", "l", "oʊ", "w", "ɜː", "d", "θ", "ɪ", "ŋ", "k", "s", "t", "uː", "ɐ"]
VOCAB = {p: i for i, p in enumerate(PHONES)}
LEXICON = {"hello": "h ə l oʊ", "world": "w ɜː l d", "think": "θ ɪ ŋ k", "to": "t uː", "sink": "s ɪ ŋ k"}


class FakeModel:
    model_id = "fake/phoneme-ctc"
    device = "cpu"
    frame_seconds = 0.02
    blank_id = 0

    def __init__(self, spoken: list[str]) -> None:
        self.vocab = dict(VOCAB)
        self.spoken = spoken
        self.loaded = False

    def load(self) -> None:
        self.loaded = True

    def log_probs(self, wave: np.ndarray) -> np.ndarray:
        # 2 blank frames, then each phone: 1 spike frame + 2 blank frames ("peaky" CTC)
        frames = [0, 0]
        for p in self.spoken:
            frames += [VOCAB[p], 0, 0]
        p = np.full((len(frames), len(VOCAB)), 0.02 / (len(VOCAB) - 1))
        for t, k in enumerate(frames):
            p[t, k] = 0.98
        p /= p.sum(axis=1, keepdims=True)
        return np.log(p).astype(np.float32)


def g2p() -> EspeakG2P:
    return EspeakG2P(phonemize_fn=lambda words: [LEXICON[w] for w in words])


def scorer(spoken: list[str]) -> PronunciationScorer:
    return PronunciationScorer(FakeModel(spoken), g2p=g2p(), calibration=Calibration(), asr_name="fake-asr")


AUDIO = (16000, np.zeros(16000, dtype=np.float32))


def test_read_aloud_correct_sentence_json_shape() -> None:
    res = scorer("h ə l oʊ w ɜː l d".split()).assess(AUDIO, reference_text="Hello, world!", mode="read_aloud", utterance_id="u1")
    assert res["schema"] == ASSESSMENT_SCHEMA and res["mode"] == "read_aloud" and res["reference_source"] == "given"
    assert set(res) >= {"utterance_id", "scores", "words", "fluency", "model", "calibration", "timing_ms", "warnings"}
    assert [w["w"] for w in res["words"]] == ["Hello", "world"]
    for w in res["words"]:
        assert w["score"] >= 90 and w["issues"] == [] and not w["missed"]
        assert w["expected_phones"] == w["heard_phones"]
        for p in w["phonemes"]:
            assert p["status"] in PHONE_STATUSES and p["status"] == "ok"
            assert set(p) >= {"ipa", "heard", "score", "posterior", "lpr", "start", "end", "alternatives"}
            assert 0 <= p["score"] <= 100
    s = res["scores"]
    assert s["accuracy"] >= 90 and s["completeness"] == 100 and s["total"] is not None
    assert res["words"][0]["start"] < res["words"][1]["start"]
    assert res["model"]["pronunciation_license"] == "Apache-2.0"
    assert res["validated"] is False  # builtin calibration is never "validated"
    json.dumps(res)  # JSON-serializable


def test_substitution_is_reported_with_expected_and_actual() -> None:
    good = scorer("θ ɪ ŋ k".split()).assess(AUDIO, reference_text="think", mode="read_aloud")
    bad = scorer("s ɪ ŋ k".split()).assess(AUDIO, reference_text="think", mode="read_aloud")
    w = bad["words"][0]
    assert w["issues"] == ["θ→s"]
    first = w["phonemes"][0]
    assert first["ipa"] == "θ" and first["heard"] == "s" and first["status"] == "substituted"
    assert w["score"] < good["words"][0]["score"] - 20
    assert w["heard_phones"] == "s ɪ ŋ k"


def test_deleted_phone_and_completeness() -> None:
    res = scorer("h ə l oʊ".split()).assess(AUDIO, reference_text="hello world", mode="read_aloud")
    world = res["words"][1]
    assert world["missed"] is True or any(p["status"] == "deleted" for p in world["phonemes"])
    assert res["scores"]["completeness"] < 100


def test_function_word_reduction_is_accepted() -> None:
    assert "ə" in accepted_variants("uː", word="to") and "ə" not in accepted_variants("uː", word="too")
    res = scorer("t ə".split()).assess(AUDIO, reference_text="to", mode="read_aloud")
    assert res["words"][0]["issues"] == [] and res["words"][0]["phonemes"][1]["status"] == "ok"


def test_free_mode_uses_asr_words_skips_fillers_and_flags_low_confidence() -> None:
    words = [TimedWord("Um,", 0.0, 0.2, 0.9), TimedWord("hello", 0.3, 0.6, 0.95), TimedWord("world.", 0.65, 1.0, 0.3)]
    res = scorer("h ə l oʊ w ɜː l d".split()).assess(AUDIO, asr_words=words, transcript="Um, hello world.", mode="free")
    assert res["reference_source"] == "asr" and res["reference_text"] == "Um, hello world."
    assert [w["w"] for w in res["words"]] == ["hello", "world"]
    assert res["words"][0]["reliable"] is True and res["words"][1]["reliable"] is False
    assert res["words"][1]["asr_confidence"] == 0.3
    assert "low_asr_confidence_words_excluded" in res["warnings"]
    assert res["scores"]["completeness"] is None
    assert res["fluency"]["fillers"]["count"] == 1  # "Um" counted by fluency, not scored as a word


def test_no_scorable_words_and_too_short_audio() -> None:
    res = scorer([]).assess(AUDIO, reference_text="", mode="read_aloud")
    assert "no_scorable_words" in res["warnings"] and res["scores"]["accuracy"] is None
    short = scorer([]).assess(AUDIO, reference_text="hello world", mode="read_aloud")
    assert "alignment_failed_audio_too_short" in short["warnings"]


def test_calibration_roundtrip_and_monotone(tmp_path: Path) -> None:
    cal = Calibration()
    scores = [cal.phone_score(p) for p in np.linspace(0, 1, 21)]
    assert scores == sorted(scores) and scores[0] == 0 and scores[-1] == 100
    assert cal.word_score([100, 100, 0]) < cal.word_score([66.7, 66.7, 66.6])  # min-weight penalty
    assert cal.total({"accuracy": None, "fluency": 80}) is None
    assert cal.total({"accuracy": 80, "fluency": None, "completeness": None}) == pytest.approx(80)
    path = tmp_path / "cal.json"
    path.write_text(json.dumps(dict(cal.to_dict(), name="custom", word_min_weight=0.5)), encoding="utf-8")
    loaded = load_calibration(path)
    assert loaded.name == "custom" and loaded.word_min_weight == 0.5
    assert load_calibration(tmp_path / "missing.json").name  # falls back to the shipped default


def test_shipped_calibration_is_valid() -> None:
    from oral_coach.assess.calibration import DEFAULT_CALIBRATION_PATH

    data = json.loads(DEFAULT_CALIBRATION_PATH.read_text(encoding="utf-8"))
    cal = Calibration.from_dict(data)
    xs = [k[0] for k in cal.phone_knots]
    ys = [k[1] for k in cal.phone_knots]
    assert xs == sorted(xs) and ys == sorted(ys) and xs[0] == 0.0 and xs[-1] == 1.0
    assert 0 <= cal.word_min_weight <= 1


def test_split_words() -> None:
    assert split_words("Hello, world! It's 2023 -- ok?") == ["Hello", "world", "It's", "2023", "ok"]


# ------------------------------------------------------------------------- service


class SlowScorer:
    def __init__(self) -> None:
        self.model = type("M", (), {"load": lambda self: None})()
        self.gate = threading.Event()
        self.calls: list[str] = []

    def assess(self, audio, **kw):
        self.gate.wait(5)
        self.calls.append(kw["utterance_id"])
        if kw["utterance_id"] == "boom":
            raise RuntimeError("bad audio")
        return {"utterance_id": kw["utterance_id"], "scores": {}}


def test_service_never_blocks_drops_oldest_and_drains() -> None:
    sc = SlowScorer()
    got: list[tuple[str, dict]] = []
    svc = AssessmentService(lambda: sc, on_result=lambda r, ctx: got.append((r["utterance_id"], ctx)), max_queue=2)
    t0 = time.monotonic()
    svc.submit(AUDIO, utterance_id="a", context={"n": 1})
    time.sleep(0.1)  # worker picks "a" and blocks on the gate
    assert svc.submit(AUDIO, utterance_id="b") is True
    assert svc.submit(AUDIO, utterance_id="c") is True
    assert svc.submit(AUDIO, utterance_id="d") is False  # queue full: "b" dropped
    assert time.monotonic() - t0 < 1.0
    assert svc.drain(0.2) is False
    sc.gate.set()
    assert svc.drain(5) is True
    assert [u for u, _ in got] == ["a", "c", "d"] and got[0][1] == {"n": 1}
    assert svc.status()["dropped"] == 1 and svc.status()["completed"] == 3 and svc.status()["model"] == "ready"
    svc.stop()


def test_service_errors_are_contained_and_score_now_works() -> None:
    sc = SlowScorer()
    sc.gate.set()
    errors: list[str] = []
    svc = AssessmentService(lambda: sc, on_error=errors.append)
    svc.submit(AUDIO, utterance_id="boom")
    svc.submit(AUDIO, utterance_id="ok")
    assert svc.drain(5)
    assert svc.failed == 1 and errors and "bad audio" in errors[0]
    assert svc.score_now(AssessJob(audio=AUDIO, utterance_id="sync"))["utterance_id"] == "sync"
    svc.warmup()
    assert svc.drain(5)
    svc.stop()


def test_coach_pipeline_submits_assessment_without_blocking() -> None:
    from oral_coach.coach import CoachPipeline
    from oral_coach.gpu_config import GPUInfo, GPUTier, select_config
    from tests.test_coach_pipeline import FakeLLM, FakeSTT, FakeTTS

    class WordSTT(FakeSTT):
        def transcribe_words(self, audio, *, language="en"):
            return self.transcript, [TimedWord("Hello", 0.0, 0.4, 0.9), TimedWord("there.", 0.45, 0.8, 0.9)]

    class FakeAssessor:
        def __init__(self) -> None:
            self.jobs: list[dict] = []

        def submit(self, audio, **kw):
            self.jobs.append(kw)
            return True

    config = select_config(GPUInfo(name="NVIDIA L4", vram_gb=22.5, tier=GPUTier.L4))
    coach = CoachPipeline(config, llm=FakeLLM(["Nice to meet you!"]), stt=WordSTT("Hello there."), tts=FakeTTS(),
                          enable_live_silent_notes=False)
    activity: list[str] = []
    coach.activity_hook = activity.append
    coach.assessor = FakeAssessor()
    list(coach.stream_reply_for_audio((16000, np.zeros(16000, dtype=np.float32))))
    job = coach.assessor.jobs[0]
    assert job["transcript"] == "Hello there." and [w.text for w in job["words"]] == ["Hello", "there."]
    assert job["utterance_id"].endswith("#0") and job["context"]["turn_index"] == 0
    assert job["context"]["session"] is coach.session
    assert activity == ["audio"]
    # without an assessor the pipeline still uses plain transcribe()
    coach.assessor = None
    assert list(coach.stream_reply_for_audio((16000, np.zeros(16000, dtype=np.float32))))


def test_controller_on_assessment_stores_and_publishes(tmp_path: Path) -> None:
    from oral_coach.session import PracticeSession
    from tests.test_avatar_app import _controller

    ctrl = _controller(tmp_path)
    session = PracticeSession()
    ctrl.on_assessment({"utterance_id": "x#0", "scores": {"total": 80}}, {"session": session, "turn_index": 0})
    assert session.assessments[0]["utterance_id"] == "x#0"
    ev = [e for e in ctrl.bus.recent() if e["type"] == "assessment"][-1]
    assert ev["assessment"]["scores"]["total"] == 80 and ev["turn_index"] == 0
    hits: list[str] = []
    ctrl.activity_hook = hits.append
    ctrl.on_duplex_input(0.001, 0.08)
    for _ in range(4):  # 0.32 s of speech: not yet
        ctrl.on_duplex_input(0.2, 0.08)
    assert hits == []
    ctrl.on_duplex_input(0.01, 0.08)  # quiet frame (fan noise) resets the run
    for _ in range(5):  # 0.40 s sustained speech -> activity
        ctrl.on_duplex_input(0.2, 0.08)
    assert hits == ["audio"]
    for _ in range(50):  # steady room noise below -32 dBFS never counts
        ctrl.on_duplex_input(0.02, 0.08)
    assert hits == ["audio"]


# ------------------------------------------------------------------------- real model (optional)


def _real_model_dir() -> str | None:
    d = os.environ.get("ORAL_TEST_PHONEME_MODEL_DIR")
    return d if d and Path(d, "config.json").is_file() else None


def test_espeak_g2p_matches_model_inventory() -> None:
    pytest.importorskip("phonemizer")
    pytest.importorskip("espeakng_loader")
    phones = EspeakG2P().phonemize_words(["think", "the", "car", "water"])
    assert phones[0] == ("θ", "ɪ", "ŋ", "k") and phones[1] == ("ð", "ə")
    assert phones[2] == ("k", "ɑːɹ") and phones[3][-1] == "ɚ"


@pytest.mark.skipif(_real_model_dir() is None, reason="set ORAL_TEST_PHONEME_MODEL_DIR to run the real model")
def test_real_model_scores_synthetic_audio_quickly() -> None:
    from oral_coach.assess.pronunciation import PhonemeCTCModel

    model = PhonemeCTCModel(local_dir=_real_model_dir(), device="cpu")
    sc = PronunciationScorer(model)
    rng = np.random.default_rng(0)
    res = sc.assess((16000, rng.normal(0, 0.05, 32000).astype(np.float32)), reference_text="hello world", mode="read_aloud")
    assert res["scores"]["accuracy"] is not None and res["scores"]["accuracy"] < 60  # noise is not "hello world"


def test_duplex_switch_unloads_assessment_model(tmp_path: Path) -> None:
    from tests.test_avatar_app import _controller

    coord = _controller(tmp_path).coordinator

    class M:
        loaded = True

        def load(self):
            self.loaded = True

        def unload(self):
            self.loaded = False

    model = M()
    sc = type("S", (), {"model": model, "assess": lambda self, *a, **k: {}})()
    svc = AssessmentService(lambda: sc)
    svc._ensure_scorer()
    coord.assessor = svc
    coord.ensure_duplex_ready()
    assert model.loaded is False and svc.status()["model"] == "idle"


def test_service_warms_ctc_once_before_ready(monkeypatch):
    from types import SimpleNamespace
    from oral_coach.assess.pronunciation import PhonemeCTCModel

    calls = []
    model = PhonemeCTCModel()
    monkeypatch.setattr(model, "load", lambda: calls.append("load"))

    def forward(wave):
        assert wave.shape == (16_000,) and wave.dtype == np.float32
        calls.append(service.load_state)

    monkeypatch.setattr(model, "log_probs", forward)
    service = AssessmentService(lambda: SimpleNamespace(model=model))
    assert service.load_now() == service.load_now() == ""
    assert calls == ["load", "loading"]
    assert service.load_state == "ready" and service.completed == 0
