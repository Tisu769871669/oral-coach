"""Lazy-loaded Kokoro-82M TTS backend (kokoro-onnx) with Google Drive caching."""

from __future__ import annotations

import gc
import urllib.request
from pathlib import Path
from typing import Iterator, Protocol

import numpy as np

from oral_coach.gpu_config import TTSSpec
from oral_coach.paths import StoragePaths

KOKORO_RELEASE_BASE = (
    "https://github.com/thewh1teagle/kokoro-onnx/releases/download/model-files-v1.0"
)

KOKORO_VOICES: dict[str, str] = {
    "af_heart": "美音女声 · Heart（默认，最自然）",
    "af_bella": "美音女声 · Bella（柔和亲切）",
    "af_nova": "美音女声 · Nova（清亮轻快）",
    "am_michael": "美音男声 · Michael（自然稳重）",
    "am_echo": "美音男声 · Echo（播音质感）",
    "bf_emma": "英音女声 · Emma（英式口音）",
    "bm_george": "英音男声 · George（英式男声）",
}


class TTSBackend(Protocol):
    """Minimal protocol for real and mock streaming text-to-speech backends."""

    @property
    def is_loaded(self) -> bool: ...

    def load(self) -> None: ...

    def unload(self) -> None: ...

    def synthesize(
        self,
        text: str,
        *,
        voice: str = "af_heart",
        speed: float = 1.0,
    ) -> tuple[int, np.ndarray]: ...

    def stream_synthesize(
        self,
        text: str,
        *,
        voice: str = "af_heart",
        speed: float = 1.0,
        chunk_samples: int = 4800,
    ) -> Iterator[tuple[int, np.ndarray]]: ...


def _download_with_atomic_rename(url: str, target: Path) -> Path:
    if target.exists() and target.stat().st_size > 0:
        return target
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_suffix(target.suffix + ".part")
    req = urllib.request.Request(url, headers={"User-Agent": "oral-coach/0.1"})
    with urllib.request.urlopen(req, timeout=120) as resp, tmp.open("wb") as handle:
        while True:
            buf = resp.read(1024 * 1024)
            if not buf:
                break
            handle.write(buf)
    tmp.replace(target)
    return target


def voice_language_code(voice: str) -> str:
    """Return kokoro-onnx phonemizer language code for US vs UK English voices."""
    return "en-gb" if (voice or "").startswith(("bf_", "bm_")) else "en-us"


class KokoroOnnxTTS:
    """Lazy-loaded Kokoro-82M ONNX TTS (Apache-2.0 weights, 0 GPU VRAM footprint)."""

    def __init__(self, spec: TTSSpec, paths: StoragePaths) -> None:
        self.spec = spec
        self.paths = paths
        self._kokoro = None

    @property
    def is_loaded(self) -> bool:
        return self._kokoro is not None

    def ensure_downloaded(self) -> tuple[Path, Path]:
        """Download Kokoro ONNX weights and voices into persistent storage."""
        self.paths.ensure_dirs()
        onnx_path = self.paths.kokoro_dir / self.spec.onnx_filename
        voices_path = self.paths.kokoro_dir / self.spec.voices_filename

        _download_with_atomic_rename(f"{KOKORO_RELEASE_BASE}/{self.spec.onnx_filename}", onnx_path)
        _download_with_atomic_rename(f"{KOKORO_RELEASE_BASE}/{self.spec.voices_filename}", voices_path)
        return onnx_path, voices_path

    def load(self) -> None:
        if self._kokoro is not None:
            return
        onnx_path, voices_path = self.ensure_downloaded()
        from kokoro_onnx import Kokoro  # type: ignore[import-not-found]

        self._kokoro = Kokoro(str(onnx_path), str(voices_path))

    def unload(self) -> None:
        self._kokoro = None
        gc.collect()

    def synthesize(
        self,
        text: str,
        *,
        voice: str = "af_heart",
        speed: float = 1.0,
    ) -> tuple[int, np.ndarray]:
        cleaned = (text or "").strip()
        if not cleaned:
            return self.spec.sample_rate, np.zeros(0, dtype=np.float32)

        self.load()
        assert self._kokoro is not None

        resolved_voice = voice if voice in KOKORO_VOICES else self.spec.default_voice
        samples, sample_rate = self._kokoro.create(
            cleaned,
            voice=resolved_voice,
            speed=float(speed),
            lang=voice_language_code(resolved_voice),
        )
        pcm = np.asarray(samples, dtype=np.float32).reshape(-1)
        return int(sample_rate), pcm

    def stream_synthesize(
        self,
        text: str,
        *,
        voice: str = "af_heart",
        speed: float = 1.0,
        chunk_samples: int = 4800,
    ) -> Iterator[tuple[int, np.ndarray]]:
        """Yield 200ms (4800-sample @ 24kHz) float32 chunks for snappy barge-in cancellation."""
        sample_rate, pcm = self.synthesize(text, voice=voice, speed=speed)
        if pcm.size == 0:
            return
        step = max(1, int(chunk_samples))
        for offset in range(0, pcm.size, step):
            yield sample_rate, pcm[offset : offset + step]
