"""Gate for showing pronunciation / fluency scores (owner-approved thresholds, docs/evaluation.md).

Scores are shown in reviews only if, on the **full speechocean762 test split** (at least
2000 evaluated utterances), the scorer's correlation with the human scores reaches:

* sentence accuracy PCC >= 0.65, word accuracy PCC >= 0.45, phone PCC >= 0.40
  -> pronunciation scores (``validated``)
* sentence fluency PCC >= 0.55 -> fluency score (``validated_fluency``)

``phone_pcc`` is the PCC of the phone *score that is displayed* (GOP calibration or head).
"""

from __future__ import annotations

from typing import Any

MIN_TEST_UTTERANCES = 2000
PRONUNCIATION_THRESHOLDS = {"sentence_accuracy_pcc": 0.65, "word_accuracy_pcc": 0.45, "phone_pcc": 0.40}
FLUENCY_THRESHOLDS = {"sentence_fluency_pcc": 0.55}


def verdict(metrics: dict[str, Any], split: str, n_utterances: int | None = None) -> dict[str, Any]:
    n = n_utterances if n_utterances is not None else int(metrics.get("n_utterances") or 0)
    enough = split == "test" and n >= MIN_TEST_UTTERANCES

    def ok(th: dict[str, float]) -> bool:
        return enough and all(isinstance(metrics.get(k), (int, float)) and metrics[k] >= v for k, v in th.items())

    return {
        "pronunciation": ok(PRONUNCIATION_THRESHOLDS),
        "fluency": ok(FLUENCY_THRESHOLDS),
        "enough_data": enough,
        "n_utterances": n,
        "thresholds": {**PRONUNCIATION_THRESHOLDS, **FLUENCY_THRESHOLDS, "min_utterances": MIN_TEST_UTTERANCES},
    }
