"""oral-coach: Colab one-click open-source English oral speaking coach."""

from __future__ import annotations

__version__ = "0.2.0"

from oral_coach.gpu_config import (
    DuplexSpec,
    GPUInfo,
    GPUTier,
    LLMSpec,
    RuntimeConfig,
    STTSpec,
    TTSSpec,
    detect_gpu,
    format_config_summary,
    select_config,
)
from oral_coach.paths import StoragePaths, configure_cache_env, resolve_storage_paths

__all__ = [
    "__version__",
    "DuplexSpec",
    "GPUInfo",
    "GPUTier",
    "LLMSpec",
    "RuntimeConfig",
    "STTSpec",
    "StoragePaths",
    "TTSSpec",
    "configure_cache_env",
    "detect_gpu",
    "format_config_summary",
    "resolve_storage_paths",
    "select_config",
]
