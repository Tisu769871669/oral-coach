"""CTC alignment + local GOP on synthetic posteriorgrams (no model needed)."""

from __future__ import annotations

import itertools

import numpy as np
import pytest

from oral_coach.assess.gop import (
    DELETION,
    batched_ctc_loglik,
    ctc_force_align,
    edit_alignment,
    greedy_decode,
    local_gop,
    log_softmax,
)

V = 6  # 0 blank, 1..5 phones
BLANK = 0


def posteriorgram(frames: list[int], peak: float = 0.9) -> np.ndarray:
    """One frame per entry; the given id gets ``peak`` probability, the rest share the remainder."""
    T = len(frames)
    p = np.full((T, V), (1 - peak) / (V - 1))
    for t, k in enumerate(frames):
        p[t, k] = peak
    return np.log(p).astype(np.float32)


def brute_force_ctc(lp: np.ndarray, labels: list[int]) -> float:
    T = lp.shape[0]
    total = -np.inf
    for path in itertools.product(range(V), repeat=T):
        collapsed = []
        prev = None
        for k in path:
            if k != prev and k != BLANK:
                collapsed.append(k)
            prev = k
        if collapsed == labels:
            total = np.logaddexp(total, sum(lp[t, k] for t, k in enumerate(path)))
    return float(total)


def test_batched_ctc_matches_brute_force() -> None:
    rng = np.random.default_rng(1)
    lp = log_softmax(rng.normal(size=(4, V)))
    hyps = [[1, 2], [1], [3, 3], [2, 1, 4]]
    got = batched_ctc_loglik(lp, hyps, BLANK)
    for g, h in zip(got, hyps):
        assert g == pytest.approx(brute_force_ctc(lp, h), abs=1e-6)


def test_force_align_places_labels_on_spikes() -> None:
    lp = posteriorgram([0, 1, 1, 0, 0, 2, 0, 3, 0])
    ali = ctc_force_align(lp, [1, 2, 3], BLANK)
    assert ali is not None
    assert ali.label_frames == [(1, 2), (5, 5), (7, 7)]
    assert ali.label_region(0) == (1, 5) and ali.label_region(2) == (7, 9)
    # repeated label needs a blank in between -> needs enough frames
    assert ctc_force_align(posteriorgram([1, 1]), [1, 1], BLANK) is None
    assert ctc_force_align(posteriorgram([1, 0, 1]), [1, 1], BLANK).label_frames == [(0, 0), (2, 2)]
    assert ctc_force_align(posteriorgram([]).reshape(0, V), [1], BLANK) is None


def test_local_gop_correct_substituted_deleted() -> None:
    cands = [1, 2, 3, 4, 5]
    # spoken: 1 2 3 (correct)
    good = local_gop(posteriorgram([0, 1, 0, 2, 0, 3, 0]), [1, 2, 3], BLANK, cands)
    assert [g.actual for g in good] == [1, 2, 3]
    assert all(g.posterior > 0.85 and g.lpr > 3 for g in good)
    # spoken: 1 4 3 but expected 1 2 3 -> phone 1 substituted by 4
    sub = local_gop(posteriorgram([0, 1, 0, 4, 0, 3, 0]), [1, 2, 3], BLANK, cands)
    assert sub[1].actual == 4 and sub[1].posterior < 0.1 and sub[1].lpr < 0
    assert sub[1].alternatives[0][0] == 4
    assert sub[0].actual == 1 and sub[2].actual == 3
    # spoken: 1 3 (phone 2 dropped)
    dele = local_gop(posteriorgram([0, 1, 0, 0, 0, 3, 0]), [1, 2, 3], BLANK, cands)
    assert dele[1].actual == DELETION and dele[1].posterior < 0.5


def test_accepted_variants_count_as_correct() -> None:
    lp = posteriorgram([0, 1, 0, 4, 0, 3, 0])
    res = local_gop(lp, [1, 2, 3], BLANK, [1, 2, 3, 4, 5], accepted=[[1], [2, 4], [3]])
    assert res[1].actual == 4 and res[1].accepted_actual is True and res[1].posterior > 0.85 and res[1].lpr > 0


def test_greedy_decode_and_allowed_subset() -> None:
    lp = posteriorgram([0, 1, 1, 0, 5, 0, 2])
    assert greedy_decode(lp, BLANK) == [(1, 1, 2), (5, 4, 4), (2, 6, 6)]
    # restrict to {1, 2}: frame 4 falls back to the best allowed label (blank here)
    assert [lab for lab, *_ in greedy_decode(lp, BLANK, allowed=[1, 2])] == [1, 2]


def test_edit_alignment() -> None:
    pairs = edit_alignment(["k", "æ", "t"], ["k", "ɑ", "t", "s"])
    assert pairs == [(0, 0), (1, 1), (2, 2), (None, 3)]
    assert edit_alignment(["a", "b"], ["b"]) == [(0, None), (1, 0)]
