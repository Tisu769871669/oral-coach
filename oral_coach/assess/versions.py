"""Version constants shared by the stdlib-only gate and the numpy code (no imports here)."""

FEATURE_VERSION = "gopt-lite-f1"  # GOP feature layout (oral_coach.assess.features)
DEFAULT_PHONEME_MODEL = "facebook/wav2vec2-lv-60-espeak-cv-ft"
# The head shipped in eval/heads/ (docs/evaluation.md); the engine uses it when storage has none.
SHIPPED_HEAD = "20261211-182704-mlp-wav2vec2-lv-60-d8cabb6a"
