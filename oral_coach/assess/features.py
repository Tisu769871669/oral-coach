"""GOPT-lite input features (one vector per expected phone + one per utterance).

Built by :class:`~oral_coach.assess.pronunciation.PronunciationScorer` from the local CTC
GOP results, dumped by ``tools/bench_assess.py --dump`` for training
(``tools/train_assess_head.py``) and fed to :mod:`oral_coach.assess.head` at inference.
Pure numpy / stdlib. Bump :data:`FEATURE_VERSION` whenever the layout changes: a head
trained on another version is refused.

Per phone (``phone_feats`` row):
``hyp_logpost`` (C+1: local CTC log-posterior of every substitution + deletion) ++
``frame_logpost`` (C: mean frame log-posterior of every candidate phone) ++ scalars
(posterior, LPR, LPP, duration, gap before, relative position in word, word start, word
end, word length, status one-hot x4). ``phone_idx`` (index into the inventory, C = unknown)
goes to an embedding, ``word_idx`` groups phones into words.

Per utterance (``utt_feats``): duration, WPM, articulation WPM, phonation ratio, pauses
per minute, long pauses, mean pause, mean length of run, fillers per 100 words,
untranscribed hesitations, repetitions + self-corrections, number of words, number of
phones.
"""

from __future__ import annotations

import hashlib
from typing import Any, Sequence

import numpy as np

from oral_coach.assess.versions import FEATURE_VERSION  # noqa: F401  (re-exported)

STATUSES = ("ok", "weak", "substituted", "deleted")
N_SCALAR = 9 + len(STATUSES)
N_UTT = 13


def inventory_hash(names: Sequence[str]) -> str:
    return hashlib.sha256("|".join(names).encode("utf-8")).hexdigest()[:16]


def phone_dim(n_inventory: int) -> int:
    return (n_inventory + 1) + n_inventory + N_SCALAR


def phone_rows(
    gops: Sequence[Any],
    owner: Sequence[int],
    statuses: Sequence[str],
    frame_seconds: float,
) -> tuple[list[list[float]], list[int]]:
    """Feature rows + word index for every expected phone (same order as ``gops``)."""
    rows: list[list[float]] = []
    word_len: dict[int, int] = {}
    for w in owner:
        word_len[w] = word_len.get(w, 0) + 1
    pos_in_word: dict[int, int] = {}
    prev_end = None
    for k, g in enumerate(gops):
        w = owner[k]
        pos = pos_in_word.get(w, 0)
        pos_in_word[w] = pos + 1
        n = word_len[w]
        start = g.start_frame * frame_seconds
        end = (g.end_frame + 1) * frame_seconds
        gap = 0.0 if prev_end is None else max(0.0, start - prev_end)
        prev_end = end
        status = statuses[k] if k < len(statuses) else "ok"
        onehot = [1.0 if status == s else 0.0 for s in STATUSES]
        scalars = [
            float(g.posterior),
            float(np.clip(g.lpr, -20.0, 20.0)),
            float(max(g.lpp, -20.0)),
            end - start,
            min(gap, 3.0),
            pos / max(1, n - 1) if n > 1 else 0.0,
            1.0 if pos == 0 else 0.0,
            1.0 if pos == n - 1 else 0.0,
            min(n, 12) / 12.0,
            *onehot,
        ]
        rows.append([*g.hyp_logpost, *g.frame_logpost, *scalars])
    return rows, list(owner)


def utt_row(fluency: dict[str, Any] | None, audio_seconds: float, n_words: int, n_phones: int) -> list[float]:
    f = fluency or {}
    pauses = f.get("pauses") or {}
    fillers = f.get("fillers") or {}
    hes = f.get("untranscribed_hesitations") or {}

    def num(v: Any, default: float = 0.0) -> float:
        return float(v) if isinstance(v, (int, float)) else default

    return [
        min(num(audio_seconds), 30.0),
        min(num(f.get("wpm")), 300.0) / 100.0,
        min(num(f.get("articulation_wpm")), 400.0) / 100.0,
        num(f.get("phonation_time_ratio"), 1.0),
        min(num(pauses.get("per_minute")), 60.0) / 10.0,
        min(num(pauses.get("long_count")), 10.0),
        min(num(pauses.get("mean_seconds")), 5.0),
        min(num(f.get("mean_length_of_run")), 30.0) / 10.0,
        min(num(fillers.get("per_100_words")), 50.0) / 10.0,
        min(num(hes.get("count")), 10.0),
        min(float(len(f.get("repetitions") or []) + len(f.get("self_corrections") or [])), 10.0),
        min(float(n_words), 40.0) / 10.0,
        min(float(n_phones), 150.0) / 50.0,
    ]


def build_features(
    *,
    gops: Sequence[Any],
    owner: Sequence[int],
    statuses: Sequence[str],
    inventory_ids: Sequence[int],
    inventory_names: Sequence[str],
    frame_seconds: float,
    fluency: dict[str, Any] | None,
    audio_seconds: float,
    n_words: int,
) -> dict[str, Any]:
    slot = {pid: k for k, pid in enumerate(inventory_ids)}
    rows, word_idx = phone_rows(gops, owner, statuses, frame_seconds)
    return {
        "version": FEATURE_VERSION,
        "inventory_hash": inventory_hash(inventory_names),
        "n_inventory": len(inventory_ids),
        "phone_idx": [slot.get(int(g.canonical), len(inventory_ids)) for g in gops],
        "word_idx": word_idx,
        "phone_feats": [[round(float(v), 4) for v in r] for r in rows],
        "utt_feats": [round(v, 4) for v in utt_row(fluency, audio_seconds, n_words, len(gops))],
    }
