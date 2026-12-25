"""Per-utterance pronunciation + fluency assessment (v4).

* :mod:`oral_coach.assess.fluency` -- speech rate, pauses, fillers, repetitions and
  self-corrections from word timestamps (pure Python/numpy, CPU only).
* :mod:`oral_coach.assess.gop` -- CTC forced alignment and local CTC GOP scoring on a
  phoneme posteriorgram (numpy only, testable without a model).
* :mod:`oral_coach.assess.phonemes` -- espeak-ng G2P (same phonemizer the acoustic model
  was trained with) and the ARPAbet -> IPA map used by the speechocean762 benchmark.
* :mod:`oral_coach.assess.pronunciation` -- wav2vec2 phoneme-CTC model wrapper and the
  :class:`PronunciationScorer` that produces the per-utterance JSON.
* :mod:`oral_coach.assess.service` -- background worker: one sentence at a time, never
  blocks the conversation.

The JSON structure is documented in ``docs/scoring.md``.

Importing the package itself is stdlib-only (exports load lazily), so the engine's bootstrap
stage can use :mod:`oral_coach.assess.gate` before numpy / torch are installed.
"""

from typing import Any

__all__ = ["ASSESSMENT_SCHEMA", "FluencyConfig", "TimedWord", "compute_fluency"]


def __getattr__(name: str) -> Any:
    if name in ("FluencyConfig", "TimedWord", "compute_fluency"):
        from oral_coach.assess import fluency

        return getattr(fluency, name)
    if name == "ASSESSMENT_SCHEMA":
        from oral_coach.assess.schema import ASSESSMENT_SCHEMA

        return ASSESSMENT_SCHEMA
    raise AttributeError(name)
