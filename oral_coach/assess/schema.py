"""Constants and helpers for the per-utterance assessment JSON (see docs/scoring.md)."""

from __future__ import annotations

import math
from typing import Any, Iterable

ASSESSMENT_SCHEMA = "oral-coach.assessment.v1"

# Phone status values in ``words[].phones[].status``.
PHONE_OK = "ok"  # canonical phone clearly won
PHONE_WEAK = "weak"  # canonical phone won, but not by much
PHONE_SUBSTITUTED = "substituted"  # another phone was more likely
PHONE_DELETED = "deleted"  # dropping the phone explained the audio better
PHONE_STATUSES = (PHONE_OK, PHONE_WEAK, PHONE_SUBSTITUTED, PHONE_DELETED)

MODE_FREE = "free"  # free conversation: reference text = ASR transcript
MODE_READ_ALOUD = "read_aloud"  # shadowing / read-aloud: reference text is known


def clamp_score(value: float | None) -> int | None:
    """Clamp to an integer 0..100 (``None`` / NaN stay ``None``)."""
    if value is None:
        return None
    try:
        v = float(value)
    except (TypeError, ValueError):
        return None
    if math.isnan(v):
        return None
    return int(round(min(100.0, max(0.0, v))))


def r3(value: float | None) -> float | None:
    if value is None:
        return None
    return round(float(value), 3)


def weighted_mean(values: Iterable[tuple[float, float]]) -> float | None:
    """Mean of ``(value, weight)`` pairs, ``None`` when the total weight is 0."""
    total = 0.0
    weight = 0.0
    for v, w in values:
        if v is None or w <= 0:
            continue
        total += float(v) * float(w)
        weight += float(w)
    return total / weight if weight > 0 else None


def empty_assessment(**fields: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "schema": ASSESSMENT_SCHEMA,
        "utterance_id": "",
        "mode": MODE_FREE,
        "reference_text": "",
        "reference_source": "asr",
        "transcript": "",
        "audio_seconds": 0.0,
        "scores": {"total": None, "accuracy": None, "fluency": None, "completeness": None},
        "words": [],
        "fluency": None,
        "model": {},
        "calibration": "",
        "validated": False,
        "timing_ms": {},
        "warnings": [],
    }
    base.update(fields)
    return base
