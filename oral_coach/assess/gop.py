"""CTC forced alignment + local CTC "goodness of pronunciation" (numpy only).

Input is a phoneme posteriorgram ``log_probs`` (T x V, natural log, rows sum to 1 after
exp) from a CTC phoneme recognizer, the CTC blank id, and the canonical (expected)
phone-id sequence from G2P.

1. :func:`ctc_force_align` -- Viterbi alignment of the canonical sequence. Gives each
   phone its frames (CTC posteriors are "peaky": usually 1-3 frames per phone, blanks in
   between) and word timings.
2. :func:`local_gop` -- for every canonical phone ``c_i`` we compare the CTC likelihood of
   the local window ``[c_{i-1}, c_i, c_{i+1}]`` against every competitor in which ``c_i``
   is replaced by another English phone or deleted, over the frames of that window.
   This is the "alignment-free"/CTC-based GOP idea (Cao et al., 2024; Xu et al., 2021:
   LPP / LPR features), made local so it costs O(window) per phone instead of a full
   utterance CTC pass per competitor:

   * ``posterior``  = P(canonical) / sum(P(all hypotheses))  (uniform prior), in [0, 1]
   * ``lpr``        = log P(canonical) - max log P(competitor)   (> 0: canonical wins)
   * ``lpp``        = mean frame log-posterior of ``c_i`` on its aligned frames
   * ``actual``     = the best hypothesis (canonical phone, another phone, or deletion)

All functions are deterministic numpy; a 5 s utterance (250 frames, ~50 phones, 58
competitors each) takes a few milliseconds.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Sequence

import numpy as np

NEG_INF = -1e30
DELETION = -1  # pseudo phone id for "phone deleted"


@dataclass(frozen=True)
class Alignment:
    """Viterbi CTC alignment of a label sequence."""

    label_frames: list[tuple[int, int]]  # per label: [first, last] frame on its label state
    score: float  # Viterbi path log-likelihood
    num_frames: int

    def label_region(self, i: int) -> tuple[int, int]:
        """Frames "owned" by label ``i``: from its first frame to the next label's first frame."""
        start = self.label_frames[i][0]
        end = self.label_frames[i + 1][0] if i + 1 < len(self.label_frames) else self.num_frames
        return start, end


@dataclass(frozen=True)
class PhoneGop:
    index: int
    canonical: int
    actual: int  # phone id, or DELETION
    posterior: float  # posterior mass of the canonical phone + accepted variants
    lpr: float
    lpp: float
    start_frame: int
    end_frame: int  # inclusive last label frame
    alternatives: tuple[tuple[int, float], ...] = ()  # top competitors (id, posterior)
    accepted_actual: bool = True  # best hypothesis is the canonical phone or an accepted variant
    # GOPT-style feature vectors in ``candidates`` order (+ deletion for ``hyp_logpost``):
    # local CTC log-posterior of every substitution hypothesis, and the mean frame
    # log-posterior of every candidate phone over this phone's aligned frames.
    hyp_logpost: tuple[float, ...] = ()
    frame_logpost: tuple[float, ...] = ()


def log_softmax(logits: np.ndarray) -> np.ndarray:
    x = np.asarray(logits, dtype=np.float64)
    m = x.max(axis=-1, keepdims=True)
    return (x - m - np.log(np.exp(x - m).sum(axis=-1, keepdims=True))).astype(np.float32)


def greedy_decode(
    log_probs: np.ndarray, blank: int, allowed: Sequence[int] | None = None
) -> list[tuple[int, int, int]]:
    """Best-path CTC decoding: ``[(label, first_frame, last_frame), ...]``.

    ``allowed`` restricts the output to these labels (+ blank), e.g. English phones of a
    multilingual phoneme model.
    """
    lp = np.asarray(log_probs)
    if allowed is not None:
        keep = sorted(set(int(a) for a in allowed) | {int(blank)})
        sub = lp[:, keep].argmax(axis=-1)
        best = np.asarray(keep)[sub]
    else:
        best = lp.argmax(axis=-1)
    out: list[tuple[int, int, int]] = []
    prev = blank
    for t, lab in enumerate(best.tolist()):
        if lab != blank and lab != prev:
            out.append((lab, t, t))
        elif lab != blank and lab == prev and out:
            out[-1] = (lab, out[-1][1], t)
        prev = lab
    return out


def _extended(labels: Sequence[int], blank: int) -> np.ndarray:
    ext = np.full(2 * len(labels) + 1, blank, dtype=np.int64)
    ext[1::2] = np.asarray(labels, dtype=np.int64)
    return ext


def ctc_force_align(log_probs: np.ndarray, labels: Sequence[int], blank: int) -> Alignment | None:
    """Viterbi-align ``labels`` to ``log_probs``; ``None`` if the audio is too short."""
    lp = np.asarray(log_probs, dtype=np.float64)
    T = lp.shape[0]
    N = len(labels)
    if N == 0 or T == 0:
        return None
    ext = _extended(labels, blank)
    S = ext.size
    repeats = sum(1 for a, b in zip(labels, labels[1:]) if a == b)
    if T < N + repeats:
        return None
    # allow skip s-2 -> s when ext[s] is a label different from ext[s-2]
    can_skip = np.zeros(S, dtype=bool)
    can_skip[2:] = (ext[2:] != blank) & (ext[2:] != ext[:-2])
    emit = lp[:, ext]  # T x S
    dp = np.full(S, NEG_INF)
    dp[0] = emit[0, 0]
    if S > 1:
        dp[1] = emit[0, 1]
    back = np.zeros((T, S), dtype=np.int8)  # 0 stay, 1 from s-1, 2 from s-2
    for t in range(1, T):
        stay = dp
        prev1 = np.concatenate(([NEG_INF], dp[:-1]))
        prev2 = np.concatenate(([NEG_INF, NEG_INF], dp[:-2]))
        prev2 = np.where(can_skip, prev2, NEG_INF)
        stacked = np.stack([stay, prev1, prev2])
        arg = stacked.argmax(axis=0)
        best = stacked[arg, np.arange(S)]
        back[t] = arg
        dp = best + emit[t]
    end_candidates = [S - 1, S - 2] if S > 1 else [S - 1]
    s = max(end_candidates, key=lambda k: dp[k])
    score = float(dp[s])
    if score <= NEG_INF / 2:
        return None
    states = np.empty(T, dtype=np.int64)
    for t in range(T - 1, -1, -1):
        states[t] = s
        s -= int(back[t, s])
    frames: list[list[int]] = [[-1, -1] for _ in range(N)]
    for t, st in enumerate(states.tolist()):
        if st % 2 == 1:
            k = st // 2
            if frames[k][0] < 0:
                frames[k][0] = t
            frames[k][1] = t
    if any(f[0] < 0 for f in frames):
        return None
    return Alignment(label_frames=[(a, b) for a, b in frames], score=score, num_frames=T)


def batched_ctc_loglik(log_probs: np.ndarray, hyps: Sequence[Sequence[int]], blank: int) -> np.ndarray:
    """CTC log-likelihood ``log P(hyp | frames)`` for several label sequences at once."""
    lp = np.asarray(log_probs, dtype=np.float64)
    T = lp.shape[0]
    H = len(hyps)
    if H == 0:
        return np.zeros(0)
    max_len = max(len(h) for h in hyps)
    S = 2 * max_len + 1
    ext = np.full((H, S), blank, dtype=np.int64)
    valid = np.zeros((H, S), dtype=bool)
    lengths = np.zeros(H, dtype=np.int64)
    for k, h in enumerate(hyps):
        e = _extended(h, blank)
        ext[k, : e.size] = e
        valid[k, : e.size] = True
        lengths[k] = e.size
    can_skip = np.zeros((H, S), dtype=bool)
    can_skip[:, 2:] = (ext[:, 2:] != blank) & (ext[:, 2:] != ext[:, :-2]) & valid[:, 2:]
    emit = lp[:, ext]  # T x H x S
    emit = np.where(valid[None], emit, NEG_INF)
    alpha = np.full((H, S), NEG_INF)
    alpha[:, 0] = emit[0, :, 0]
    alpha[:, 1] = np.where(lengths > 1, emit[0, :, 1], NEG_INF)
    for t in range(1, T):
        prev1 = np.concatenate([np.full((H, 1), NEG_INF), alpha[:, :-1]], axis=1)
        prev2 = np.concatenate([np.full((H, 2), NEG_INF), alpha[:, :-2]], axis=1)
        prev2 = np.where(can_skip, prev2, NEG_INF)
        alpha = np.logaddexp(np.logaddexp(alpha, prev1), prev2) + emit[t]
    rows = np.arange(H)
    last = alpha[rows, lengths - 1]
    second = np.where(lengths > 1, alpha[rows, np.maximum(lengths - 2, 0)], NEG_INF)
    return np.logaddexp(last, second)


def local_gop(
    log_probs: np.ndarray,
    labels: Sequence[int],
    blank: int,
    candidates: Sequence[int],
    alignment: Alignment | None = None,
    *,
    context: int = 1,
    top_k: int = 3,
    accepted: Sequence[Sequence[int]] | None = None,
) -> list[PhoneGop]:
    """Local CTC GOP for every canonical phone (see module docstring).

    ``accepted[i]`` lists phone ids that also count as a correct realisation of label
    ``i`` (reduced vowels, flaps, non-rhotic variants...). ``posterior`` is then the total
    posterior mass of the accepted hypotheses and ``lpr`` compares the accepted mass with
    the best non-accepted competitor.
    """
    lp = np.asarray(log_probs, dtype=np.float64)
    labels = list(labels)
    if alignment is None:
        alignment = ctc_force_align(lp, labels, blank)
    if alignment is None:
        return []
    N = len(labels)
    cand = [int(c) for c in candidates]
    slot = {c: k for k, c in enumerate(cand)}
    slot[DELETION] = len(cand)
    floor = float(np.log(1e-6))
    results: list[PhoneGop] = []
    for i, canon in enumerate(labels):
        lo = max(0, i - context)
        hi = min(N - 1, i + context)
        f0 = alignment.label_region(lo)[0] if lo > 0 else 0
        f1 = alignment.label_region(hi)[1]
        window = lp[f0:f1]
        left, right = labels[lo:i], labels[i + 1 : hi + 1]
        alts = [c for c in cand if c != canon]
        hyps: list[list[int]] = [left + [canon] + right]
        hyps += [left + [a] + right for a in alts]
        hyp_ids = [canon] + alts
        if left or right:  # a lone phone cannot be "deleted" into an empty hypothesis
            hyps.append(left + right)
            hyp_ids.append(DELETION)
        ll = batched_ctc_loglik(window, hyps, blank)
        norm = ll - np.logaddexp.reduce(ll)
        post = np.exp(norm)
        ok_ids = set(accepted[i]) if accepted is not None else set()
        ok_ids.add(canon)
        ok_mask = np.array([h in ok_ids for h in hyp_ids])
        best = int(np.argmax(ll))
        ok_ll = np.logaddexp.reduce(ll[ok_mask])
        competitors = ll[~ok_mask]
        lpr = float(ok_ll - competitors.max()) if competitors.size else 0.0
        a, b = alignment.label_frames[i]
        lpp = float(lp[a : b + 1, canon].mean())
        order = np.argsort(-post[1:])[:top_k] + 1
        hyp_vec = np.full(len(cand) + 1, floor)
        for k, h in enumerate(hyp_ids):
            if h in slot:
                hyp_vec[slot[h]] = max(floor, float(norm[k]))
        frame_vec = np.maximum(lp[a : b + 1][:, cand].mean(axis=0), floor) if cand else np.zeros(0)
        results.append(
            PhoneGop(
                index=i,
                canonical=canon,
                actual=hyp_ids[best],
                posterior=float(post[ok_mask].sum()),
                lpr=lpr,
                lpp=lpp,
                start_frame=a,
                end_frame=b,
                alternatives=tuple((hyp_ids[k], float(post[k])) for k in order),
                accepted_actual=bool(ok_mask[best]),
                hyp_logpost=tuple(np.round(hyp_vec, 4).tolist()),
                frame_logpost=tuple(np.round(frame_vec, 4).tolist()),
            )
        )
    return results


def edit_alignment(ref: Sequence[str], hyp: Sequence[str]) -> list[tuple[int | None, int | None]]:
    """Levenshtein alignment pairs ``(ref_index | None, hyp_index | None)``."""
    n, m = len(ref), len(hyp)
    d = np.zeros((n + 1, m + 1), dtype=np.int32)
    d[:, 0] = np.arange(n + 1)
    d[0, :] = np.arange(m + 1)
    for i in range(1, n + 1):
        for j in range(1, m + 1):
            d[i, j] = min(d[i - 1, j] + 1, d[i, j - 1] + 1, d[i - 1, j - 1] + (ref[i - 1] != hyp[j - 1]))
    pairs: list[tuple[int | None, int | None]] = []
    i, j = n, m
    while i > 0 or j > 0:
        if i > 0 and j > 0 and d[i, j] == d[i - 1, j - 1] + (ref[i - 1] != hyp[j - 1]):
            pairs.append((i - 1, j - 1))
            i, j = i - 1, j - 1
        elif i > 0 and d[i, j] == d[i - 1, j] + 1:
            pairs.append((i - 1, None))
            i -= 1
        else:
            pairs.append((None, j - 1))
            j -= 1
    pairs.reverse()
    return pairs
