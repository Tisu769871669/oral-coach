"""Lazy-loaded faster-whisper STT backend and audio preprocessing helpers."""

from __future__ import annotations

import gc
import os
import site
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Iterable, Protocol

import numpy as np

from oral_coach.gpu_config import STTSpec
from oral_coach.paths import StoragePaths

# Same file set faster_whisper.utils.download_model() fetches for CTranslate2 models.
WHISPER_ALLOW_PATTERNS = (
    "config.json",
    "preprocessor_config.json",
    "model.bin",
    "tokenizer.json",
    "vocabulary.*",
)


@dataclass(frozen=True)
class TranscriptSegment:
    """A timestamped speech segment returned by STT."""

    start: float
    end: float
    text: str


class STTBackend(Protocol):
    """Minimal protocol for real and mock speech-to-text backends."""

    @property
    def is_loaded(self) -> bool: ...

    def load(self) -> None: ...

    def unload(self) -> None: ...

    def transcribe(
        self,
        audio: tuple[int, np.ndarray],
        *,
        language: str = "en",
    ) -> str: ...

    def transcribe_segments(
        self,
        audio: tuple[int, np.ndarray],
        *,
        language: str = "en",
    ) -> list[TranscriptSegment]: ...


def normalize_audio_for_whisper(
    audio: tuple[int, np.ndarray],
    target_sr: int = 16000,
) -> np.ndarray:
    """Convert arbitrary (sample_rate, pcm) array into mono float32 at 16 kHz."""
    sample_rate, data = audio
    arr = np.asarray(data)
    if arr.size == 0:
        return np.zeros(0, dtype=np.float32)

    # Handle (channels, samples) or (samples, channels)
    if arr.ndim == 2:
        if arr.shape[0] <= 2 and arr.shape[1] > arr.shape[0]:
            arr = arr.mean(axis=0)
        else:
            arr = arr.mean(axis=1)
    elif arr.ndim > 2:
        arr = arr.reshape(-1)

    if np.issubdtype(arr.dtype, np.integer):
        info = np.iinfo(arr.dtype)
        scale = float(max(abs(info.min), info.max))
        arr = arr.astype(np.float32) / scale
    else:
        arr = arr.astype(np.float32, copy=False)

    # Clip extreme values safely
    arr = np.clip(arr, -1.0, 1.0)

    if sample_rate == target_sr or arr.size == 0:
        return arr

    # Fast, dependency-free linear resampling (prefers scipy polyphase if available).
    try:
        from math import gcd

        from scipy.signal import resample_poly  # type: ignore[import-not-found]

        g = gcd(int(sample_rate), int(target_sr))
        up = int(target_sr) // g
        down = int(sample_rate) // g
        resampled = resample_poly(arr, up, down)
        # Polyphase filtering can overshoot slightly past full scale (Gibbs ringing).
        return np.clip(np.asarray(resampled, dtype=np.float32), -1.0, 1.0)
    except Exception:
        new_len = max(1, int(round(arr.size * float(target_sr) / float(sample_rate))))
        old_idx = np.linspace(0.0, arr.size - 1, num=arr.size, dtype=np.float64)
        new_idx = np.linspace(0.0, arr.size - 1, num=new_len, dtype=np.float64)
        return np.interp(new_idx, old_idx, arr).astype(np.float32)


# cu12 runtime libraries shipped by the `nvidia-*-cu12` wheels that ctranslate2 4.x dlopens.
# Order matters: libcublasLt before libcublas; cuDNN core libs before the sub-libraries.
CUDA12_LIBRARY_GLOBS: tuple[tuple[str, str], ...] = (
    ("nvidia/cublas/lib", "libcublasLt.so.12"),
    ("nvidia/cublas/lib", "libcublas.so.12"),
    ("nvidia/cudnn/lib", "libcudnn.so.9"),
    ("nvidia/cudnn/lib", "libcudnn_*.so.9"),
)


def _site_package_dirs() -> list[Path]:
    dirs: list[str] = []
    try:
        dirs.extend(site.getsitepackages())
    except Exception:
        pass
    try:
        dirs.append(site.getusersitepackages())
    except Exception:
        pass
    dirs.extend(p for p in sys.path if p and ("site-packages" in p or "dist-packages" in p))
    seen: list[Path] = []
    for d in dirs:
        path = Path(d)
        if path not in seen and path.is_dir():
            seen.append(path)
    return seen


def find_cuda12_libraries(search_dirs: Iterable[str | Path] | None = None) -> list[Path]:
    """Locate pip-installed cu12 cuBLAS/cuDNN shared libraries (first site-packages hit wins)."""
    dirs = [Path(d) for d in search_dirs] if search_dirs is not None else _site_package_dirs()
    found: list[Path] = []
    seen_names: set[str] = set()
    for subdir, pattern in CUDA12_LIBRARY_GLOBS:
        for base in dirs:
            lib_dir = base / subdir
            if not lib_dir.is_dir():
                continue
            matches = sorted(lib_dir.glob(pattern))
            new = [m for m in matches if m.name not in seen_names and m.is_file()]
            for match in new:
                seen_names.add(match.name)
                found.append(match)
            if matches:
                break
    return found


def preload_cuda12_libraries(
    search_dirs: Iterable[str | Path] | None = None,
    *,
    loader: Callable[[str], object] | None = None,
) -> list[str]:
    """``dlopen`` cu12 cuBLAS/cuDNN with RTLD_GLOBAL so ctranslate2 can find them.

    On Colab (system CUDA 13, no libcublas.so.12), faster-whisper relies on the
    ``nvidia-cublas-cu12`` / ``nvidia-cudnn-cu12`` wheels, which are not on the dynamic
    loader path. Preloading them by absolute path makes the later ``dlopen("libcublas.so.12")``
    inside ctranslate2 resolve to the already-loaded library. Returns loaded paths.
    """
    if not sys.platform.startswith("linux"):
        return []
    if loader is None:
        import ctypes

        def loader(path: str) -> object:
            return ctypes.CDLL(path, mode=getattr(os, "RTLD_GLOBAL", 0x100) | getattr(os, "RTLD_NOW", 0x2))

    pending = find_cuda12_libraries(search_dirs)
    loaded: list[str] = []
    # A few passes: some cuDNN sub-libraries depend on siblings loaded later in the list.
    for _ in range(3):
        failed: list[Path] = []
        for lib in pending:
            try:
                loader(str(lib))
                loaded.append(str(lib))
            except OSError:
                failed.append(lib)
        if not failed or len(failed) == len(pending):
            break
        pending = failed
    return loaded


class FasterWhisperSTT:
    """Lazy-loaded faster-whisper backend with Google Drive caching and Silero VAD."""

    def __init__(self, spec: STTSpec, paths: StoragePaths) -> None:
        self.spec = spec
        self.paths = paths
        self._model = None
        self._local_dir: str | None = None
        self.preloaded_libraries: list[str] = []

    @property
    def is_loaded(self) -> bool:
        return self._model is not None

    def ensure_downloaded(self) -> str:
        """Download the CTranslate2 Whisper files into Drive (Drive-safe, single worker).

        faster-whisper's own downloader uses parallel ``snapshot_download`` workers, which
        race on Drive FUSE symlinks (EIO). We fetch the same files ourselves and hand the
        local directory to ``WhisperModel``.
        """
        if self._local_dir and Path(self._local_dir).is_dir():
            return self._local_dir
        if Path(self.spec.model_id).is_dir():
            self._local_dir = self.spec.model_id
            return self._local_dir
        from oral_coach.hf_download import safe_snapshot_download

        self.paths.ensure_dirs()
        self._local_dir = safe_snapshot_download(
            self.spec.model_id,
            cache_dir=self.paths.whisper_dir,
            allow_patterns=list(WHISPER_ALLOW_PATTERNS),
        )
        return self._local_dir

    def load(self) -> None:
        if self._model is not None:
            return
        self.paths.ensure_dirs()
        if self.spec.device == "cuda":
            # Make pip's cu12 cuBLAS/cuDNN visible to ctranslate2 (Colab ships CUDA 13 only).
            self.preloaded_libraries = preload_cuda12_libraries()
        from faster_whisper import WhisperModel  # type: ignore[import-not-found]

        try:
            model_ref = self.ensure_downloaded()
        except ImportError:
            model_ref = self.spec.model_id  # huggingface_hub missing: let faster-whisper try
        self._model = WhisperModel(
            model_ref,
            device=self.spec.device,
            compute_type=self.spec.compute_type,
            download_root=str(self.paths.whisper_dir),
        )

    def unload(self) -> None:
        self._model = None
        gc.collect()
        try:
            import torch  # type: ignore[import-not-found]

            if torch.cuda.is_available():
                torch.cuda.empty_cache()
        except Exception:
            pass

    def transcribe_segments(
        self,
        audio: tuple[int, np.ndarray],
        *,
        language: str = "en",
    ) -> list[TranscriptSegment]:
        self.load()
        assert self._model is not None

        waveform = normalize_audio_for_whisper(audio, target_sr=16000)
        if waveform.size < 1600:  # < 100ms audio
            return []

        segments_iter, _info = self._model.transcribe(
            waveform,
            language=language,
            beam_size=1,
            vad_filter=self.spec.vad_filter,
            vad_parameters={"min_silence_duration_ms": 350},
            condition_on_previous_text=False,
        )
        results: list[TranscriptSegment] = []
        for seg in segments_iter:
            text = (seg.text or "").strip()
            if text:
                results.append(
                    TranscriptSegment(
                        start=float(seg.start),
                        end=float(seg.end),
                        text=text,
                    )
                )
        return results

    def transcribe(
        self,
        audio: tuple[int, np.ndarray],
        *,
        language: str = "en",
    ) -> str:
        segments = self.transcribe_segments(audio, language=language)
        return " ".join(seg.text for seg in segments).strip()

    def transcribe_words(
        self,
        audio: tuple[int, np.ndarray],
        *,
        language: str = "en",
    ) -> tuple[str, list["TimedWord"]]:
        """Transcript plus word timestamps/probabilities (for fluency + pronunciation).

        Same decoding settings as :meth:`transcribe_segments` with ``word_timestamps=True``
        (cross-attention DTW, a few tens of ms extra on GPU). Timestamps are on the
        original audio timeline (faster-whisper maps them back through the VAD).
        """
        from oral_coach.assess.fluency import TimedWord

        self.load()
        assert self._model is not None
        waveform = normalize_audio_for_whisper(audio, target_sr=16000)
        if waveform.size < 1600:
            return "", []
        segments_iter, _info = self._model.transcribe(
            waveform,
            language=language,
            beam_size=1,
            vad_filter=self.spec.vad_filter,
            vad_parameters={"min_silence_duration_ms": 350},
            condition_on_previous_text=False,
            word_timestamps=True,
        )
        texts: list[str] = []
        words: list[TimedWord] = []
        for seg in segments_iter:
            text = (seg.text or "").strip()
            if text:
                texts.append(text)
            for w in getattr(seg, "words", None) or []:
                token = (w.word or "").strip()
                if token:
                    words.append(TimedWord(token, float(w.start), float(w.end), float(w.probability)))
        return " ".join(texts).strip(), words
