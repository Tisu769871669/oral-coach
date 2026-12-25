"""Read and write the per-utterance feature dumps behind the evaluation (docs/evaluation.md).

``tools/bench_assess.py --dump`` writes one JSON object per utterance (about 62 MB per split).
:func:`write_npz` stores the same numbers losslessly in about 12 MB, which is small enough to
ship in ``eval/``: features are kept as integers in units of 1e-4 (the precision of the JSON),
split into byte planes and stored column by column so that zip can compress them.

:func:`read_records` returns the same list of dicts for both formats, so the trainer and the
benchmark do not care which one they get. Pure numpy / stdlib.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import numpy as np

from oral_coach.assess.features import STATUSES
from oral_coach.assess.versions import FEATURE_VERSION

HUMAN_KEYS = ("accuracy", "fluency", "prosodic", "total", "completeness")
_SCALE = 1e4


def _pack(m: np.ndarray) -> np.ndarray:
    """(N, D) floats -> (3, D, N) bytes; exact for multiples of 1e-4 below 838."""
    q = np.rint(np.asarray(m, np.float64) * _SCALE).astype(np.int64).T
    z = np.where(q >= 0, 2 * q, -2 * q - 1)
    if z.max(initial=0) >= 1 << 24:
        raise ValueError("feature value out of range")
    return np.stack([(z >> (8 * k)) & 0xFF for k in range(3)]).astype(np.uint8)


def _unpack(b: np.ndarray) -> np.ndarray:
    z = b[0].astype(np.int64) | (b[1].astype(np.int64) << 8) | (b[2].astype(np.int64) << 16)
    return np.where(z & 1, -(z + 1) // 2, z // 2).T / _SCALE


def _f(v: Any) -> float:
    return np.nan if v is None else float(v)


def write_npz(records: list[dict[str, Any]], path: str | Path, speakers: dict[str, tuple[int, str]] | None = None) -> None:
    """``speakers``: optional ``{speaker_id: (age, gender)}`` from the dataset."""
    f0 = next(r["features"] for r in records if r.get("features"))
    phone, utt, word = [], [], []
    feats = []
    for u, r in enumerate(records):
        f = r.get("features")
        labels = [v for w in r["words"] for v in w["phone_labels"]]
        post = [v for w in r["words"] for v in w["posteriors"]]
        n = len(f["phone_feats"]) if f else 0
        if f:
            feats.append(np.asarray(f["phone_feats"], np.float64))
        ok = len(labels) == n
        for k in range(n):
            phone.append((u, f["phone_idx"][k], f["word_idx"][k], _f(labels[k]) if ok else np.nan, post[k] if ok else np.nan))
        word += [(u, w["human"]) for w in r["words"]]
        utt.append([r["n"], r["audio_seconds"], _f(r["fluency_score"]), _f(r["completeness"]), float(r["word_count_match"]),
                    *(_f(r["human"][k]) for k in HUMAN_KEYS), *(f["utt_feats"] if f else [np.nan] * 13)])
    ph = np.asarray(phone, np.float64)
    wd = np.asarray(word, np.float64)
    names = [str(r["speaker"]) for r in records]
    ages = [(speakers or {}).get(s, (-1, ""))[0] for s in names]
    np.savez_compressed(
        path, feature_version=FEATURE_VERSION, inventory_hash=f0["inventory_hash"], n_inventory=f0["n_inventory"],
        phone_feats=_pack(np.concatenate(feats)), phone_utt=ph[:, 0].astype(np.int32), phone_idx=ph[:, 1].astype(np.int16),
        phone_word=ph[:, 2].astype(np.int16), phone_label=ph[:, 3], phone_posterior=ph[:, 4],
        word_utt=wd[:, 0].astype(np.int32), word_human=wd[:, 1], utt=np.asarray(utt, np.float64),
        text=np.asarray([r["text"] for r in records]), speaker=np.asarray(names), age=np.asarray(ages, np.int16),
    )


def read_records(path: str | Path) -> list[dict[str, Any]]:
    path = Path(path)
    if path.suffix != ".npz":
        return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
    with np.load(path, allow_pickle=False) as z:
        d = {k: z[k] for k in z.files}
    feats = _unpack(d["phone_feats"])
    n_utt = len(d["utt"])
    p_edge = np.searchsorted(d["phone_utt"], np.arange(n_utt + 1))
    w_edge = np.searchsorted(d["word_utt"], np.arange(n_utt + 1))
    status_at = feats.shape[1] - len(STATUSES)

    def opt(v: float) -> float | None:
        return None if np.isnan(v) else float(v)

    out = []
    for u in range(n_utt):
        s = slice(p_edge[u], p_edge[u + 1])
        row = d["utt"][u]
        widx, label, post = d["phone_word"][s], d["phone_label"][s], d["phone_posterior"][s]
        words = []
        for k, human in enumerate(d["word_human"][w_edge[u] : w_edge[u + 1]]):
            at = np.flatnonzero(widx == k)
            labels = [opt(label[i]) for i in at]
            posts = [float(post[i]) for i in at]
            words.append({"human": float(human), "posteriors": posts, "phone_labels": labels,
                          "pairs": [(p, y) for p, y in zip(posts, labels) if y is not None]})
        x = feats[s]
        out.append({
            "n": int(row[0]), "text": str(d["text"][u]), "speaker": str(d["speaker"][u]), "age": int(d["age"][u]),
            "audio_seconds": float(row[1]), "fluency_score": opt(row[2]), "completeness": opt(row[3]),
            "word_count_match": bool(row[4]), "human": {k: opt(v) for k, v in zip(HUMAN_KEYS, row[5:10])},
            "words": words, "timing_ms": {}, "warnings": [],
            "features": None if not len(x) else {
                "version": str(d["feature_version"]), "inventory_hash": str(d["inventory_hash"]),
                "n_inventory": int(d["n_inventory"]), "phone_idx": d["phone_idx"][s].tolist(), "word_idx": widx.tolist(),
                "phone_feats": x, "utt_feats": row[10:].tolist(),
                "statuses": [STATUSES[i] for i in x[:, status_at:].argmax(axis=1)],
            },
        })
    return out
