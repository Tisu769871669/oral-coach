"""Map raw GOP features to 0-100 scores.

Phone score = piecewise-linear map of the local CTC posterior of the canonical phone
(monotone knots). Word score = blend of the mean and the minimum phone score of the word
(one badly wrong phone should hurt the word), again through a monotone map. The default
knots were set by hand; only the weight of the minimum was fitted, on 300 *train* utterances
(``tools/bench_assess.py --fit-out``). They live in ``calibration_default.json``; a different file can be
selected with ``ORAL_ASSESS_CALIBRATION=/path/to/calibration.json``.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Sequence

import numpy as np

DEFAULT_CALIBRATION_PATH = Path(__file__).with_name("calibration_default.json")


def _interp(x: float, knots: Sequence[Sequence[float]]) -> float:
    xs = [float(k[0]) for k in knots]
    ys = [float(k[1]) for k in knots]
    return float(np.interp(float(x), xs, ys))


@dataclass
class Calibration:
    name: str = "builtin-v0"
    # (posterior, score) knots; posterior in [0, 1]
    phone_knots: list[list[float]] = field(
        default_factory=lambda: [[0.0, 0.0], [0.05, 20.0], [0.2, 45.0], [0.5, 70.0], [0.8, 88.0], [0.95, 96.0], [1.0, 100.0]]
    )
    word_min_weight: float = 0.35  # word raw = (1-w)*mean + w*min of phone scores
    word_knots: list[list[float]] = field(default_factory=lambda: [[0.0, 0.0], [100.0, 100.0]])
    weak_posterior: float = 0.5  # canonical won but posterior below this -> "weak"
    total_weights: dict[str, float] = field(
        default_factory=lambda: {"accuracy": 0.65, "fluency": 0.25, "completeness": 0.10}
    )
    source: str = ""
    # True only after tools/bench_assess.py showed the correlation thresholds in
    # docs/evaluation.md on the full speechocean762 test split. Until then the review must not
    # show pronunciation scores (owner's rule).
    validated: bool = False
    validation: dict[str, Any] = field(default_factory=dict)

    def phone_score(self, posterior: float) -> float:
        return _interp(posterior, self.phone_knots)

    def word_score(self, phone_scores: Sequence[float]) -> float | None:
        if not phone_scores:
            return None
        arr = np.asarray(phone_scores, dtype=np.float64)
        raw = (1.0 - self.word_min_weight) * float(arr.mean()) + self.word_min_weight * float(arr.min())
        return _interp(raw, self.word_knots)

    def total(self, parts: dict[str, float | None]) -> float | None:
        acc = parts.get("accuracy")
        if acc is None:
            return None
        num = den = 0.0
        for key, w in self.total_weights.items():
            v = parts.get(key)
            if v is None:
                continue
            num += w * float(v)
            den += w
        return num / den if den else None

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "phone_knots": self.phone_knots,
            "word_min_weight": self.word_min_weight,
            "word_knots": self.word_knots,
            "weak_posterior": self.weak_posterior,
            "total_weights": self.total_weights,
            "source": self.source,
            "validated": self.validated,
            "validation": self.validation,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Calibration":
        cal = cls()
        for key in ("name", "phone_knots", "word_min_weight", "word_knots", "weak_posterior", "total_weights", "source",
                    "validated", "validation"):
            if key in data:
                setattr(cal, key, data[key])
        return cal


def load_calibration(path: str | Path | None = None) -> Calibration:
    """Calibration from ``path`` / ``$ORAL_ASSESS_CALIBRATION`` / the shipped default."""
    candidate = path or os.environ.get("ORAL_ASSESS_CALIBRATION") or DEFAULT_CALIBRATION_PATH
    p = Path(candidate)
    if p.is_file():
        try:
            return Calibration.from_dict(json.loads(p.read_text(encoding="utf-8")))
        except (OSError, ValueError):
            pass
    return Calibration()
