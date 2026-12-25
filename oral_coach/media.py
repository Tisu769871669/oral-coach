"""Playback audio helpers: AAC/M4A encoding (iOS Safari plays it, Opus/OGG it does not).

All playback audio in v4 (user clips, native-speaker TTS, slow replay, "help me say") is
mono AAC in an MP4 container, 32-48 kbps, encoded with the system ``ffmpeg`` (Colab has
it; the engine installs it with apt when missing). The engine never returns bare audio
URLs: short audio is inlined as ``data:audio/mp4;base64,...``.
"""

from __future__ import annotations

import base64
import hashlib
import os
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Any

import numpy as np

M4A_MIME = "audio/mp4"
DEFAULT_BITRATE = "40k"


class MediaError(RuntimeError):
    pass


def ffmpeg_available() -> bool:
    return shutil.which("ffmpeg") is not None


def _mono_float(audio: tuple[int, Any]) -> tuple[int, np.ndarray]:
    sr, pcm = audio
    arr = np.asarray(pcm)
    if arr.ndim > 1:
        arr = arr.reshape(-1) if 1 in arr.shape else arr.mean(axis=-1 if arr.shape[-1] <= 2 else 0)
    if np.issubdtype(arr.dtype, np.integer):
        arr = arr.astype(np.float32) / float(np.iinfo(arr.dtype).max)
    return int(sr), np.clip(arr.astype(np.float32), -1.0, 1.0)


def encode_m4a(audio: tuple[int, Any], *, bitrate: str = DEFAULT_BITRATE, timeout: float = 30.0) -> bytes:
    """(sample_rate, pcm) -> M4A bytes (AAC-LC mono, ``+faststart`` so it streams)."""
    if not ffmpeg_available():
        raise MediaError("ffmpeg not found")
    sr, x = _mono_float(audio)
    if x.size == 0:
        raise MediaError("empty audio")
    fd, out = tempfile.mkstemp(suffix=".m4a")
    os.close(fd)
    try:
        proc = subprocess.run(
            ["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-f", "f32le", "-ar", str(sr), "-ac", "1",
             "-i", "pipe:0", "-c:a", "aac", "-b:a", bitrate, "-ac", "1", "-movflags", "+faststart", out],
            input=x.astype("<f4").tobytes(), capture_output=True, timeout=timeout, check=False,
        )
        if proc.returncode != 0:
            raise MediaError("ffmpeg failed: " + proc.stderr.decode("utf-8", "replace")[-200:])
        return Path(out).read_bytes()
    finally:
        try:
            os.unlink(out)
        except OSError:
            pass


def data_url(data: bytes, mime: str = M4A_MIME) -> str:
    return f"data:{mime};base64," + base64.b64encode(data).decode("ascii")


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def duration_s(audio: tuple[int, Any]) -> float:
    sr, pcm = audio
    n = np.asarray(pcm).shape[-1] if np.asarray(pcm).ndim else 0
    return round(float(n) / float(sr), 3) if sr else 0.0
