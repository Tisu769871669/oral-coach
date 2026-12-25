"""tools/bench_assess.py offline parts: stats, isotonic fit, evaluate / fit from a dump."""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path

import numpy as np
import pytest

from oral_coach.assess.calibration import Calibration

REPO = Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location("bench_assess", REPO / "tools" / "bench_assess.py")
bench = importlib.util.module_from_spec(spec)
assert spec.loader is not None
spec.loader.exec_module(bench)


def synthetic_records(n: int = 60, seed: int = 0) -> list[dict]:
    """Utterances whose human scores grow with the (noisy) model posteriors."""
    rng = np.random.default_rng(seed)
    recs = []
    for i in range(n):
        quality = rng.uniform(0.2, 1.0)
        words = []
        for _ in range(4):
            posts = np.clip(quality + rng.normal(0, 0.15, 3), 0, 1).tolist()
            human_word = float(np.clip(round(10 * quality + rng.normal(0, 1)), 0, 10))
            pairs = [(p, float(2 if p > 0.6 else 1 if p > 0.3 else 0)) for p in posts]
            words.append({"human": human_word, "posteriors": posts, "pairs": pairs})
        recs.append({
            "n": i, "text": "x", "audio_seconds": 3.0, "timing_ms": {"model": 20.0, "gop": 5.0, "total": 30.0},
            "human": {"accuracy": round(10 * quality), "fluency": 8, "total": round(10 * quality)},
            "fluency_score": 80, "completeness": 100, "words": words, "warnings": [],
        })
    return recs


def test_stats_helpers() -> None:
    assert bench.pearson([1, 2, 3], [2, 4, 6]) == pytest.approx(1.0)
    assert bench.pearson([1, 1, 1], [1, 2, 3]) is None and bench.pearson([1], [1]) is None
    assert bench.spearman([1, 2, 3, 4], [1, 4, 9, 16]) == pytest.approx(1.0)
    xs, fit = bench.isotonic(np.array([0.1, 0.2, 0.3, 0.4]), np.array([1.0, 3.0, 2.0, 4.0]))
    assert fit.tolist() == [1.0, 2.5, 2.5, 4.0]
    knots = bench.knots_from_isotonic(np.linspace(0, 1, 50), np.linspace(0, 100, 50), n=6)
    xs = [k[0] for k in knots]
    ys = [k[1] for k in knots]
    assert xs == sorted(set(xs)) and ys == sorted(ys) and xs[0] == 0.0 and xs[-1] == 1.0


def test_ipa_to_arpabet_and_phone_pairs() -> None:
    assert bench.ipa_to_arpa_seq("ɑːɹ") == ("AA", "R") and bench.ipa_to_arpa_seq("θ") == ("TH",)
    ours = {"phonemes": [{"ipa": "k", "posterior": 0.9}, {"ipa": "ɑːɹ", "posterior": 0.4}]}
    human = {"phones": ["K", "AA0", "R"], "phones-accuracy": [2.0, 1.0, 1.5]}
    assert bench.phone_pairs(ours, human) == [(0.9, 2.0), (0.4, 1.25)]  # composite phone: mean of AA + R
    assert bench.phone_labels(ours, {"phones": ["K"], "phones-accuracy": [1.0]}) == [1.0, None]


def test_evaluate_and_fit_from_records() -> None:
    recs = synthetic_records()
    base = bench.evaluate(recs, Calibration())
    assert base["sentence_accuracy_pcc"] > 0.7 and base["word_accuracy_pcc"] > 0.5 and base["n_utterances"] == 60
    fitted = bench.fit_calibration(recs, Calibration(), fit_phone=False, name="t", source="unit")
    assert fitted.phone_knots == Calibration().phone_knots  # phone map kept unless --fit-phone
    assert fitted.word_knots == Calibration().word_knots  # word map kept unless --fit-word-map
    mapped = bench.fit_calibration(recs, Calibration(), fit_phone=False, fit_word_map=True, name="t", source="unit")
    assert mapped.word_knots[0] == [0.0, 0.0]  # anchored: noise scores ~0
    after = bench.evaluate(recs, fitted)
    assert after["word_accuracy_pcc"] >= base["word_accuracy_pcc"] - 0.05
    with_phone = bench.fit_calibration(recs, Calibration(), fit_phone=True, name="t", source="unit")
    assert with_phone.phone_knots[0] == [0.0, 0.0]
    sp = bench.speed_stats(recs)
    assert sp["speed_ms"]["model"]["mean"] == 20.0 and sp["rtf"] == pytest.approx(0.01)


def test_cli_from_dump(tmp_path: Path) -> None:
    dump = tmp_path / "d.jsonl"
    dump.write_text("".join(json.dumps(r) + "\n" for r in synthetic_records()), encoding="utf-8")
    out = tmp_path / "cal.json"
    rep = tmp_path / "rep.json"
    assert bench.main(["--from-dump", str(dump), "--fit-out", str(out), "--json-out", str(rep)]) == 0
    data = json.loads(rep.read_text(encoding="utf-8"))[0]
    assert data["utterances"] == 60 and "correlation_with_fitted_calibration" in data
    assert Calibration.from_dict(json.loads(out.read_text(encoding="utf-8"))).name.startswith("so762-")


def test_validation_gate() -> None:
    good = {"sentence_accuracy_pcc": 0.7, "word_accuracy_pcc": 0.5, "phone_score_pcc": 0.45,
            "sentence_fluency_pcc": 0.5, "n_utterances": 2500}
    v = bench.validation_verdict(good, "test")
    assert v["pronunciation"] is True and v["fluency"] is False and v["enough_data"]
    assert bench.validation_verdict(good, "train")["pronunciation"] is False  # only the held-out test split counts
    assert bench.validation_verdict(dict(good, n_utterances=300), "test")["pronunciation"] is False
    assert bench.validation_verdict(dict(good, word_accuracy_pcc=None), "test")["pronunciation"] is False
