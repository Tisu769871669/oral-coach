#!/usr/bin/env python3
"""Recompute the published correlations from the features in ``eval/`` (CPU, numpy only).

    python tools/evaluate.py            # the four headline numbers, both versions
    python tools/evaluate.py --detail   # + 95 % intervals, children / adults, unseen sentences,
                                        #   and what the scores are worth as a yes / no answer

``eval/features/test.npz`` holds what the phoneme model and the GOP step produced on an L4 for
all 2500 test utterances, next to the expert scores. Version 1 maps those GOP posteriors to
scores with a fixed curve; version 2 feeds the same features to the 100 KB head in ``eval/heads``
using the inference code the engine runs. What this cannot check is the step before: audio ->
phoneme posteriors needs the 1.3 GB model (``tools/bench_assess.py``).
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path
from typing import Any

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from oral_coach.assess.calibration import Calibration, load_calibration  # noqa: E402
from oral_coach.assess.dumps import read_records  # noqa: E402
from oral_coach.assess.head import HeadModel, load_head  # noqa: E402
from oral_coach.assess.versions import SHIPPED_HEAD  # noqa: E402
from oral_coach.assess.validation import FLUENCY_THRESHOLDS, PRONUNCIATION_THRESHOLDS  # noqa: E402

THRESHOLDS = {**PRONUNCIATION_THRESHOLDS, **FLUENCY_THRESHOLDS}
LEVELS = [("sentence_accuracy_pcc", "sentence"), ("word_accuracy_pcc", "word"), ("phone_pcc", "phoneme"),
          ("sentence_fluency_pcc", "fluency")]
Pairs = dict[str, tuple[np.ndarray, np.ndarray]]


def score(rec: dict[str, Any], head: HeadModel | None, cal: Calibration) -> Pairs:
    """(machine, expert) pairs of one utterance for the four levels."""
    words = rec["words"]
    if head is not None:
        pred = head.predict(rec["features"])
        phones, word = pred["phone"], [pred["word"][k] for k in range(len(words))]
        acc, flu = pred["utt"]["accuracy"], pred["utt"]["fluency"]
    else:
        per_word = [[cal.phone_score(p) for p in w["posteriors"]] for w in words]
        phones = [s for w in per_word for s in w]
        word = [cal.word_score(w) for w in per_word]
        acc = float(np.average(word, weights=[len(w) for w in per_word]))
        flu = rec["fluency_score"]
    labels = [y for w in words for y in w["phone_labels"]]
    keep = [k for k, y in enumerate(labels) if y is not None]  # phones the experts' transcript also has
    if flu is None:  # version 1 has no fluency score when the alignment failed
        flu = np.nan
    return {
        "sentence_accuracy_pcc": (np.array([acc]), np.array([rec["human"]["accuracy"]])),
        "word_accuracy_pcc": (np.array(word), np.array([w["human"] for w in words])),
        "phone_pcc": (np.array([phones[k] for k in keep]), np.array([labels[k] for k in keep])),
        "sentence_fluency_pcc": (np.array([flu]), np.array([rec["human"]["fluency"]])),
    }


def pcc(items: list[Pairs], key: str) -> float:
    x = np.concatenate([p[key][0] for p in items])
    y = np.concatenate([p[key][1] for p in items])
    ok = ~np.isnan(x)
    return float(np.corrcoef(x[ok], y[ok])[0, 1])


def speaker_interval(items: list[Pairs], speakers: list[str], key: str, n: int = 1000) -> tuple[float, float]:
    """95 % bootstrap interval, resampling whole speakers (their sentences are not independent)."""
    stats = []
    for s in sorted(set(speakers)):
        x = np.concatenate([p[key][0] for p, t in zip(items, speakers) if t == s])
        y = np.concatenate([p[key][1] for p, t in zip(items, speakers) if t == s])
        stats.append([len(x), x.sum(), y.sum(), (x * x).sum(), (y * y).sum(), (x * y).sum()])
    m = np.array(stats)
    rng = np.random.default_rng(0)
    c, sx, sy, sxx, syy, sxy = m[rng.integers(0, len(m), (n, len(m)))].sum(axis=1).T
    r = (c * sxy - sx * sy) / np.sqrt((c * sxx - sx**2) * (c * syy - sy**2))
    return tuple(np.percentile(r, [2.5, 97.5]))


def decisions(recs: list[dict[str, Any]], items: list[Pairs], totals: list[float]) -> None:
    """Correlation says the order is right; this says how often a cut-off is."""
    acc = np.concatenate([p["sentence_accuracy_pcc"][0] for p in items])
    acc_y = 10 * np.concatenate([p["sentence_accuracy_pcc"][1] for p in items])
    print(f"\n    sentence accuracy, 0-100: mean absolute error {np.abs(acc - acc_y).mean():.1f} "
          f"(always answering the expert median: {np.abs(acc_y - np.median(acc_y)).mean():.1f})")
    word = np.concatenate([p["word_accuracy_pcc"][0] for p in items])
    bad = np.concatenate([p["word_accuracy_pcc"][1] for p in items]) <= 5
    red = word < 65  # what the page marks red
    print(f"    words the experts gave 5/10 or less: {bad.sum()}; marked red (< 65): {(red & bad).sum() / bad.sum():.0%} of them; "
          f"{(red & bad).sum() / red.sum():.0%} of red words are such words")
    phone = np.concatenate([p["phone_pcc"][0] for p in items])
    wrong = np.concatenate([p["phone_pcc"][1] for p in items]) <= 1
    red = phone < 65
    print(f"    phonemes the experts gave 1/2 or less: {wrong.sum()}; marked red (< 65): {(red & wrong).sum() / wrong.sum():.0%} of them; "
          f"{(red & wrong).sum() / red.sum():.0%} of red phonemes are such phonemes")
    ours, theirs = np.round(totals) >= 80, np.array([r["human"]["total"] for r in recs]) >= 8
    print(f"    80-point pass line: experts pass {theirs.mean():.0%}, we pass {ours.mean():.0%}, same answer {(ours == theirs).mean():.0%}")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--features", default=str(ROOT / "eval" / "features" / "test.npz"))
    ap.add_argument("--head", default=str(ROOT / "eval" / "heads" / SHIPPED_HEAD))
    ap.add_argument("--detail", action="store_true")
    args = ap.parse_args(argv)

    recs = [r for r in read_records(args.features) if r["word_count_match"] and r["features"] and r["words"]]
    head, cal = load_head(args.head), load_calibration()
    v1 = [score(r, None, cal) for r in recs]
    v2 = [score(r, head, cal) for r in recs]
    speakers = [r["speaker"] for r in recs]
    print(f"{len(recs)} test utterances, {len(set(speakers))} speakers; Pearson correlation with the expert scores\n")
    row = "{:<28}" + "{:>16}" * 4
    print(row.format("", *(n for _, n in LEVELS)))
    print(row.format("pass mark", *(f"{THRESHOLDS[k]:.2f}" for k, _ in LEVELS)))
    print(row.format("v1: GOP + fixed curve", *(f"{pcc(v1, k):.3f}" for k, _ in LEVELS)))
    print(row.format("v2: GOP features + head", *(f"{pcc(v2, k):.3f}" for k, _ in LEVELS)))
    if args.detail:
        ci = [speaker_interval(v2, speakers, k) for k, _ in LEVELS]
        print(row.format("    95 % interval", *(f"{a:.3f}-{b:.3f}" for a, b in ci)))
        train = ROOT / "eval" / "features" / "train.npz"
        with np.load(train, allow_pickle=False) as z:
            seen, tr_speakers = set(z["text"].tolist()), set(z["speaker"].tolist())
        print(f"    speakers also in train: {len(tr_speakers & set(speakers))}")
        groups = [("children (under 18)", [0 <= r["age"] < 18 for r in recs]), ("adults", [r["age"] >= 18 for r in recs]),
                  ("sentence text not in train", [r["text"] not in seen for r in recs])]
        for name, mask in groups:
            part = [p for p, m in zip(v2, mask) if m]
            print(row.format(f"    {name}", *(f"{pcc(part, k):.3f}" for k, _ in LEVELS)) + f"   n={len(part)}")
        decisions(recs, v2, [head.predict(r["features"])["utt"]["total"] for r in recs])
    ok = all(pcc(v2, k) >= THRESHOLDS[k] for k, _ in LEVELS)
    print(f"\nv2 {'passes' if ok else 'FAILS'} all four pass marks")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
